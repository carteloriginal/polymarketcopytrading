"""Safe handling of server-issued per-instance STOP and RESET commands."""
from __future__ import annotations

import json
import logging
import os
from pathlib import Path
import shutil
import tempfile
import threading
import time
import uuid
from contextlib import nullcontext


class ControlError(RuntimeError):
    """Safe control failure; messages never include request credentials."""


class _AckRetryDeferred(Exception):
    """Internal signal used to honor the bounded ACK retry backoff."""


def instance_logs_path(bot_root, instance_no):
    """Derive and validate this installation's log directory locally."""
    root = Path(bot_root).resolve(strict=True)
    if isinstance(instance_no, bool) or not isinstance(instance_no, int) or instance_no < 1:
        raise ControlError("invalid local instance number")
    candidate = root / "logs"
    if candidate.is_symlink():
        raise ControlError("logs directory is a symbolic link")
    resolved = candidate.resolve(strict=False)
    if resolved.parent != root or resolved.name != "logs":
        raise ControlError("logs directory escaped the robot installation")
    if candidate.exists() and not candidate.is_dir():
        raise ControlError("logs path is not a directory")
    return resolved


def remove_instance_logs(bot_root, instance_no):
    """Delete only the validated logs directory; reject symlinks before removal."""
    root = Path(bot_root).resolve(strict=True)
    logs = instance_logs_path(root, instance_no)
    if logs.exists():
        for path in logs.rglob("*"):
            if path.is_symlink():
                raise ControlError("logs directory contains a symbolic link")
        if logs.parent != root or logs.name != "logs":
            raise ControlError("refusing to remove an unexpected path")
        shutil.rmtree(logs)
    logs.mkdir(mode=0o700)
    return logs


