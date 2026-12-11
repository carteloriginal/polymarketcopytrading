import threading
import time
import unittest

from cartel.telemetry import TelemetryPublisher


class _Response:
    status_code = 200

    def __init__(self, accepted):
        self.accepted = accepted

    def json(self):
        return {"snapshotAccepted": True, "acceptedEventIds": self.accepted}


class _Guard:
    instance_no = 3
    history_generation = 1
    access_token = "test-access-token"
    access_token_expires_at = None

    def __init__(self):
        self.status = []

    def set_runtime_status(self, message, source=None):
        self.status.append(message)


class _Store:
    def __init__(self, state):
        self.state = state
        self.telemetry_position_snapshot = None


class TelemetryInstancePositionTests(unittest.TestCase):
    def test_snapshot_uses_only_open_positions_from_this_instances_state(self):
        state = {"positions": {
            "tracked": {
                "status": "open", "token": "instance-token", "condition": "market-zuffa",
                "quantity": 12.0, "avg_price": 0.4, "bid": 0.55,
                "title": "Zuffa Boxing", "outcome": "No",
                "market_url": "https://polymarket.com/event/zuffa",
            },
            "closed": {
                "status": "closed", "token": "closed-token", "condition": "old-market",
                "quantity": 4.0, "avg_price": 0.3, "bid": 0.5,
            },
        }}
        publisher = TelemetryPublisher.__new__(TelemetryPublisher)
        publisher.store = _Store(state)
        # The wallet object is needed for account identity, but there is no
        # public positions API on it and the publisher has no API client.
        publisher.gateway = type("Gateway", (), {"wallet": "account"})()
        now = time.time()

        snapshot = publisher.snapshot({
            "cash": 20.0, "cashAt": now, "portfolio": 25.0, "portfolioAt": now,
        })

        self.assertEqual(len(snapshot["positions"]), 1)
        self.assertEqual(snapshot["positions"][0]["market"], "Zuffa Boxing")
        self.assertEqual(snapshot["positions"][0]["marketId"], "market-zuffa")
        self.assertEqual(snapshot["positions"][0]["tokens"], 12.0)
        self.assertTrue(snapshot["positions"][0]["instanceManaged"])
        self.assertFalse(hasattr(publisher, "api"))

    def test_confirmed_buy_is_sent_and_only_server_accepted_id_is_acked(self):
        event = {
            "eventId": "a" * 64,
            "eventAt": int(time.time()),
            "type": "BUY",
            "executionStatus": "filled",
            "marketId": "market-zuffa",
            "tokenId": "private-token-id",
            "market": "Zuffa Boxing",
            "outcome": "No",
            "tokens": 12.0,
            "price": 0.4,
            "amount": 4.8,
            "fee": 0.01,
        }
        publisher = TelemetryPublisher.__new__(TelemetryPublisher)
        publisher.guard = _Guard()
        publisher.lock = threading.Lock()
        publisher.ack_pending = []
        publisher.store = _Store({"telemetry_events": [event]})
        messages = []
        publisher.info_logger = lambda message, *args: messages.append(message % args)
        publisher.error_logger = lambda *_args: None
        publisher.snapshot = lambda _state: {
            "snapshotAt": int(time.time()),
            "account": {"portfolioValue": 25.0, "cash": 20.0, "currency": "USDC"},
            "positions": [],
        }
        captured = {}

        class _Transport:
            def post(self, _url, *, json, **_kwargs):
                captured.update(json)
                return _Response([event["eventId"], "b" * 64])

        publisher.session = _Transport()
        publisher._send({"instanceNo": 3, "events": [event]}, "test-access-token", {}, None)

        self.assertEqual(captured["events"], [event])
        self.assertEqual(publisher.ack_pending, [event["eventId"]])
        log_output = "\n".join(messages)
        self.assertIn("'sentEventTypes': 'BUY:1'", log_output)
        self.assertIn("'acceptedEventTypes': 'BUY:1'", log_output)
        self.assertNotIn(event["eventId"], log_output)
        self.assertNotIn(event["tokenId"], log_output)


if __name__ == "__main__":
    unittest.main()
