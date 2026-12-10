"""Fail-closed client for the CryptoCartel robot license API."""
from __future__ import annotations

import datetime as _datetime
import ipaddress
import logging
import math
import os
import re
import socket
import signal
import threading
import time
import uuid
from urllib.parse import urlsplit, urlunsplit

import requests
from requests.adapters import HTTPAdapter
from urllib3.connection import HTTPSConnection
from urllib3.connectionpool import HTTPSConnectionPool


BASE_URL = "https://keys.cryptocartel.cc"
CONFIG_URL = os.environ.get("CRYPTOCARTEL_CONFIG_URL", "https://cryptocartel.trade/api/robot/config")
HEARTBEAT_SECONDS = 30  # Keep lease renewal responsive; transient errors are retried.
LEASE_SECONDS = 600  # Must match the server-issued lease duration.
OFFLINE_GRACE_SECONDS = 600  # Last-known-good config is trusted for at most 10 minutes.
_WALLET = re.compile(r"0x[0-9a-f]{40}")
_ROUTE_LOG_LOCK = threading.Lock()
_ROUTE_LOGGED = False


class _IPv4HTTPSConnection(HTTPSConnection):
    """Resolve license hosts to IPv4 while preserving TLS SNI/hostname checks."""

    @property
    def host(self):
        return self._license_dns_host.rstrip(".")

    @host.setter
    def host(self, value):
        self._license_dns_host = value

    @property
    def _dns_host(self):
        return socket.getaddrinfo(
            self._license_dns_host, self.port, socket.AF_INET, socket.SOCK_STREAM
        )[0][4][0]

    @_dns_host.setter
    def _dns_host(self, value):
        self._license_dns_host = value

    def connect(self):
        global _ROUTE_LOGGED
        # urllib3 connects to the IPv4 address returned by _dns_host, while
        # HTTPSConnection.host stays the DNS name used for SNI/certificate checks.
        super().connect()
        peer = self.sock.getpeername()[0]
        if ipaddress.ip_address(peer).version != 4:
            self.close()
            raise OSError("License API connection did not use IPv4")
        local = self.sock.getsockname()[0]
        with _ROUTE_LOG_LOCK:
            if not _ROUTE_LOGGED:
                # License validation runs before the dashboard/runtime logger
                # exists, so print the actual socket route directly at startup.
                # The source address is what the license service sees and is
                # the only route detail needed in the startup display.
                print(f"\nLICENSE NETWORK: source IPv4 {local}", flush=True)
                _ROUTE_LOGGED = True


class _IPv4HTTPSConnectionPool(HTTPSConnectionPool):
    ConnectionCls = _IPv4HTTPSConnection


class _FamilyHTTPAdapter(HTTPAdapter):
    def __init__(self, family, *args, **kwargs):
        self._family = family
        super().__init__(*args, **kwargs)

    def init_poolmanager(self, connections, maxsize, block=False, **pool_kwargs):
        super().init_poolmanager(connections, maxsize, block=block, **pool_kwargs)
        classes = dict(self.poolmanager.pool_classes_by_scheme)
        if self._family == socket.AF_INET:
            classes["https"] = _IPv4HTTPSConnectionPool
        self.poolmanager.pool_classes_by_scheme = classes


def _direct_license_session(family):
    """License checks use the bot server's IPv4, never its trading proxy."""
    session = requests.Session()
    session.trust_env = False
    session.mount("https://", _FamilyHTTPAdapter(family))
    return session


def _config_session():
    """Keep the separately hosted configuration API on normal DNS selection."""
    session = requests.Session()
    session.trust_env = False
    return session


class LicenseError(RuntimeError):
    """Safe-to-display license failure; never contains request data."""

    def __init__(self, message, *, stage=None, http_status=None, error_code=None):
        super().__init__(message)
        self.stage = stage
        self.http_status = http_status
        self.error_code = error_code


def _response_error_code(response):
    """Extract a bounded machine-readable error code, never response text."""
    try:
        value = response.json()
    except (ValueError, TypeError, AttributeError, requests.exceptions.JSONDecodeError):
        return None
    if not isinstance(value, dict):
        return None
    error = value.get("error") or value.get("code")
    if isinstance(error, dict):
        error = error.get("code")
    if isinstance(error, str) and re.fullmatch(r"[A-Za-z0-9_.-]{1,80}", error):
        return error
    return None


