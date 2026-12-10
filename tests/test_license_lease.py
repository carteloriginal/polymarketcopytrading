import datetime
import sys
import types
import unittest
from unittest.mock import patch

try:
    import requests  # noqa: F401
except ModuleNotFoundError:
    class RequestException(Exception):
        pass

    requests_stub = types.ModuleType("requests")
    requests_stub.post = lambda *args, **kwargs: None
    requests_stub.get = lambda *args, **kwargs: None
    requests_stub.RequestException = RequestException
    requests_stub.exceptions = types.SimpleNamespace(
        RequestException=RequestException,
        JSONDecodeError=ValueError,
    )
    sys.modules["requests"] = requests_stub

import requests
from cartel.license import LicenseError, LicenseSession, _TemporaryConfigError


def valid_config():
    return {
        "trader": {"wallet": "0x" + "1" * 40, "name": "Trader"},
        "ratio": 1,
        "marketFilters": {"crypto_5m": True},
        "marketCategories": [{"code": "crypto_5m", "enabled": True}],
        "copyCombos": True,
    }


def iso_at(timestamp):
    return datetime.datetime.fromtimestamp(
        timestamp, datetime.timezone.utc
    ).isoformat()


class FakeResponse:
    def __init__(self, status_code, headers=None):
        self.status_code = status_code
        self.headers = headers or {}


class LicenseLeaseTests(unittest.TestCase):
    def setUp(self):
        self.session = LicenseSession(1, key="a" * 64)

    def tearDown(self):
        self.session._stop.set()

    def test_conflicting_instance_is_an_immediate_denial(self):
        with self.assertRaisesRegex(LicenseError, "already active in another process"):
            self.session._accept({"valid": False, "reason": "instance_in_use"})
        with self.assertRaisesRegex(LicenseError, "revoked"):
            self.session._accept({"valid": False, "reason": "revoked"})

    def test_config_429_and_5xx_are_temporary(self):
        for status in (429, 500, 503):
            self.session._get = lambda *args, _status=status, **kwargs: FakeResponse(_status)
            with self.subTest(status=status), self.assertRaises(_TemporaryConfigError):
                self.session._request_instance_config()
        self.session._get = lambda *args, **kwargs: (_ for _ in ()).throw(
            requests.exceptions.RequestException("network unavailable")
        )
        with self.assertRaises(_TemporaryConfigError):
            self.session._request_instance_config()
        self.session._get = lambda *args, **kwargs: FakeResponse(401)
        with self.assertRaisesRegex(LicenseError, "rejected"):
            self.session._request_instance_config()

    def test_cached_config_is_not_extended_by_a_failed_config_refresh(self):
        now = 1_800_000_000.0
        config = valid_config()
        self.session._server_config = dict(config)
        self.session._config_until = now + 600
        self.session._lease_until = now + 600
        result = {
            "valid": True,
            "instance": {"config": config},
            "leaseExpiresAt": iso_at(now + 630),
            "accessToken": "x" * 40,
        }

        with patch("cartel.license.time.time", return_value=now):
            self.session._accept(result, remote_config=config, config_refreshed=False)
        self.assertEqual(self.session._config_until, now + 600)
        self.assertTrue(self.session._active)

        with patch("cartel.license.time.time", return_value=now + 599):
            self.session.assert_trade_allowed()
        with patch("cartel.license.time.time", return_value=now + 600):
            with self.assertRaisesRegex(LicenseError, "trading paused"):
                self.session.assert_trade_allowed()

    def test_same_instance_can_accept_a_renewed_lease_after_service_restart(self):
        now = 1_800_000_000.0
        config = valid_config()
        result = {
            "valid": True,
            "instance": {"config": config},
            "leaseExpiresAt": iso_at(now + 630),
            "accessToken": "x" * 40,
        }
        instance_id = self.session.instance_id
        with patch("cartel.license.time.time", return_value=now):
            self.session._accept(result, initial=True)
        renewed_result = dict(result, leaseExpiresAt=iso_at(now + 660))
        with patch("cartel.license.time.time", return_value=now + 30):
            self.session._accept(renewed_result)
        self.assertEqual(self.session.instance_id, instance_id)
        self.assertEqual(self.session._lease_until, now + 660)
        self.assertTrue(self.session._active)

    def test_server_ratio_change_does_not_revoke_valid_lease(self):
        now = 1_800_000_000.0
        original = valid_config()
        result = {
            "valid": True,
            "instance": {"config": original},
            "leaseExpiresAt": iso_at(now + 630),
            "accessToken": "x" * 40,
        }
        with patch("cartel.license.time.time", return_value=now):
            self.session._accept(result, initial=True)
        changed = dict(original, ratio=0.5)
        renewed = dict(result, leaseExpiresAt=iso_at(now + 660))
        with patch("cartel.license.time.time", return_value=now + 30):
            self.session._accept(renewed, remote_config=changed)
        self.assertTrue(self.session._active)
        self.assertIsNone(self.session._fatal)
        self.assertEqual(self.session.config["ratio"], 0.5)

    def test_telemetry_token_refresh_denial_fails_closed(self):
        self.session._active=True
        self.session._access_token="old-token-which-must-not-be-reused"
        self.session._request=lambda _endpoint: {"valid":False,"reason":"revoked"}
        with self.assertRaisesRegex(LicenseError,"revoked"):
            self.session.refresh_access_token()
        self.assertFalse(self.session._active)
        self.assertIn("revoked",self.session._fatal)


if __name__ == "__main__":
    unittest.main()