class InstanceControl:
    """Coordinates commands with the live loop and durable telemetry queue."""

    def __init__(self, bot, guard, telemetry, logs_dir, *, reset_runtime, reload_settings=None,
                 prepare_reset=None, after_resume=None):
        self.bot = bot
        self.guard = guard
        self.telemetry = telemetry
        self.logs_dir = Path(logs_dir)
        self.bot_root = self.logs_dir.parent.resolve(strict=True)
        self.instance_no = guard.instance_no
        self.reset_runtime = reset_runtime
        self.reload_settings = reload_settings
        self.prepare_reset = prepare_reset
        self.after_resume = after_resume
        self.marker_path = self.bot_root / f".cartel-control-{self.instance_no}.json"
        self.marker = self._read_marker()
        self._marker_lock = threading.RLock()
        self._logs_identity = self._directory_identity()
        self._manual_reset_seen = False
        self._last_marker_save = 0.0
        self._ack_attempted = set()
        self._ack_results = {}
        self._ack_retry = {}
        self._logged_commands = set()
        self._failed_commands = set()
        self.operation_lock = getattr(bot,"_control_cycle_lock",None)
        self.history_generation = int(getattr(guard, "history_generation", 0))
        remote_config = getattr(guard, "config", {})
        server_stopped = isinstance(remote_config, dict) and remote_config.get("isStopped") is True
        marker_stopped = self.marker.get("stopped")
        self.stopped = bool(marker_stopped if isinstance(marker_stopped, bool) else server_stopped)
        # Older builds only persisted `stopped` plus an applied command ID.
        # A completed STOP or RESET can authorize a later explicit START.
        self.confirmed_stop = bool(self.marker.get("confirmedStop", False) or
            (self.stopped and server_stopped) or
            (self.stopped and any(item.get("status") == "applied"
                                  for item in self.marker.get("commands", {}).values())))
        self._set_runtime_status("IDLE" if self.stopped else "LIVE")
        if self.marker.get("historyResetPending"):
            self.telemetry.history_reset_pending = True
        if self.stopped:
            self.bot.pause_trading()
        saved_seq = self.marker.get("lastSeq")
        current_seq = int(self.bot.store.state.get("seq", 0))
        if (self.marker.get("initialized") and
                (not self.bot.store.journal.is_file()
                 or not self.bot.store.state_path.is_file()
                 or (isinstance(saved_seq, int) and current_seq < saved_seq))):
            self._mark_manual_reset()
        self._save_marker()

    def _read_marker(self):
        try:
            data = json.loads(self.marker_path.read_text())
            if (isinstance(data, dict) and data.get("instanceNo") == self.instance_no
                    and data.get("version") == 1):
                data.setdefault("commands", {})
                return data
        except (FileNotFoundError, OSError, ValueError, TypeError):
            pass
        return {"version": 1, "instanceNo": self.instance_no, "commands": {}}

    def _directory_identity(self):
        try:
            return self.logs_dir.stat().st_ino, self.logs_dir.stat().st_dev
        except OSError:
            return None

    def _save_marker(self):
        with self._marker_lock:
            self._write_marker()

    def _write_marker(self):
        self.marker.update(version=1, instanceNo=self.instance_no,
                           historyGeneration=self.history_generation,
                           stopped=self.stopped, initialized=True,
                           lastSeq=int(self.bot.store.state.get("seq", 0)),
                           historyResetPending=bool(self.telemetry.history_reset_pending))
        self.bot_root.mkdir(mode=0o700, parents=True, exist_ok=True)
        fd, name = tempfile.mkstemp(prefix=self.marker_path.name + ".", dir=self.bot_root)
        try:
            os.fchmod(fd, 0o600)
            with os.fdopen(fd, "w") as stream:
                json.dump(self.marker, stream, separators=(",", ":"), allow_nan=False)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(name, self.marker_path)
        finally:
            try:
                os.unlink(name)
            except FileNotFoundError:
                pass
        self._last_marker_save = time.monotonic()

    def _set_generation(self, value):
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            raise ControlError("server returned an invalid history generation")
        with self._marker_lock:
            self.history_generation = value
            self.guard.update_history_generation(value)
            self._write_marker()

    def _set_runtime_status(self, value):
        """Expose the per-instance lifecycle state to the terminal dashboard."""
        self.bot.instance_status = value
        last = getattr(self.bot, "last", None)
        if isinstance(last, dict):
            last["instance_status"] = value

    def _ack(self, command, status, error=None, *, preserve_generation=False):
        command_id = command["commandId"]
        cache_key=(command_id,status)
        if cache_key in self._ack_attempted:
            return self._ack_results.get(cache_key, {})
        next_at,attempt=self._ack_retry.get(cache_key,(0.0,0))
        now=time.monotonic()
        if now < next_at:
            raise _AckRetryDeferred()
        self._log("CONTROL ack_request | stage=ack | instanceNo=%s | command=%s | commandId=%s | status=%s | targetGeneration=%s | historyGeneration=%s",
                  self.instance_no,command.get("command"),command_id,status,
                  command.get("targetGeneration",command.get("target_generation")),
                  self.history_generation)
        try:
            result = self.guard.acknowledge_command(command["commandId"], status, error)
        except Exception as exc:
            delay=min(30,2 ** min(attempt,5))
            self._ack_retry[cache_key]=(now+delay,attempt+1)
            http_status=getattr(exc,"http_status",None)
            error_code=getattr(exc,"error_code",None)
            if http_status is None:
                label=str(getattr(exc,"label",""))
                match=__import__("re").search(r"HTTP (\d{3})",label)
                http_status=int(match.group(1)) if match else None
            self._log("CONTROL ack_failed | stage=ack | httpStatus=%s | errorCode=%s | instanceNo=%s | command=%s | commandId=%s | targetGeneration=%s | historyGeneration=%s | retryInSeconds=%s",
                      http_status if http_status is not None else "unknown",
                      error_code or getattr(exc,"stage",None) or type(exc).__name__,self.instance_no,
                      command.get("command"),command_id,
                      command.get("targetGeneration",command.get("target_generation")),
                      self.history_generation,delay)
            raise
        self._ack_retry.pop(cache_key,None)
        self._ack_attempted.add(cache_key)
        self._ack_results[cache_key] = result if isinstance(result, dict) else {}
        self._log("CONTROL ack_response | stage=ack | httpStatus=accepted | errorCode=none | instanceNo=%s | command=%s | commandId=%s | targetGeneration=%s | historyGeneration=%s",
                  self.instance_no,command.get("command"),command_id,
                  command.get("targetGeneration",command.get("target_generation")),
                  self.history_generation)
        generation = result.get("historyGeneration") if isinstance(result, dict) else None
        if generation is not None and not preserve_generation:
            self._set_generation(generation)
        return result

    def _log(self, message, *args):
        runtime=getattr(self.bot,"runtime",None)
        if runtime:
            runtime.info(message,*args)
        else:
            logging.getLogger("cartel.live").info(message,*args)

    def _mark_manual_reset(self):
        if self._manual_reset_seen:
            return
        self._manual_reset_seen = True
        self.logs_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.telemetry.mark_manual_history_reset()
        self.bot.store.journal.touch(mode=0o600, exist_ok=True)
        self.bot.store.save()
        self.marker["historyResetPending"] = True
        self._logs_identity = self._directory_identity()
        self._save_marker()

    def check_manual_log_clear(self):
        if self._manual_reset_seen:
            return False
        if any(isinstance(item,dict) and item.get("command")=="RESET"
               and item.get("instanceNo")==self.instance_no for item in self.guard.commands):
            return False
        try:
            missing = (not self.logs_dir.is_dir()
                       or not self.bot.store.state_path.is_file()
                       or not self.bot.store.journal.is_file())
        except OSError:
            missing = True
        identity = self._directory_identity()
        replaced = self._logs_identity is not None and identity != self._logs_identity
        if missing or replaced:
            self.telemetry.pause_for_reset()
        if (missing or replaced or self.telemetry.reset_pending):
            if not self.telemetry.wait_idle(0):
                return False
            self._mark_manual_reset()
            return True
        return False

    def heartbeat(self):
        self.check_manual_log_clear()
        reset_queued=any(isinstance(item,dict) and item.get("command")=="RESET"
            and item.get("instanceNo")==self.instance_no for item in self.guard.commands)
        if (not reset_queued and not self.telemetry.reset_pending
                and time.monotonic() - self._last_marker_save >= 10):
            self._save_marker()

    @staticmethod
    def _valid_command(command, instance_no):
        if not isinstance(command, dict):
            return False
        try:
            uuid.UUID(str(command.get("commandId")))
        except (ValueError, TypeError, AttributeError):
            return False
        return (command.get("instanceNo") == instance_no
                and not isinstance(command.get("instanceNo"), bool)
                and command.get("command") in {"STOP", "RESET", "START"}
                and isinstance(command.get("targetGeneration",command.get("target_generation")), int)
                and not isinstance(command.get("targetGeneration",command.get("target_generation")), bool)
                and command.get("targetGeneration",command.get("target_generation")) >= 0)

    def process_one(self):
        with self._marker_lock:
            return self._process_one_locked()

    def _process_one_locked(self):
        """Process at most one command; config polling remains owned by heartbeat."""
        self.heartbeat()
        # A crash or transient config failure may occur after logs were cleared
        # and RESET was acknowledged. Finish that local transition even if the
        # server has already removed the acknowledged command from its queue.
        for command_id, prior in self.marker.setdefault("commands", {}).items():
            if prior.get("status") == "reset_cleared" and isinstance(prior.get("command"), dict):
                self._reset(prior["command"], prior)
                return
            if prior.get("status") == "stop_paused" and isinstance(prior.get("command"), dict):
                self._finish_stop_ack(prior["command"])
                return
            if prior.get("status") == "start_resumed" and isinstance(prior.get("command"), dict):
                self._finish_start_ack(prior["command"])
                return
        for command in self.guard.commands:
            if not self._valid_command(command, self.instance_no):
                continue
            if command["commandId"] in self._failed_commands:
                return
            target_generation=command.get("targetGeneration",command.get("target_generation"))
            if target_generation < self.history_generation:
                try:
                    self._ack(command, "failed", "Stale history generation",
                              preserve_generation=command["command"] == "START")
                except Exception:
                    pass
                return
            command_id = command["commandId"]
            if command_id not in self._logged_commands:
                self._logged_commands.add(command_id)
                self._log("CONTROL command_received | stage=dispatch | httpStatus=configured | errorCode=none | instanceNo=%s | command=%s | commandId=%s | targetGeneration=%s | historyGeneration=%s",
                          self.instance_no,command.get("command"),command_id,
                          command.get("targetGeneration",command.get("target_generation")),
                          self.history_generation)
            prior = self.marker.setdefault("commands", {}).get(command_id, {})
            if prior.get("status") == "applied":
                if command_id in self._ack_attempted:
                    return
                try:
                    self._ack(command, "applied",
                              preserve_generation=command["command"] == "START")
                except Exception:
                    return
                return
            if prior.get("status") == "failed":
                try:
                    self._ack(command, "failed", prior.get("error", "Command previously failed"),
                              preserve_generation=command["command"] == "START")
                except Exception:
                    return
                return
            if command["command"] == "STOP":
                self._stop(command)
            elif command["command"] == "RESET":
                self._reset(command, prior)
            else:
                if prior.get("status") == "start_resumed":
                    self._finish_start_ack(command)
                else:
                    self._start(command)
            return

    def _stop(self, command):
        self._set_runtime_status("STOPPING")
        self._log("CONTROL stop_started | stage=pause | httpStatus=not_applicable | errorCode=none | instanceNo=%s | command=STOP | commandId=%s | targetGeneration=%s | historyGeneration=%s",
                  self.instance_no,command["commandId"],
                  command.get("targetGeneration",command.get("target_generation")),
                  self.history_generation)
        self.bot.pause_trading()  # waits for an execution already holding the trade gate
        self.stopped = True
        # Do not race the source scan/state journal. The main loop takes this
        # same lock around each cycle and tick; the paused flag already blocks
        # any new order while we wait for that safe point.
        with self.operation_lock or nullcontext():
            try:
                self.bot.tick(force=True)
            except Exception as exc:
                self._log("CONTROL stop_reconcile_error | stage=drain | httpStatus=not_applicable | errorCode=%s | instanceNo=%s | command=STOP | commandId=%s | targetGeneration=%s | historyGeneration=%s",
                          type(exc).__name__,self.instance_no,command["commandId"],
                          command.get("targetGeneration",command.get("target_generation")),
                          self.history_generation)
            if getattr(self.bot, "busy", False) or self.bot.active():
                self._log("CONTROL stop_waiting | stage=drain | httpStatus=not_applicable | errorCode=work_in_flight | instanceNo=%s | command=STOP | commandId=%s | targetGeneration=%s | historyGeneration=%s",
                          self.instance_no,command["commandId"],
                          command.get("targetGeneration",command.get("target_generation")),
                          self.history_generation)
                self._save_marker()
                return
            self.bot.store.save()
        self._set_runtime_status("IDLE")
        self.marker.setdefault("commands", {})[command["commandId"]] = {
            "status": "stop_paused", "command": dict(command)}
        self._save_marker()
        self._finish_stop_ack(command)

    def _finish_stop_ack(self, command):
        """Persist STOP confirmation only after the server accepted its ACK."""
        try:
            self._ack(command, "applied")
        except _AckRetryDeferred:
            return
        except Exception:
            self._save_marker()
            return
        self.confirmed_stop = True
        self.marker.setdefault("commands", {})[command["commandId"]] = {
            "status": "applied", "command": dict(command)}
        self._save_marker()
        self._log("CONTROL stop_applied | stage=stopped | httpStatus=acknowledged | errorCode=none | instanceNo=%s | command=STOP | commandId=%s | targetGeneration=%s | historyGeneration=%s",
                  self.instance_no,command["commandId"],
                  command.get("targetGeneration",command.get("target_generation")),
                  self.history_generation)

    def _start(self, command):
        if not self.stopped or not self.confirmed_stop:
            self._fail_command(command, "START requires a previously confirmed STOP")
            return
        command_id = command["commandId"]
        self._set_runtime_status("STARTING")
        self._log("CONTROL start_started | stage=quiesce | httpStatus=not_applicable | errorCode=none | instanceNo=%s | command=START | commandId=%s | targetGeneration=%s | historyGeneration=%s",
                  self.instance_no, command_id,
                  command.get("targetGeneration", command.get("target_generation")),
                  self.history_generation)
        # The main loop remains the one and only trade cycle. Take its lock so
        # START cannot race a cycle/tick that was already finishing when STOP
        # was acknowledged. If recovery is still required, keep STARTING and
        # let the control worker retry the same command on its next poll.
        with self.operation_lock or nullcontext():
            try:
                if getattr(self.bot, "busy", False) or self.bot.active():
                    self._log("CONTROL start_waiting | stage=quiesce | httpStatus=not_applicable | errorCode=work_in_flight | instanceNo=%s | command=START | commandId=%s | targetGeneration=%s | historyGeneration=%s",
                              self.instance_no, command_id,
                              command.get("targetGeneration", command.get("target_generation")),
                              self.history_generation)
                    self.bot.tick(force=True)
                    if getattr(self.bot, "busy", False) or self.bot.active():
                        return
                if self.reload_settings:
                    self._log("CONTROL start_config_refresh | stage=config_refresh | httpStatus=requested | errorCode=none | instanceNo=%s | command=START | commandId=%s | targetGeneration=%s | historyGeneration=%s",
                              self.instance_no, command_id,
                              command.get("targetGeneration", command.get("target_generation")),
                              self.history_generation)
                    refreshed = self.reload_settings()
                    refreshed_generation = (refreshed.get("serverHistoryGeneration",
                                                           refreshed.get("historyGeneration"))
                        if isinstance(refreshed, dict) else
                        getattr(self.guard, "history_generation", self.history_generation))
                    if refreshed_generation != self.history_generation:
                        self.telemetry.pause_for_reset()
                        raise ControlError("History generation changed; RESET is required")
                    self._log("CONTROL start_config_refreshed | stage=config_refresh | httpStatus=accepted | errorCode=none | instanceNo=%s | command=START | commandId=%s | targetGeneration=%s | historyGeneration=%s",
                              self.instance_no, command_id,
                              command.get("targetGeneration", command.get("target_generation")),
                              self.history_generation)
                self.bot.store.save()
                # Persist a retryable transition before changing the live gate.
                self.marker.setdefault("commands", {})[command_id] = {
                    "status": "start_resuming", "command": dict(command)}
                self._save_marker()
                self._log("CONTROL start_resuming | stage=resume | httpStatus=not_applicable | errorCode=none | instanceNo=%s | command=START | commandId=%s | targetGeneration=%s | historyGeneration=%s",
                          self.instance_no, command_id,
                          command.get("targetGeneration", command.get("target_generation")),
                          self.history_generation)
                self.bot.resume_trading()
            except Exception as exc:
                self._set_runtime_status("IDLE")
                self._fail_command(command, self._safe_start_error(exc))
                return
            self.stopped = False
            self.confirmed_stop = False
            self.marker.setdefault("commands", {})[command_id] = {
                "status": "start_resumed", "command": dict(command)}
            self._set_runtime_status("LIVE")
            self._save_marker()
        if self.after_resume:
            self.after_resume()
        self._log("CONTROL start_resumed | stage=running | httpStatus=not_applicable | errorCode=none | instanceNo=%s | command=START | commandId=%s | targetGeneration=%s | historyGeneration=%s",
                  self.instance_no, command_id,
                  command.get("targetGeneration", command.get("target_generation")),
                  self.history_generation)
        self._finish_start_ack(command)

    def _finish_start_ack(self, command):
        """Finish a START acknowledgement after a crash-safe local resume."""
        try:
            self._ack(command, "applied", preserve_generation=True)
        except Exception:
            return
        self.marker.setdefault("commands", {})[command["commandId"]] = {
            "status": "applied", "command": dict(command)}
        self._save_marker()
        self._log("CONTROL start_applied | stage=acknowledged | httpStatus=accepted | errorCode=none | instanceNo=%s | command=START | commandId=%s | targetGeneration=%s | historyGeneration=%s",
                  self.instance_no, command["commandId"],
                  command.get("targetGeneration", command.get("target_generation")),
                  self.history_generation)
        # The ACK changes the panel state; publish a fresh account snapshot
        # immediately afterward. A failed metrics send must not undo START.
        try:
            self.bot.store.telemetry_due = True
            accepted = self.telemetry.publish(force=True)
            self._log("CONTROL start_snapshot | stage=publish | httpStatus=%s | errorCode=%s | instanceNo=%s | command=START | commandId=%s | targetGeneration=%s | historyGeneration=%s",
                      "queued" if accepted else "not_queued",
                      "none" if accepted else "metrics_unavailable",
                      self.instance_no, command["commandId"],
                      command.get("targetGeneration", command.get("target_generation")),
                      self.history_generation)
        except Exception as exc:
            self._log("CONTROL start_snapshot | stage=publish | httpStatus=not_available | errorCode=%s | instanceNo=%s | command=START | commandId=%s | targetGeneration=%s | historyGeneration=%s",
                      type(exc).__name__, self.instance_no, command["commandId"],
                      command.get("targetGeneration", command.get("target_generation")),
                      self.history_generation)

    @staticmethod
    def _safe_start_error(exc):
        kind = type(exc).__name__
        safe = {"ControlError": str(exc),
                "PermissionError": "Permission denied while resuming instance",
                "OSError": "Could not save instance state before resuming",
                "RuntimeError": "Trading cycle could not be resumed"}
        return safe.get(kind, "Trading cycle could not be resumed")

    def _reset(self, command, prior):
        self.telemetry.pause_for_reset()
        if not self.stopped:
            self._fail_reset(command, "Instance must be stopped before reset")
            return
        self._set_runtime_status("RESETTING")
        if getattr(self.bot, "busy", False) or self.bot.active():
            try:
                self.bot.tick(force=True)
            except Exception:
                pass
            if getattr(self.bot, "busy", False) or self.bot.active():
                return
        if not self.telemetry.wait_idle(0):
            return
        command_id = command["commandId"]
        if prior.get("status") != "reset_cleared":
            try:
                if self.prepare_reset:
                    self.prepare_reset()
                remove_instance_logs(self.bot_root, self.instance_no)
                self.bot = self.reset_runtime()
            except Exception as exc:
                self._fail_reset(command, self._safe_error(exc))
                return
            self.marker.setdefault("commands", {})[command_id] = {
                "status": "reset_cleared", "command": dict(command)}
            self._logs_identity = self._directory_identity()
            self._save_marker()
        try:
            result = self._ack(command, "applied")
            generation = result.get("historyGeneration") if isinstance(result, dict) else None
            if generation is None:
                remote = self.guard.refresh_instance_config()
                generation = remote.get("historyGeneration", self.history_generation)
                self._set_generation(generation)
            if self.reload_settings:
                self.reload_settings()
        except Exception:
            return
        self.marker.setdefault("commands", {})[command_id] = {"status": "applied"}
        # RESET only clears history and local logs. Keep the trading gate
        # closed until the user explicitly sends a START command.
        self.stopped = True
        self.confirmed_stop = True
        self.bot.pause_trading()
        self._set_runtime_status("IDLE")
        self.telemetry.resume_after_reset(self.history_generation)
        self._logs_identity = self._directory_identity()
        self._save_marker()

    @staticmethod
    def _safe_error(exc):
        kind = type(exc).__name__
        safe = {"ControlError": str(exc), "PermissionError": "Permission denied while clearing logs",
                "FileNotFoundError": "Instance log directory was not found",
                "OSError": "Could not safely clear instance logs"}
        return " ".join(safe.get(kind, "Could not safely reset instance logs").split())[:160]

    def _fail_reset(self, command, error):
        self._set_runtime_status("IDLE")
        try:
            self._ack(command, "failed", error)
        except Exception:
            return
        self._failed_commands.add(command["commandId"])
        self.telemetry.reset_pending = False

    def _fail_command(self, command, error):
        """Persist and acknowledge a safe command failure without side effects."""
        command_id = command["commandId"]
        safe_error = " ".join(str(error or "Command failed").split())[:160]
        self.marker.setdefault("commands", {})[command_id] = {
            "status": "failed", "command": dict(command), "error": safe_error}
        self._save_marker()
        try:
            self._ack(command, "failed", safe_error,
                      preserve_generation=command.get("command") == "START")
        except Exception:
            return
        self._failed_commands.add(command_id)
