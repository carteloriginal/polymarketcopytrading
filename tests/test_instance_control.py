import json
import tempfile
import unittest
import uuid
from pathlib import Path
from unittest.mock import patch

from cartel.control import InstanceControl, remove_instance_logs
from cartel.license import LicenseError


class FakeStore:
    def __init__(self, root, *, events=None):
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        self.state_path = self.root / "state.json"
        self.journal = self.root / "trades.jsonl"
        self.state = {"seq": 2, "telemetry_events": list(events or [])}
        self.telemetry_due = False
        self.journal.touch(exist_ok=True)
        self.save()

    def save(self):
        self.state_path.write_text(json.dumps(self.state))

    def commit(self, kind, data):
        if kind == "TELEMETRY_ACK":
            ids = set(data.get("eventIds", []))
            self.state["telemetry_events"] = [
                event for event in self.state.get("telemetry_events", [])
                if event.get("eventId") not in ids
            ]
        self.state["seq"] += 1
        self.journal.parent.mkdir(parents=True, exist_ok=True)
        with self.journal.open("a") as stream:
            stream.write(json.dumps({"seq": self.state["seq"]}) + "\n")
        self.save()


class FakeBot:
    def __init__(self, store):
        self.store = store
        self.busy = False
        self.paused = False
        self.orders = []
        self.tick_calls = 0
        self.resume_calls = 0

    def pause_trading(self):
        self.paused = True

    def resume_trading(self):
        self.resume_calls += 1
        self.paused = False

    def active(self):
        return list(self.orders)

    def tick(self, force=False):
        self.tick_calls += 1


class FakeTelemetry:
    def __init__(self):
        self.reset_pending = False
        self.history_reset_pending = False
        self.store = None
        self.publish_calls = 0

    def pause_for_reset(self):
        self.reset_pending = True

    def wait_idle(self, timeout=0):
        return True

    def resume_after_reset(self, generation=None):
        self.reset_pending = False
        self.history_reset_pending = False

    def mark_manual_history_reset(self):
        ids = [row["eventId"] for row in self.store.state.get("telemetry_events", [])]
        if ids:
            self.store.commit("TELEMETRY_ACK", {"eventIds": ids})
        self.history_reset_pending = True

    def publish(self, *, force=False):
        self.publish_calls += 1
        return force


class FakeGuard:
    instance_no = 4

    def __init__(self):
        self.history_generation = 1
        self.commands = []
        self.acks = []
        self.ack_generation = None

    def update_history_generation(self, generation):
        self.history_generation = generation

    def acknowledge_command(self, command_id, status, error=None):
        self.acks.append((command_id, status, error))
        if status == "applied" and self.ack_generation is not None:
            return {"historyGeneration": self.ack_generation}
        return {}

    def refresh_instance_config(self):
        return {"historyGeneration": self.history_generation}


def command(kind, *, generation=1):
    return {"commandId": str(uuid.uuid4()), "instanceNo": 4,
            "command": kind, "targetGeneration": generation}


class InstanceControlTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.logs = self.root / "logs"
        self.store = FakeStore(self.logs)
        self.bot = FakeBot(self.store)
        self.guard = FakeGuard()
        self.telemetry = FakeTelemetry()
        self.telemetry.store = self.store
        self.reset_count = 0
        self.config_refresh_count = 0

        def reset_runtime():
            self.reset_count += 1
            fresh = FakeStore(self.logs)
            self.bot.store = fresh
            self.telemetry.store = fresh
            return self.bot

        def reload_settings():
            self.config_refresh_count += 1
            return {"historyGeneration": self.guard.history_generation}

        self.control = InstanceControl(
            self.bot, self.guard, self.telemetry, self.logs,
            reset_runtime=reset_runtime, reload_settings=reload_settings,
        )

    def tearDown(self):
        self.temp.cleanup()

    def test_stop_then_reset_and_duplicate_delivery_are_idempotent(self):
        stop = command("STOP")
        self.guard.commands = [stop]
        self.control.process_one()
        self.assertTrue(self.bot.paused)
        self.assertEqual(self.guard.acks[-1][1], "applied")
        reset = command("RESET")
        reset["targetGeneration"] = 2
        (self.logs / "old.log").write_text("old history")
        (self.root / "instance.yaml").write_text("keep settings")
        self.guard.commands = [reset]
        self.guard.ack_generation = 2
        self.control.process_one()
        self.assertTrue(self.bot.paused)
        self.assertEqual(self.bot.resume_calls, 0)
        self.assertEqual(self.bot.instance_status, "IDLE")
        self.assertEqual(self.reset_count, 1)
        self.assertEqual(self.guard.history_generation, 2)
        self.assertFalse((self.logs / "old.log").exists())
        self.assertTrue((self.root / "instance.yaml").exists())
        self.assertEqual(self.guard.acks[-1][1], "applied")
        self.control.process_one()  # Same command remains in a stale config response.
        self.assertTrue(self.bot.paused)
        self.assertEqual(self.bot.resume_calls, 0)
        self.assertEqual(self.reset_count, 1)
        self.assertEqual(self.guard.acks[-1][1], "applied")

    def test_duplicate_stop_is_applied_once(self):
        stop = command("STOP")
        self.guard.commands = [stop]
        self.control.process_one()
        ack_count = len(self.guard.acks)
        self.control.process_one()
        self.assertTrue(self.bot.paused)
        self.assertTrue(self.control.confirmed_stop)
        self.assertEqual(len(self.guard.acks), ack_count)

    def test_stop_ack_retries_after_temporary_failure(self):
        stop = command("STOP")
        self.guard.commands = [stop]
        original = self.guard.acknowledge_command
        attempts = {"count": 0}

        def fail_once(command_id, status, error=None):
            attempts["count"] += 1
            if attempts["count"] == 1:
                raise OSError("temporary network failure")
            return original(command_id, status, error)

        self.guard.acknowledge_command = fail_once
        self.control.process_one()
        self.assertTrue(self.bot.paused)
        self.assertFalse(self.control.confirmed_stop)
        retry_key = (stop["commandId"], "applied")
        self.control._ack_retry[retry_key] = (0.0, 1)
        self.control.process_one()
        self.assertTrue(self.control.confirmed_stop)
        self.assertEqual(attempts["count"], 2)

    def test_ack_authorization_refusal_keeps_bot_stopped_unconfirmed(self):
        stop = command("STOP")
        self.guard.commands = [stop]

        def denied(*_args, **_kwargs):
            raise LicenseError("ack rejected", stage="control_ack",
                               http_status=401, error_code="invalid_account_key")

        self.guard.acknowledge_command = denied
        self.control.process_one()
        self.assertTrue(self.bot.paused)
        self.assertTrue(self.control.stopped)
        self.assertFalse(self.control.confirmed_stop)
        self.assertEqual(self.control.marker["commands"][stop["commandId"]]["status"],
                         "stop_paused")

    def test_stop_is_independent_of_telemetry_send_failure(self):
        stop = command("STOP")
        self.guard.commands = [stop]
        self.telemetry.send_error = LicenseError("metrics token rejected")
        self.control.process_one()
        self.assertTrue(self.bot.paused)
        self.assertTrue(self.control.confirmed_stop)

    def test_start_resumes_once_acknowledges_and_publishes_fresh_snapshot(self):
        stop = command("STOP")
        self.guard.commands = [stop]
        self.control.process_one()
        start = command("START")
        self.guard.commands = [start]
        self.guard.ack_generation = 9
        self.control.process_one()
        self.assertFalse(self.bot.paused)
        self.assertEqual(self.bot.resume_calls, 1)
        self.assertEqual(self.control.history_generation, 1)
        self.assertEqual(self.guard.history_generation, 1)
        self.assertEqual(self.guard.acks[-1][0:2], (start["commandId"], "applied"))
        self.assertEqual(self.telemetry.publish_calls, 1)
        self.assertEqual(self.config_refresh_count, 1)
        self.assertEqual(self.bot.instance_status, "LIVE")
        # The server may return the same command in another config response.
        self.control.process_one()
        self.assertEqual(self.bot.resume_calls, 1)
        self.assertEqual(self.telemetry.publish_calls, 1)
        self.assertEqual(self.config_refresh_count, 1)

    def test_start_refuses_to_cross_history_generation_and_keeps_idle(self):
        self.control.stopped = True
        self.control.confirmed_stop = True
        self.bot.pause_trading()
        start = command("START")
        self.guard.commands = [start]
        self.control.reload_settings = lambda: {"historyGeneration": 2}
        self.control.process_one()
        self.assertTrue(self.bot.paused)
        self.assertEqual(self.bot.instance_status, "IDLE")
        self.assertTrue(self.telemetry.reset_pending)
        self.assertEqual(self.guard.acks[-1][1], "failed")
        self.assertIn("RESET is required", self.guard.acks[-1][2])
        self.assertEqual(self.telemetry.publish_calls, 0)

    def test_start_waits_for_inflight_work_then_resumes_same_cycle(self):
        self.control.stopped = True
        self.control.confirmed_stop = True
        self.bot.pause_trading()
        self.bot.orders = [{"id": "active"}]
        start = command("START")
        self.guard.commands = [start]
        self.control.process_one()
        self.assertTrue(self.bot.paused)
        self.assertEqual(self.bot.instance_status, "STARTING")
        self.assertFalse(self.guard.acks)
        self.bot.orders.clear()
        self.control.process_one()
        self.assertFalse(self.bot.paused)
        self.assertEqual(self.guard.acks[-1][1], "applied")
        self.assertEqual(self.bot.resume_calls, 1)

    def test_start_ack_retries_without_starting_a_second_cycle(self):
        self.control.stopped = True
        self.control.confirmed_stop = True
        self.bot.pause_trading()
        start = command("START")
        self.guard.commands = [start]
        original = self.guard.acknowledge_command
        attempts = {"count": 0}

        def fail_once(command_id, status, error=None):
            if command_id == start["commandId"] and status == "applied":
                attempts["count"] += 1
                if attempts["count"] == 1:
                    raise OSError("temporary network failure")
            return original(command_id, status, error)

        self.guard.acknowledge_command = fail_once
        self.control.process_one()
        self.assertFalse(self.bot.paused)
        self.assertEqual(self.bot.resume_calls, 1)
        self.assertEqual(self.control.marker["commands"][start["commandId"]]["status"],
                         "start_resumed")
        self.control._ack_retry[(start["commandId"], "applied")] = (0.0, 1)
        self.control.process_one()
        self.assertEqual(self.guard.acks[-1][1], "applied")
        self.assertEqual(self.bot.resume_calls, 1)
        self.assertEqual(self.telemetry.publish_calls, 1)

    def test_start_failure_is_acknowledged_and_stays_idle(self):
        self.control.stopped = True
        self.control.confirmed_stop = True
        self.bot.pause_trading()
        self.bot.resume_trading = lambda: (_ for _ in ()).throw(RuntimeError("secret details"))
        start = command("START")
        self.guard.commands = [start]
        self.control.process_one()
        self.assertTrue(self.bot.paused)
        self.assertEqual(self.bot.instance_status, "IDLE")
        self.assertEqual(self.guard.acks[-1][1], "failed")
        self.assertEqual(self.guard.acks[-1][2], "Trading cycle could not be resumed")

    def test_reset_failure_is_failed_and_keeps_other_files_untouched(self):
        self.control.stopped = True
        self.bot.pause_trading()
        marker_before = self.control.marker_path.read_bytes()
        sibling = self.root / "instance.yaml"
        sibling.write_text("keep settings")
        reset = command("RESET")
        self.guard.commands = [reset]
        with patch("cartel.control.shutil.rmtree", side_effect=PermissionError):
            self.control.process_one()
        self.assertEqual(self.guard.acks[-1][1], "failed")
        self.assertEqual(self.reset_count, 0)
        self.assertTrue(sibling.exists())
        self.assertTrue((self.logs / "state.json").exists())
        self.assertEqual(self.control.marker_path.read_bytes(), marker_before)

    def test_manual_log_clear_discards_old_queue_and_sets_history_reset(self):
        self.control.stopped = True
        self.store.state["telemetry_events"] = [{"eventId": "stale"}]
        self.store.journal.unlink()
        self.assertTrue(self.control.check_manual_log_clear())
        self.assertEqual(self.store.state["telemetry_events"], [])
        self.assertTrue(self.telemetry.history_reset_pending)
        self.assertTrue(self.store.journal.exists())

    def test_rejects_log_symlink_without_following_or_deleting_target(self):
        external = self.root / "external"
        external.mkdir()
        (external / "keep.txt").write_text("keep")
        self.logs.rename(self.root / "logs-original")
        self.logs.symlink_to(external, target_is_directory=True)
        with self.assertRaisesRegex(Exception, "symbolic link"):
            remove_instance_logs(self.root, 4)
        self.assertTrue((external / "keep.txt").exists())


if __name__ == "__main__":
    unittest.main()
