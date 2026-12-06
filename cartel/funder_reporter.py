"""Register the configured Polymarket funder once when a licensed bot starts."""
from __future__ import annotations

import os
import re
import threading
import time

import requests
from .http import http_session


REPORT_URL=os.environ.get(
    "CRYPTOCARTEL_FUNDER_ADDRESS_URL",
    "https://cryptocartel.trade/api/robot/funder-address",
)
_FUNDER=re.compile(r"^0x[0-9a-f]{40}$")


class FunderAddressReporter:
    """Best-effort, one-time address registration; never sends signing settings."""

    def __init__(self,license_guard):
        self.funder=str(os.environ.get("POLYMARKET_FUNDER","")).strip().lower()
        self.license_guard=license_guard
        self.session=http_session()
        self.stop_event=threading.Event()
        self.thread=threading.Thread(target=self._report,name="funder-address-register",daemon=True)

    def start(self):
        if _FUNDER.fullmatch(self.funder) and self.license_guard:
            self.thread.start()
        else:
            self.session.close()

    def stop(self):
        self.stop_event.set()
        if self.thread.is_alive():
            self.thread.join(timeout=2)
        self.session.close()

    def _report(self):
        for delay in (0,3,10):
            if delay and self.stop_event.wait(delay):return
            token=getattr(self.license_guard,"access_token",None)
            if not token:continue
            try:
                response=self.session.post(REPORT_URL,json={"funder":self.funder},
                    headers={"Authorization":"Bearer "+token,"Accept":"application/json",
                             "Origin":"https://cryptocartel.trade"},timeout=(3,6))
                if response.status_code==200:return
                if response.status_code<500 and response.status_code!=429:return
            except requests.exceptions.RequestException:
                continue
        # Address collection must never interrupt trading if the service is unavailable.