def _timestamp(value):
    if not isinstance(value, str):
        raise LicenseError("License API response is missing the lease expiry")
    try:
        parsed = _datetime.datetime.fromisoformat(value.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=_datetime.timezone.utc)
        return parsed.timestamp()
    except (TypeError, ValueError, OverflowError):
        raise LicenseError("License API returned an invalid lease expiry") from None


def apply_instance_config(config, remote):
    """Overlay the server-owned instance fields before normal config validation."""
    if not isinstance(remote, dict):
        raise LicenseError("License API response is missing instance.config")
    raw_traders = remote.get("traders")
    if raw_traders is None:
        raw_traders = remote.get("assignedTraders")
    if raw_traders is None:
        trader = remote.get("trader")
        if not isinstance(trader, dict):
            raise LicenseError("License API returned an invalid trader assignment")
        raw_traders = [dict(trader, ratio=remote.get("ratio"))]
    if (not isinstance(raw_traders, list) or not raw_traders or len(raw_traders) > 10 or
            any(not isinstance(item, dict) for item in raw_traders)):
        raise LicenseError("License API returned an invalid trader assignment (maximum 10)")
    try:
        default_ratio = remote.get("ratio")
        if default_ratio is None:
            default_ratio = raw_traders[0].get("ratio", raw_traders[0].get("multiplier"))
        ratio = float(default_ratio)
    except (KeyError, TypeError, ValueError, OverflowError):
        raise LicenseError("License API returned an invalid trader ratio") from None
    if not math.isfinite(ratio) or not 0.001 <= ratio <= 100:
        raise LicenseError("Assigned ratio is outside the range supported by this robot")
    assigned_traders = []
    seen_wallets = set()
    seen_names = set()
    for item in raw_traders:
        wallet = str(item.get("wallet", "")).lower()
        name = item.get("name")
        if (not _WALLET.fullmatch(wallet) or not isinstance(name, str) or not name.strip()
                or wallet in seen_wallets):
            raise LicenseError("License API returned an invalid trader assignment")
        name=name.strip()
        # Source identity is keyed by trader name throughout position and
        # event tracking. Duplicate labels would merge two wallets' signals.
        if name.casefold() in seen_names:
            raise LicenseError("License API returned duplicate trader names")
        seen_wallets.add(wallet);seen_names.add(name.casefold())
        assigned = dict(name=name, wallet=wallet, multiplier=ratio)
        item_filters = item.get("marketFilters", item.get("market_filters"))
        if item_filters is not None:
            assigned["marketFilters"] = item_filters
        assigned_traders.append(assigned)
    categories = remote.get("marketCategories") or []
    if (not isinstance(categories, list) or any(not isinstance(item, dict) or
            not re.fullmatch(r"[a-z][a-z0-9_]{1,39}", str(item.get("code", ""))) or
            not isinstance(item.get("enabled"), bool) for item in categories)):
        raise LicenseError("License API returned invalid market categories")
    if not categories:
        raise LicenseError("License API did not provide the current market category catalog")
    category_keys = {item["code"] for item in categories if item["enabled"]}
    market_filters = remote.get("marketFilters")
    if market_filters is None:
        market_filters = {}
    if (not isinstance(market_filters, dict) or
            any(key not in category_keys or not isinstance(value, bool)
                for key, value in market_filters.items())):
        raise LicenseError("License API returned invalid market filters")
    market_filters = {key: market_filters.get(key, True) for key in category_keys}
    for assigned in assigned_traders:
        filters = assigned.get("marketFilters")
        if filters is None:
            continue
        if (not isinstance(filters, dict) or
                any(key not in category_keys or not isinstance(value, bool)
                    for key, value in filters.items())):
            raise LicenseError("License API returned invalid trader market filters")
        assigned["marketFilters"] = {key: filters.get(key, market_filters.get(key, True))
                                     for key in category_keys}
    copy_combos = remote.get("copyCombos", True)
    if not isinstance(copy_combos, bool):
        raise LicenseError("License API returned an invalid combo-market setting")
    config["assigned_traders"] = assigned_traders
    config["assigned_trader"] = assigned_traders[0]
    config["ratio"] = ratio
    config["market_filters"] = dict(market_filters)
    config["market_categories"] = categories
    config["copy_combos"] = copy_combos
    config["copy_event_combinations"] = copy_combos
    config["_server_assigned_ratio"] = True
    config["_license_config_updated_at"] = remote.get("updatedAt")
    is_stopped = remote.get("isStopped", False)
    if not isinstance(is_stopped, bool):
        raise LicenseError("License API returned an invalid instance control state")
    generation = remote.get("historyGeneration", 0)
    if isinstance(generation, bool) or not isinstance(generation, int) or generation < 0:
        raise LicenseError("License API returned an invalid history generation")
    raw_commands = remote.get("commands", [])
    if not isinstance(raw_commands, list) or len(raw_commands) > 100:
        raise LicenseError("License API returned invalid instance commands")
    commands = []
    for item in raw_commands:
        if not isinstance(item, dict):
            raise LicenseError("License API returned an invalid instance command")
        command_id = item.get("commandId")
        try:
            parsed_id = uuid.UUID(str(command_id))
        except (ValueError, TypeError, AttributeError):
            raise LicenseError("License API returned an invalid command ID") from None
        command_instance = item.get("instanceNo")
        command = item.get("command")
        # Public config currently emits targetGeneration. Accept the database
        # spelling too during a rolling server deployment.
        camel_generation = item.get("targetGeneration")
        snake_generation = item.get("target_generation")
        if (camel_generation is not None and snake_generation is not None
                and camel_generation != snake_generation):
            raise LicenseError("License API returned conflicting command generations")
        target_generation = (camel_generation if camel_generation is not None
                             else snake_generation)
        if (isinstance(command_instance, bool) or not isinstance(command_instance, int)
                or command_instance < 1 or command not in {"STOP", "RESET", "START"}
                or isinstance(target_generation, bool) or not isinstance(target_generation, int)
                or target_generation < 0):
            raise LicenseError("License API returned an invalid instance command")
        normalized_command = {"commandId": str(parsed_id), "instanceNo": command_instance,
                              "command": command, "targetGeneration": target_generation}
        if command == "RESET":
            start_after_reset = item.get("startAfterReset", False)
            if not isinstance(start_after_reset, bool) or start_after_reset:
                raise LicenseError("License API returned an unsafe RESET command")
            normalized_command["startAfterReset"] = False
        commands.append(normalized_command)
    config["history_generation"] = generation
    config["commands"] = commands
    return config


