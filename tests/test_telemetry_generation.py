import threading
import unittest
from unittest.mock import patch

from cartel.telemetry import TelemetryPublisher


class Response:
    def __init__(self, status, payload):
        self.status_code = status
        self.payload = payload

    def json(self):
        return self.payload


class Store:
    def __init__(self):
        self.state = {"telemetry_events": [{"eventId": "old-event", "type": "BUY"}]}
        self.telemetry_due = True
        self.commits = []

    def commit(self, kind, data):
        self.commits.append((kind, data))
        if kind == "TELEMETRY_ACK":
            ids = set(data.get("eventIds", []))
            self.state["telemetry_events"] = [
                event for event in self.state["telemetry_events"]
                if event.get("eventId") not in ids
            ]


class Guard:
    instance_no = 4
    access_token = "x" * 40
    history_generation = 7

    def __init__(self):
        self.refreshes = 0

    def update_history_generation(self, generation):
        self.history_generation = generation

    def refresh_instance_config(self):
        self.refreshes += 1
        self.history_generation = 8
        return {"historyGeneration": 8}

    def set_runtime_status(self, *args, **kwargs):
        pass


class Session:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    def post(self, *args, **kwargs):
        self.calls.append((args, kwargs))
        return self.responses.pop(0)


class TelemetryGenerationTests(unittest.TestCase):
    def test_metrics_body_always_carries_current_generation(self):
        publisher = TelemetryPublisher.__new__(TelemetryPublisher)
        publisher.store = Store()
        publisher.guard = Guard()
        publisher.lock = threading.Lock()
        publisher.ack_pending = []
        publisher.in_flight = False
        publisher.last_sent = 0
        publisher.interval = 20
        publisher.session = Session([])
        captured = []
        with patch("cartel.telemetry.threading.Thread") as thread:
            thread.return_value.start.side_effect = lambda: captured.append(thread.call_args.kwargs)
            publisher.publish(force=True, snapshot_error="skip snapshot")
        body = captured[0]["args"][0]
        self.assertEqual(body["historyGeneration"], 7)

    def test_generation_mismatch_refreshes_config_and_discards_old_events_once(self):
        publisher = TelemetryPublisher.__new__(TelemetryPublisher)
        publisher.store = Store()
        publisher.guard = Guard()
        publisher.lock = threading.Lock()
        publisher._idle = threading.Condition(publisher.lock)
        publisher.ack_pending = []
        publisher.in_flight = True
        publisher.session = Session([Response(409, {"error": "HISTORY_GENERATION_MISMATCH"})])
        publisher.info_logger = lambda *args: None
        publisher.error_logger = lambda *args: None
        publisher._last_failure_signature = None
        publisher._last_failure_at = 0
        publisher._inventory_cache = {}
        publisher._send(
            {"instanceNo": 4, "historyGeneration": 7,
             "events": [{"eventId": "old-event", "type": "BUY"}]},
            "x" * 40, {}, "snapshot deliberately omitted",
        )
        self.assertEqual(len(publisher.session.calls), 1)
        self.assertEqual(publisher.guard.refreshes, 1)
        self.assertEqual(publisher.guard.history_generation, 8)
        self.assertEqual(publisher.store.state["telemetry_events"], [])
        self.assertEqual(publisher.ack_pending, [])


if __name__ == "__main__":
    unittest.main()
