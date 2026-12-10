import unittest
import uuid
from unittest.mock import patch

from cartel.license import LicenseSession, apply_instance_config
from test_license_lease import valid_config


class Response:
    status_code = 200

    def json(self):
        return {"historyGeneration": 9}


class LicenseControlTests(unittest.TestCase):
    def test_instance_config_validates_and_exposes_generation_and_commands(self):
        command_id = str(uuid.uuid4())
        remote = valid_config()
        remote.update(historyGeneration=8, commands=[{
            "commandId": command_id, "instanceNo": 1,
            "command": "RESET", "targetGeneration": 9,
        }])
        result = apply_instance_config({}, remote)
        self.assertEqual(result["history_generation"], 8)
        self.assertEqual(result["commands"][0]["commandId"], command_id)

    def test_instance_config_accepts_database_generation_spelling(self):
        command_id = str(uuid.uuid4())
        remote = valid_config()
        remote.update(historyGeneration=1, commands=[{
            "commandId": command_id, "instanceNo": 1,
            "command": "STOP", "target_generation": 1,
        }])
        result = apply_instance_config({}, remote)
        self.assertEqual(result["commands"][0]["targetGeneration"], 1)

    def test_ack_uses_config_endpoint_and_bearer_license_key(self):
        calls = []

        def post(url, **kwargs):
            calls.append((url, kwargs))
            return Response()

        session = LicenseSession(
            1, key="a" * 64,
            config_url="https://cryptocartel.trade/api/robot/config",
            post=post, get=lambda *args, **kwargs: None,
        )
        try:
            command_id = str(uuid.uuid4())
            result = session.acknowledge_command(command_id, "applied")
            self.assertEqual(calls[0][0], "https://cryptocartel.trade/api/robot/control/ack")
            self.assertEqual(calls[0][1]["headers"]["Authorization"], "Bearer " + "a" * 64)
            self.assertEqual(calls[0][1]["json"], {
                "instanceNo": 1, "commandId": command_id, "status": "applied",
            })
            self.assertEqual(result["historyGeneration"], 9)
            # The caller decides whether the ACK is allowed to advance local
            # history. START must preserve it; RESET applies it explicitly.
            self.assertEqual(session.history_generation, 0)
        finally:
            session._stop.set()

    def test_config_refresh_can_compare_server_generation_without_advancing_local(self):
        session = LicenseSession(
            1, key="a" * 64,
            config_url="https://cryptocartel.trade/api/robot/config",
            post=lambda *args, **kwargs: None,
            get=lambda *args, **kwargs: None,
        )
        remote = valid_config()
        remote.update(historyGeneration=9, commands=[])
        session._server_config = dict(remote, historyGeneration=1)
        try:
            with patch.object(session, "_request_instance_config", return_value=remote):
                refreshed = session.refresh_instance_config(
                    preserve_history_generation=True)
            self.assertEqual(refreshed["serverHistoryGeneration"], 9)
            self.assertEqual(refreshed["historyGeneration"], 1)
            self.assertEqual(session.history_generation, 1)
        finally:
            session._stop.set()


if __name__ == "__main__":
    unittest.main()