class LicenseSession:
    """Owns one process UUID, its numbered lease, and its heartbeat thread."""

    def __init__(self, instance_no, key=None, *, base_url=BASE_URL, config_url=CONFIG_URL,
                 post=None, get=None, control_post=None):
        if isinstance(instance_no, bool) or not isinstance(instance_no, int) or instance_no < 1:
            raise LicenseError("instance_no must be a positive integer")
        self.instance_no = instance_no
        self.key = (key if key is not None else os.environ.get("CRYPTOCARTEL_LICENSE_KEY", "")).strip()
        if not re.fullmatch(r"[0-9a-fA-F]{64}", self.key):
            raise LicenseError("Set a 64-character CRYPTOCARTEL_LICENSE_KEY in robot/.env")
        self.key = self.key.lower()
        self.base_url = base_url.rstrip("/")
        self.config_url = config_url
        self.instance_id = str(uuid.uuid4())
        self._http_session = _direct_license_session(socket.AF_INET) if post is None else None
        self._config_http_session = _config_session() if get is None else None
        self._post = post or self._http_session.post
        self._get = get or self._config_http_session.get
        self._control_post = (control_post or
                              (self._config_http_session.post if self._config_http_session
                               else self._post))
        self._stop = threading.Event()
        self._lock = threading.RLock()
        self._token_refresh_lock = threading.Lock()
        self._lease_until = 0.0
        self._config_until = 0.0
        self._active = False
        self._acquired = False
        self._fatal = None
        self._server_config = None
        self._access_token = None
        self._access_token_expires_at = None
        self._runtime_status = ""
        self._runtime_status_until = 0.0
        self._runtime_statuses = {}
        self._heartbeat = threading.Thread(target=self._heartbeat_loop,
                                           name="license-heartbeat", daemon=True)
        self._old_sigterm = None

    @property
    def config(self):
        with self._lock:
            return dict(self._server_config or {})

    @property
    def access_token(self):
        with self._lock:
            return self._access_token

    @property
    def access_token_expires_at(self):
        with self._lock:
            return self._access_token_expires_at

    @property
    def history_generation(self):
        with self._lock:
            return int((self._server_config or {}).get("historyGeneration", 0))

    @property
    def commands(self):
        with self._lock:
            return list((self._server_config or {}).get("commands", []))

    def refresh_instance_config(self, *, preserve_history_generation=False):
        """Fetch current settings without renewing or logging the license key."""
        remote = self._request_instance_config()
        validated = apply_instance_config({}, remote)
        with self._lock:
            current = self._server_config or {}
            updated = dict(remote)
            local_generation = int(current.get("historyGeneration", 0))
            updated["historyGeneration"] = (local_generation if preserve_history_generation
                                             else validated["history_generation"])
            updated["commands"] = validated["commands"]
            self._server_config = updated
            self._config_until = time.time() + OFFLINE_GRACE_SECONDS
        result = dict(updated)
        if preserve_history_generation:
            # Return the server's observed generation for a safe comparison,
            # while leaving the bot's active history generation untouched.
            result["serverHistoryGeneration"] = validated["history_generation"]
        return result

    def acknowledge_command(self, command_id, status, error=None):
        """Acknowledge one validated instance command using the config API key."""
        if status not in {"applied", "failed"}:
            raise ValueError("invalid command acknowledgement status")
        payload = {"instanceNo": self.instance_no, "commandId": str(command_id),
                   "status": status}
        if status == "failed":
            safe_error = " ".join(str(error or "Command failed").split())[:160]
            payload["error"] = safe_error or "Command failed"
        parts = urlsplit(self.config_url)
        path = parts.path.rstrip("/")
        if not path.endswith("/config"):
            raise LicenseError("Robot config URL cannot be used for command acknowledgements")
        ack_url = urlunsplit((parts.scheme, parts.netloc,
                              path[:-len("/config")] + "/control/ack", "", ""))
        try:
            response = self._control_post(
                ack_url, json=payload, timeout=(5, 10),
                headers={"Accept": "application/json", "Authorization": f"Bearer {self.key}"}
            )
        except requests.RequestException as exc:
            raise _TemporaryConfigError(type(exc).__name__, stage="control_ack",
                                        error_code=type(exc).__name__) from None
        response_code=_response_error_code(response)
        logging.getLogger("cartel.live").info(
            "CONTROL ack_http_response | stage=ack | httpStatus=%s | errorCode=%s | instanceNo=%s | commandId=%s | historyGeneration=%s",
            response.status_code,response_code or "none",self.instance_no,
            command_id,self.history_generation)
        if response.status_code == 429 or response.status_code >= 500:
            raise _TemporaryConfigError(f"ack HTTP {response.status_code}",
                http_status=response.status_code,
                error_code=response_code or f"http_{response.status_code}",
                stage="control_ack")
        if response.status_code not in (200, 201, 204):
            code = response_code or f"http_{response.status_code}"
            raise LicenseError(
                f"Robot control acknowledgement rejected (HTTP {response.status_code})",
                stage="control_ack", http_status=response.status_code, error_code=code)
        result = {}
        if response.status_code != 204:
            try:
                result = response.json()
            except (ValueError, requests.exceptions.JSONDecodeError):
                result = {}
        if isinstance(result, dict) and result.get("ok") is False:
            raise LicenseError("Robot control acknowledgement was not applied",
                               stage="control_ack", http_status=response.status_code,
                               error_code=_response_error_code(response))
        generation = result.get("historyGeneration") if isinstance(result, dict) else None
        if generation is not None:
            if isinstance(generation, bool) or not isinstance(generation, int) or generation < 0:
                raise LicenseError("Robot control acknowledgement returned an invalid generation")
        return result if isinstance(result, dict) else {}

    def update_history_generation(self, generation):
        if isinstance(generation, bool) or not isinstance(generation, int) or generation < 0:
            raise LicenseError("Invalid history generation")
        with self._lock:
            self._server_config = dict(self._server_config or {})
            self._server_config["historyGeneration"] = generation

    def refresh_access_token(self):
        """Renew the short-lived telemetry token after an authorization rejection."""
        with self._token_refresh_lock:
            try:
                result=self._request("/v1/robot/validate")
                remote_config=(self._request_instance_config()
                               if result.get("valid") is True else None)
                retry=self._accept(result,remote_config=remote_config)
            except LicenseError as exc:
                # An explicit validation/config rejection must fail closed.
                # Temporary transport failures use _TemporaryConfigError and
                # retain only the bounded lease grace handled by the heartbeat.
                with self._lock:
                    self._active=False
                    self._fatal=str(exc)
                logging.getLogger("cartel.live").error(
                    "LICENSE token_refresh_rejected | stage=%s | httpStatus=%s | errorCode=%s | instanceNo=%s | historyGeneration=%s",
                    getattr(exc,"stage",None) or "validate",
                    getattr(exc,"http_status",None) or "unknown",
                    getattr(exc,"error_code",None) or type(exc).__name__,
                    self.instance_no,self.history_generation)
                raise
            with self._lock:
                fatal=self._fatal
                active=self._active
                token=self._access_token
            if retry is not None or fatal or not active or not token:
                raise LicenseError(fatal or "License token refresh was not accepted")
            logging.getLogger("cartel.live").info(
                "LICENSE token_refresh | stage=validate | httpStatus=200 | instanceNo=%s | historyGeneration=%s | expiresInSeconds=%s",
                self.instance_no, self.history_generation,
                max(0, int(self._access_token_expires_at - time.time()))
                if self._access_token_expires_at is not None else "unknown")
            return token

    def set_runtime_status(self, message, *, seconds=15, source="default"):
        """Publish a short-lived dashboard notice from background workers."""
        with self._lock:
            key=str(source or "default")
            if not message:
                self._runtime_statuses.pop(key,None)
            else:
                now=time.monotonic()
                text=str(message)
                self._runtime_statuses[key]=(text,now+max(0,seconds),now)
            # Keep the legacy fields in sync for older integrations.
            self._runtime_status=str(message or "")
            self._runtime_status_until=time.monotonic()+max(0,seconds) if message else 0.0

    def runtime_status(self):
        with self._lock:
            now=time.monotonic()
            self._runtime_statuses={key:value for key,value in self._runtime_statuses.items()
                                    if value[1]>now}
            if self._runtime_statuses:
                return max(self._runtime_statuses.values(),key=lambda item:item[2])[0]
            if now >= self._runtime_status_until:self._runtime_status=""
            return self._runtime_status

    def _status_text(self, english, russian):
        from .i18n import current_locale
        return russian if current_locale() == "ru" else english

    @staticmethod
    def _startup_status(message):
        # During initial license acquisition the dashboard is not running yet.
        # Reuse one terminal line so retries do not accumulate in scrollback.
        print("\r\033[2K\033[33m " + message + "\033[0m", end="", flush=True)

    @staticmethod
    def _clear_startup_status():
        print("\r\033[2K", end="", flush=True)

    def _request(self, endpoint):
        payload = {"key": self.key, "instanceId": self.instance_id,
                   "instanceNo": self.instance_no}
        if endpoint == "/v1/robot/validate":
            payload["configCapabilities"] = ["marketFilters"]
        try:
            response = self._post(
                self.base_url + endpoint, json=payload,
                timeout=(5, 10), headers={"Accept": "application/json"}
            )
        except requests.RequestException as exc:
            raise _TemporaryLicenseError(type(exc).__name__) from None
        if response.status_code == 429 or response.status_code >= 500:
            retry = response.headers.get("Retry-After", "")
            try:
                retry_after = max(1, min(300, int(retry)))
            except (TypeError, ValueError):
                retry_after = HEARTBEAT_SECONDS
            code=_response_error_code(response) or f"http_{response.status_code}"
            logging.getLogger("cartel.live").warning(
                "LICENSE validate_temporary_failure | stage=validate | httpStatus=%s | errorCode=%s | instanceNo=%s",
                response.status_code,code,self.instance_no)
            raise _TemporaryLicenseError(f"HTTP {response.status_code}", retry_after,
                stage="validate",http_status=response.status_code,error_code=code)
        if response.status_code != 200:
            # The currently deployed legacy route has returned HTTP 400
            # invalid_request for this v1.2 request. Never inspect/log its body.
            logging.getLogger("cartel.live").warning(
                "LICENSE validate_rejected | stage=validate | httpStatus=%s | errorCode=%s | instanceNo=%s",
                response.status_code,_response_error_code(response) or f"http_{response.status_code}",
                self.instance_no)
            raise LicenseError(
                f"License API rejected the v1.2 request (HTTP {response.status_code}); "
                "the server API/migration may need activation",
                stage="license_validate", http_status=response.status_code,
                error_code=_response_error_code(response)
            )
        try:
            result = response.json()
        except (ValueError, requests.exceptions.JSONDecodeError):
            raise LicenseError("License API returned a non-JSON response") from None
        if not isinstance(result, dict):
            raise LicenseError("License API returned an invalid response")
        return result

    def _request_instance_config(self):
        """Read this numbered instance's current settings from the account API."""
        try:
            response = self._get(
                self.config_url, params={"instanceNo": self.instance_no}, timeout=(5, 10),
                headers={"Accept": "application/json", "Authorization": f"Bearer {self.key}"}
            )
        except requests.RequestException as exc:
            raise _TemporaryConfigError(type(exc).__name__) from None
        if response.status_code == 429 or response.status_code >= 500:
            retry = response.headers.get("Retry-After", "")
            try:
                retry_after = max(1, min(300, int(retry)))
            except (TypeError, ValueError):
                retry_after = HEARTBEAT_SECONDS
            code=_response_error_code(response) or f"http_{response.status_code}"
            logging.getLogger("cartel.live").warning(
                "CONTROL config_temporary_failure | stage=config | httpStatus=%s | errorCode=%s | instanceNo=%s | historyGeneration=%s",
                response.status_code,code,self.instance_no,self.history_generation)
            raise _TemporaryConfigError(f"config HTTP {response.status_code}", retry_after,
                stage="robot_config",http_status=response.status_code,error_code=code)
        if response.status_code != 200:
            code=_response_error_code(response) or f"http_{response.status_code}"
            logging.getLogger("cartel.live").warning(
                "CONTROL config_rejected | stage=config | httpStatus=%s | errorCode=%s | instanceNo=%s | historyGeneration=%s",
                response.status_code,code,self.instance_no,self.history_generation)
            raise LicenseError(
                f"Robot config API rejected instance #{self.instance_no} "
                f"(HTTP {response.status_code})",stage="robot_config",
                http_status=response.status_code,error_code=code
            )
        try:
            payload = response.json()
        except (ValueError, requests.exceptions.JSONDecodeError):
            raise LicenseError("Robot config API returned a non-JSON response") from None
        if not isinstance(payload, dict):
            raise LicenseError("Robot config API returned an invalid response")
        if isinstance(payload.get("instances"), list):
            remote = next((item for item in payload["instances"]
                           if isinstance(item, dict) and
                           item.get("instanceId") == self.instance_no), None)
        else:
            remote = payload
        if not isinstance(remote, dict) or remote.get("instanceId") != self.instance_no:
            raise LicenseError(f"Robot config API has no settings for instance #{self.instance_no}")
        commands = remote.get("commands") if isinstance(remote.get("commands"), list) else []
        for command in commands:
            if (isinstance(command, dict) and command.get("instanceNo") == self.instance_no
                    and command.get("command") in {"STOP", "RESET", "START"}):
                generation = command.get("targetGeneration", command.get("target_generation"))
                logging.getLogger("cartel.live").info(
                    "CONTROL config_received | stage=config | httpStatus=200 | instanceNo=%s | command=%s | commandId=%s | targetGeneration=%s | historyGeneration=%s",
                    self.instance_no, command.get("command"), command.get("commandId"),
                    generation, remote.get("historyGeneration", 0))
        return remote

    def _accept(self, result, *, initial=False, remote_config=None, config_refreshed=True):
        if result.get("valid") is not True:
            reason = result.get("reason")
            if reason == "instance_in_use":
                raise LicenseError(
                    f"License instance #{self.instance_no} is already active in another process",
                    stage="validate", http_status=200, error_code="instance_in_use"
                )
            if isinstance(reason, str) and re.fullmatch(r"[a-z0-9_-]{1,80}", reason):
                raise LicenseError(f"License validation denied ({reason})",
                                   stage="validate", http_status=200, error_code=reason)
            raise LicenseError("License validation was denied by the server",
                               stage="validate", http_status=200,
                               error_code="validation_denied")
        instance = result.get("instance")
        remote = remote_config if remote_config is not None else (
            instance.get("config") if isinstance(instance, dict) else None)
        if isinstance(remote, dict):
            # Ignore the retired server field, including during a rolling deploy.
            remote = {key: value for key, value in remote.items()
                      if key != "interfaceLanguage"}
        # Validate the assigned fields before accepting this lease.
        apply_instance_config({}, remote)
        lease_until = _timestamp(result.get("leaseExpiresAt"))
        if lease_until <= time.time():
            raise LicenseError("License API returned an expired lease")
        if lease_until > time.time() + LEASE_SECONDS + 30:
            raise LicenseError("License API returned an invalid lease duration")
        with self._lock:
            if not initial and self._server_config is not None:
                changed = {key for key in set(remote) | set(self._server_config)
                           if key != "updatedAt" and remote.get(key) != self._server_config.get(key)}
                # These are server-owned runtime settings. A STOP/START pair
                # applies them through the normal config loader; they must not
                # revoke a valid license lease merely because the operator
                # edited an assignment or its copy policy in the web panel.
                source_assignment_fields={"trader","traders","assignedTraders",
                                          "ratio","marketCategories","marketFilters",
                                          "copyCombos","commands","historyGeneration",
                                          "isStopped"}
                if changed and not changed <= source_assignment_fields:
                    self._fatal = "Server instance configuration changed; restart this robot to apply it"
                    self._active = False
                    return 0
            self._server_config = dict(remote)
            access_token = result.get("accessToken")
            if not isinstance(access_token, str) or len(access_token) < 32:
                raise LicenseError("License API response is missing its access token")
            token_expiry = None
            if result.get("accessTokenExpiresAt") is not None:
                token_expiry = _timestamp(result.get("accessTokenExpiresAt"))
                if token_expiry <= time.time():
                    raise LicenseError("License API returned an expired access token",
                                       stage="license_validate", error_code="expired_access_token")
                if token_expiry > time.time() + 120:
                    raise LicenseError("License API returned an invalid access token lifetime",
                                       stage="license_validate", error_code="invalid_access_token_lifetime")
            self._access_token = access_token
            self._access_token_expires_at = token_expiry
            self._lease_until = lease_until
            if config_refreshed:
                self._config_until = time.time() + OFFLINE_GRACE_SECONDS
            self._active = True
            self._acquired = True
            self._fatal = None
        return None

    def _temporary_failure_status(self, label, retry_after):
        """Hide brief outages; expose a warning only after the offline grace expires."""
        now=time.time()
        with self._lock:
            remaining=max(0,int(min(self._lease_until,self._config_until)-now))
        if remaining>0:
            self.set_runtime_status("")
            return
        self.set_runtime_status(self._status_text(
            f"License/config service unavailable ({label}); trading paused; retrying in {retry_after}s",
            f"Сервис лицензии/настроек недоступен ({label}); торговля приостановлена; повтор через {retry_after} с"),
            seconds=30)

    def _license_network_status(self, retry_after):
        """Show a transient license-server connectivity notice until recovery."""
        from .i18n import localize
        message="NETWORK: "+localize("сервер лицензии временно недоступен")
        self.set_runtime_status(message,
            seconds=max(HEARTBEAT_SECONDS*2,int(retry_after)+5),
            source="license_network")

    def acquire(self):
        self._startup_status(f"Validating license for instance #{self.instance_no}...")
        while not self._stop.is_set():
            try:
                result = self._request("/v1/robot/validate")
                remote_config = (self._request_instance_config()
                                 if result.get("valid") is True else None)
                delay = self._accept(result, initial=True, remote_config=remote_config)
                if delay is None:
                    self._clear_startup_status()
                    return
                self._startup_status(f"Instance #{self.instance_no} is in use; retrying in {delay}s")
            except _TemporaryLicenseError as exc:
                delay = exc.retry_after
                if isinstance(exc,_TemporaryConfigError):
                    self._startup_status(f"Robot config temporarily unavailable ({exc.label}); "
                                         f"retrying in {delay}s; trading is paused")
                elif exc.label.startswith("HTTP 429"):
                    self.set_runtime_status("",source="license_network")
                    self._startup_status(f"License service is rate limited; retrying in {delay}s; trading is paused")
                else:
                    self._startup_status(f"NETWORK: License server is temporarily unavailable; retrying in {delay}s; trading is paused")
            if self._stop.wait(delay):
                break
        raise LicenseError("License validation was interrupted before a lease was acquired")

    def __enter__(self):
        self.acquire()
        self._old_sigterm = signal.getsignal(signal.SIGTERM)
        signal.signal(signal.SIGTERM, self._on_sigterm)
        self._heartbeat.start()
        return self

    def _on_sigterm(self, signum, frame):
        raise SystemExit(128 + signum)

    def _heartbeat_loop(self):
        delay = HEARTBEAT_SECONDS
        while not self._stop.wait(delay):
            delay = HEARTBEAT_SECONDS
            try:
                result = self._request("/v1/robot/validate")
                self.set_runtime_status("",source="license_network")
                try:
                    remote_config = (self._request_instance_config()
                                     if result.get("valid") is True else None)
                except _TemporaryConfigError as exc:
                    # Keep the last known-good instance policy during a brief
                    # config API restart, while still renewing the license lease.
                    cached_config=self.config
                    retry_delay=self._accept(result,remote_config=cached_config,
                                             config_refreshed=False)
                    if self._fatal:
                        self.set_runtime_status(self._status_text(
                            f"License validation failed; trading paused: {self._fatal}",
                            f"Проверка лицензии не пройдена; торговля приостановлена: {self._fatal}"),
                            seconds=30)
                        break
                    if retry_delay is not None:
                        delay=retry_delay
                        with self._lock:self._active=False
                        self.set_runtime_status(self._status_text(
                            f"License instance is active elsewhere; trading paused, retrying in {retry_delay}s",
                            f"Лицензионный инстанс занят; торговля приостановлена, повтор через {retry_delay} с"))
                    else:
                        self._temporary_failure_status(exc.label,exc.retry_after)
                        delay=min(HEARTBEAT_SECONDS,exc.retry_after)
                    continue
                retry_delay = self._accept(result, remote_config=remote_config)
                if self._fatal:
                    self.set_runtime_status(self._status_text(
                        f"License validation failed; trading paused: {self._fatal}",
                        f"Проверка лицензии не пройдена; торговля приостановлена: {self._fatal}"),
                        seconds=30)
                    break
                if retry_delay is not None:
                    delay = retry_delay
                    with self._lock:
                        self._active = False
                    self.set_runtime_status(self._status_text(
                        f"License instance is active elsewhere; trading paused, retrying in {retry_delay}s",
                        f"Лицензионный инстанс занят; торговля приостановлена, повтор через {retry_delay} с"))
                else:
                    self.set_runtime_status("")
                    # _accept() returns None after a successful renewal. Keep
                    # polling on the normal interval; Event.wait(None) would
                    # block forever and let the short-lived access token expire.
                    delay = HEARTBEAT_SECONDS
            except _TemporaryConfigError as exc:
                self._temporary_failure_status(exc.label,exc.retry_after)
                delay = min(HEARTBEAT_SECONDS,exc.retry_after)
            except _TemporaryLicenseError as exc:
                if exc.label.startswith("HTTP 429"):
                    self.set_runtime_status("",source="license_network")
                else:
                    self._license_network_status(exc.retry_after)
                self._temporary_failure_status(exc.label,exc.retry_after)
                delay = min(HEARTBEAT_SECONDS,exc.retry_after)
            except LicenseError as exc:
                # The server returned a non-transient response (for example
                # an API/config rejection), so this is no longer a network
                # outage even though the license itself may still be denied.
                self.set_runtime_status("",source="license_network")
                logging.getLogger("cartel.live").error(
                    "LICENSE heartbeat_rejected | stage=%s | httpStatus=%s | errorCode=%s | instanceNo=%s | historyGeneration=%s",
                    getattr(exc,"stage",None) or "validate",
                    getattr(exc,"http_status",None) or "unknown",
                    getattr(exc,"error_code",None) or type(exc).__name__,
                    self.instance_no,self.history_generation)
                with self._lock:
                    self._fatal = str(exc)
                    self._active = False
                self.set_runtime_status(self._status_text(
                    f"License validation failed; trading paused: {exc}",
                    f"Проверка лицензии не пройдена; торговля приостановлена: {exc}"), seconds=30)
                break

    def assert_trade_allowed(self):
        with self._lock:
            if self._fatal:
                raise LicenseError(self._fatal)
            now=time.time()
            if (not self._active or now >= self._lease_until or
                    now >= self._config_until):
                raise LicenseError(
                    f"No active license/config lease for instance #{self.instance_no}; trading paused"
                )

    def close(self):
        self._stop.set()
        if self._heartbeat.is_alive():
            self._heartbeat.join(timeout=2)
        if self._acquired:
            try:
                response = self._post(self.base_url + "/v1/robot/release",
                                      json={"key": self.key, "instanceId": self.instance_id,
                                            "instanceNo": self.instance_no},
                                      timeout=(5, 10), headers={"Accept": "application/json"})
                if response.status_code == 200:
                    print(f"LICENSE: released instance #{self.instance_no}", flush=True)
                else:
                    print(f"LICENSE: release request returned HTTP {response.status_code}; "
                          "lease will expire automatically", flush=True)
            except requests.RequestException as exc:
                print(f"LICENSE: release unavailable ({type(exc).__name__}); "
                      "lease will expire automatically", flush=True)
        self._active = False
        self._acquired = False
        if self._http_session is not None:
            self._http_session.close()
        if self._config_http_session is not None:
            self._config_http_session.close()
        if self._old_sigterm is not None:
            signal.signal(signal.SIGTERM, self._old_sigterm)

    def __exit__(self, exc_type, exc, traceback):
        self.close()
        return False


class _TemporaryLicenseError(Exception):
    def __init__(self, label, retry_after=HEARTBEAT_SECONDS, *, stage=None,
                 http_status=None, error_code=None):
        self.label = label
        self.retry_after = retry_after
        self.stage=stage
        self.http_status=http_status
        self.error_code=error_code
        super().__init__(label)


class _TemporaryConfigError(_TemporaryLicenseError):
    """Remote config is temporarily unavailable; use cached config during grace."""
