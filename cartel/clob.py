"""CLOB V2 authentication and proxy transport for the copy executor.

No legacy crypto strategy, sizing, trading loop or UI is imported here.
"""
from __future__ import annotations
import os
import logging
import threading
import time
from typing import Any
import httpx
from py_clob_client_v2.client import ClobClient
import py_clob_client_v2.http_helpers.helpers as clob_http_helpers
from .http import configured_proxy_urls

CLOB_API = "https://clob.polymarket.com"
POLYGON_CHAIN_ID = 137
CLOB_SDK_VERSION = 2


class ClobConnectionError(RuntimeError):
    """A safe, actionable CLOB transport preflight failure."""


def _env(key: str, default: str = "") -> str:
    return os.environ.get(key, default).strip()


def _build_httpx_client(proxy: str | None = None) -> httpx.Client:
    from .requests import RequestControl
    proxy_urls = configured_proxy_urls()
    # Preserve the private helper's old single-proxy argument for integrations.
    if proxy and not proxy_urls:
        proxy_urls = [proxy if "://" in proxy else "http://" + proxy]
    control = RequestControl()

    class MeasuredClient(httpx.Client):
        def __init__(self, proxy_url):
            kwargs: dict[str, Any] = {"timeout": 20.0, "trust_env": not bool(proxy_urls)}
            if proxy_url:
                kwargs["proxy"] = proxy_url
            super().__init__(**kwargs)

        def send(self, request, *args, **options):
            started = time.monotonic()
            url=str(request.url)
            control.acquire(url)
            try:
                response = super().send(request, *args, **options)
            except httpx.RequestError:
                control.record(url, 'signed_network_error', time.monotonic()-started)
                raise
            control.record(url, 'sdk_' + str(response.status_code), time.monotonic()-started)
            if response.status_code == 429:
                # The V2 SDK logs 429s, but its retries do not share a process
                # wide cooldown. Defer all subsequent CLOB calls according to
                # Retry-After so workers do not keep hitting the same limit.
                control.defer_host(url, control.retry_after_seconds(response))
            return response

    class FailoverClient(httpx.Client):
        def __init__(self):
            super().__init__(timeout=20.0, trust_env=not bool(proxy_urls))
            self._routes = [MeasuredClient(url) for url in proxy_urls]
            if not self._routes:
                self._routes = [MeasuredClient("")]
            self._preferred_index = 0
            self._prefer_reserve_until = 0.0
            self._route_lock = threading.Lock()
            self._last_failover_log = 0.0

        def _route_order(self):
            if len(self._routes) < 2:
                return list(range(len(self._routes)))
            with self._route_lock:
                if self._preferred_index == 1 and time.monotonic() < self._prefer_reserve_until:
                    return [1, 0]
                self._preferred_index = 0
                return [0, 1]

        @staticmethod
        def _may_retry(method, error=None, status=None):
            if status == 407:
                return True
            if str(method).upper() in {"GET", "HEAD", "OPTIONS"}:
                return error is not None or status in {502, 503, 504}
            return isinstance(error, (httpx.ProxyError, httpx.ConnectTimeout))

        def _note_route(self, index):
            if len(self._routes) < 2:
                return
            with self._route_lock:
                if index == 1:
                    self._preferred_index = 1
                    self._prefer_reserve_until = time.monotonic() + 60.0
                    now = time.monotonic()
                    if now - self._last_failover_log >= 60:
                        logging.getLogger("cartel.network").warning(
                            "PROXY: reserve HTTP proxy is in use after primary connection failure"
                        )
                        self._last_failover_log = now
                else:
                    self._preferred_index = 0
                    self._prefer_reserve_until = 0.0

        def send(self, request, *args, **options):
            if not proxy_urls:
                return super().send(request, *args, **options)
            routes = self._route_order()
            body = request.read()
            last_response = None
            for attempt, index in enumerate(routes):
                retry_request = httpx.Request(
                    request.method, request.url, headers=request.headers,
                    content=body, extensions=request.extensions,
                )
                try:
                    response = self._routes[index].send(retry_request, *args, **options)
                except httpx.RequestError as exc:
                    if attempt + 1 >= len(routes) or not self._may_retry(request.method, error=exc):
                        raise
                    continue
                if attempt + 1 < len(routes) and self._may_retry(
                        request.method, status=response.status_code):
                    last_response = response
                    response.close()
                    continue
                self._note_route(index)
                return response
            if last_response is not None:
                return last_response
            raise httpx.RequestError("No configured proxy route succeeded", request=request)

        def close(self):
            for route in getattr(self, "_routes", []):
                route.close()
            super().close()

    return FailoverClient()


