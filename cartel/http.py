"""Shared HTTP proxy configuration with a reserve-proxy failover."""
from __future__ import annotations

import logging
import os
import threading
import time

import requests


_SAFE_RETRY_METHODS = {"GET", "HEAD", "OPTIONS"}
_FAILOVER_STATUSES_SAFE = {502, 503, 504}
_PROXY_REJECT_STATUSES = {407}
_BACKUP_STICKY_SECONDS = 60.0


def _normalize_proxy_url(value: str) -> str:
    value = str(value or "").strip()
    if not value:
        return ""
    return value if "://" in value else "http://" + value


def configured_proxy_urls() -> list[str]:
    """Return primary and optional reserve HTTP proxies, without duplicates."""
    primary = _normalize_proxy_url(os.environ.get("PROXY_URL_HTTP", ""))
    reserve = _normalize_proxy_url(os.environ.get("PROXY_URL_HTTP_RESERVE", ""))
    return list(dict.fromkeys(proxy for proxy in (primary, reserve) if proxy))


def configured_proxies() -> dict[str, str]:
    """Compatibility mapping for providers that accept requests-style proxies."""
    urls = configured_proxy_urls()
    return {"http": urls[0], "https": urls[0]} if urls else {}


class FailoverSession(requests.Session):
    """Try the optional reserve proxy after a primary proxy transport failure.

    Non-idempotent requests are only replayed when the proxy explicitly rejects
    authentication or the connection failed before it could be established.
    This avoids replaying an order or other POST whose response was lost after
    the server may already have accepted it.
    """

    def __init__(self, request_control=None):
        super().__init__()
        self._proxy_urls = configured_proxy_urls()
        self._request_control = request_control
        self._preferred_index = 0
        self._prefer_reserve_until = 0.0
        self._proxy_state_lock = threading.Lock()
        self._last_failover_log = 0.0
        if self._proxy_urls:
            # Use only the explicitly configured primary/reserve endpoints.
            self.trust_env = False

    def _route_order(self):
        if len(self._proxy_urls) < 2:
            return list(range(len(self._proxy_urls)))
        with self._proxy_state_lock:
            if self._preferred_index == 1 and time.monotonic() < self._prefer_reserve_until:
                return [1, 0]
            self._preferred_index = 0
            return [0, 1]

    @staticmethod
    def _may_retry(method, error=None, status=None):
        if status in _PROXY_REJECT_STATUSES:
            return True
        if str(method).upper() in _SAFE_RETRY_METHODS:
            return error is not None or status in _FAILOVER_STATUSES_SAFE
        return isinstance(error, (requests.exceptions.ProxyError,
                                  requests.exceptions.ConnectTimeout))

    def _note_route(self, index):
        if len(self._proxy_urls) < 2:
            return
        with self._proxy_state_lock:
            if index == 1:
                self._preferred_index = 1
                self._prefer_reserve_until = time.monotonic() + _BACKUP_STICKY_SECONDS
                now = time.monotonic()
                if now - self._last_failover_log >= 60:
                    logging.getLogger("cartel.network").warning(
                        "PROXY: reserve HTTP proxy is in use after primary connection failure"
                    )
                    self._last_failover_log = now
            else:
                self._preferred_index = 0
                self._prefer_reserve_until = 0.0

    def request(self, method, url, **kwargs):
        routes = self._route_order()
        if len(routes) < 2:
            return self._request_once(method, url, routes[0] if routes else None, **kwargs)

        last_error = None
        last_response = None
        for attempt, index in enumerate(routes):
            try:
                response = self._request_once(method, url, index, **kwargs)
            except requests.exceptions.RequestException as exc:
                last_error = exc
                if attempt + 1 >= len(routes) or not self._may_retry(method, error=exc):
                    raise
                continue
            if (attempt + 1 < len(routes) and
                    self._may_retry(method, status=response.status_code)):
                last_response = response
                response.close()
                continue
            self._note_route(index)
            return response

        if last_response is not None:
            return last_response
        if last_error is not None:
            raise last_error
        raise requests.exceptions.RequestException("No configured proxy route succeeded")

    def _request_once(self, method, url, index, **kwargs):
        kwargs = dict(kwargs)
        if self._proxy_urls:
            proxy = self._proxy_urls[index or 0]
            kwargs["proxies"] = {"http": proxy, "https": proxy}
        control = self._request_control
        started = time.monotonic()
        if control:
            control.acquire(url)
        try:
            response = super().request(method, url, **kwargs)
        except requests.exceptions.RequestException:
            if control:
                control.record(url, "network_error", time.monotonic() - started)
            raise
        if control:
            control.record(url, "rpc_" + str(response.status_code), time.monotonic() - started)
            if response.status_code == 429:
                control.defer_host(url, control.retry_after_seconds(response))
        return response


def http_session(request_control=None):
    return FailoverSession(request_control=request_control)
