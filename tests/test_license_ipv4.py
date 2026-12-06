import socket
import unittest
from unittest.mock import Mock, patch

from cartel.license import (
    LicenseSession,
    _IPv4HTTPSConnection,
)


class LicenseIPv4Tests(unittest.TestCase):
    def test_license_dns_resolution_requests_only_ipv4(self):
        answer = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("104.21.76.46", 443))]
        with patch("cartel.license.socket.getaddrinfo", return_value=answer) as resolve:
            connection = _IPv4HTTPSConnection("keys.cryptocartel.cc", 443)
            self.assertEqual(connection._dns_host, "104.21.76.46")
            self.assertEqual(connection.host, "keys.cryptocartel.cc")
        resolve.assert_called_once_with(
            "keys.cryptocartel.cc", 443, socket.AF_INET, socket.SOCK_STREAM
        )

    def test_connection_rejects_a_non_ipv4_peer(self):
        with patch("cartel.license.HTTPSConnection.connect") as connect:
            connection = _IPv4HTTPSConnection("keys.cryptocartel.cc", 443)
            connection.sock = Mock()
            connection.sock.getpeername.return_value = ("2a01:4f9:c015:ba6::1", 443)
            with self.assertRaisesRegex(OSError, "did not use IPv4"):
                connection.connect()
        connect.assert_called_once_with()

    def test_license_request_does_not_retry_over_ipv6(self):
        calls = []

        def fail(*args, **kwargs):
            calls.append((args, kwargs))
            raise __import__("requests").ConnectionError("unavailable")

        session = LicenseSession(1, key="a" * 64, post=fail, get=lambda *a, **k: None)
        try:
            with self.assertRaisesRegex(Exception, "ConnectionError"):
                session._request("/v1/robot/validate")
            self.assertEqual(len(calls), 1)
        finally:
            session.close()


if __name__ == "__main__":
    unittest.main()