class ClobGateway:
    def __init__(self) -> None:
        clob_http_helpers._http_client = _build_httpx_client()
        self._client: ClobClient | None = None

    @staticmethod
    def _check_transport() -> None:
        """Check the exact configured HTTP transport before signing/auth setup."""
        try:
            response = clob_http_helpers._http_client.get(CLOB_API + "/time")
        except httpx.ProxyError as exc:
            detail=str(exc)
            if "407" in detail:
                raise ClobConnectionError(
                    "CLOB proxy rejected authentication (HTTP 407); check PROXY_URL_HTTP and PROXY_URL_HTTP_RESERVE in .env"
                ) from None
            raise ClobConnectionError(
                "CLOB proxy connection failed; check PROXY_URL_HTTP and PROXY_URL_HTTP_RESERVE availability"
            ) from None
        except httpx.RequestError as exc:
            raise ClobConnectionError(
                f"CLOB time endpoint is unreachable ({type(exc).__name__}); check network/proxy availability"
            ) from None
        if response.status_code == 407:
            raise ClobConnectionError(
                "CLOB proxy rejected authentication (HTTP 407); check PROXY_URL_HTTP and PROXY_URL_HTTP_RESERVE in .env"
            )
        if response.status_code != 200:
            raise ClobConnectionError(
                f"CLOB time endpoint returned HTTP {response.status_code}; retry after service recovery"
            )

    def cancel_order(self, order_id: str) -> dict:
        client = self._build_client()
        if hasattr(client, "cancel_orders"):
            payload = client.cancel_orders([order_id])
        elif hasattr(client, "cancel_order"):
            payload = client.cancel_order(order_id)
        else:
            raise AttributeError("CLOB client has no cancel order method")
        return dict(payload or {}) if isinstance(payload, dict) else {}

    def _build_client(self) -> ClobClient:
        if self._client is not None:
            return self._client
        self._check_transport()
        private_key = _env("POLYMARKET_PRIVATE_KEY")
        if not private_key:
            raise ValueError("POLYMARKET_PRIVATE_KEY is required")
        client_kwargs: dict[str, Any] = {
            "chain_id": POLYGON_CHAIN_ID,
            "key": private_key,
            "signature_type": int(_env("POLYMARKET_SIGNATURE_TYPE", "0") or "0"),
            "funder": _env("POLYMARKET_FUNDER"),
        }
        if CLOB_SDK_VERSION >= 2:
            client_kwargs["use_server_time"] = True
            client_kwargs["retry_on_error"] = True
        client = ClobClient(CLOB_API, **client_kwargs)
        try:
            signer_address=str(client.signer.address())
        except Exception:
            signer_address='unavailable'
        logging.getLogger("cartel.clob").info(
            "CLOB signing identity | signature_type=%s signer=%s funder=%s",
            client_kwargs["signature_type"],signer_address,
            client_kwargs.get("funder") or "same as signer")
        if hasattr(client, "derive_api_key"):
            creds = client.derive_api_key()
        elif hasattr(client, "create_or_derive_api_key"):
            creds = client.create_or_derive_api_key()
        else:
            creds = client.create_or_derive_api_creds()
        client.set_api_creds(creds)
        self._client = client
        return client
