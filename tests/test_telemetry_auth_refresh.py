import threading
import time
import unittest
from unittest.mock import patch

from cartel.telemetry import TelemetryPublisher


class Response:
    def __init__(self,status):self.status_code=status
    def json(self):return {"acceptedEventIds":[]}


class Guard:
    instance_no=10
    config={"interfaceLanguage":"en"}
    access_token="expired-token"
    def __init__(self):self.status=[];self.refreshes=0;self.access_token_expires_at=None
    def refresh_access_token(self):
        self.refreshes+=1;self.access_token="fresh-token";self.access_token_expires_at=time.time()+90;return self.access_token
    def set_runtime_status(self,message):self.status.append(message)


class TelemetryAuthRefreshTests(unittest.TestCase):
    def test_401_refreshes_token_and_retries_snapshot_once(self):
        publisher=TelemetryPublisher.__new__(TelemetryPublisher)
        publisher.guard=Guard();publisher.lock=threading.Lock();publisher.ack_pending=[]
        publisher.store=type("Store",(),{})()
        publisher.snapshot=lambda _state: {}
        body={"instanceNo":10,"events":[]}
        responses=[Response(401),Response(200)]
        headers=[]
        def post(*args,**kwargs):
            headers.append(kwargs["headers"]["Authorization"])
            return responses.pop(0)
        with patch("cartel.telemetry.requests.post",side_effect=post):
            publisher._send(body,"expired-token",{},None)
        self.assertEqual(headers,["Bearer expired-token","Bearer fresh-token"])
        self.assertEqual(publisher.guard.refreshes,1)
        self.assertEqual(publisher.guard.status,[""])
        self.assertEqual(publisher.ack_pending,[])

    def test_near_expiry_token_is_refreshed_before_metrics_request(self):
        publisher=TelemetryPublisher.__new__(TelemetryPublisher)
        publisher.guard=Guard();publisher.guard.access_token_expires_at=time.time()+1
        publisher.lock=threading.Lock();publisher.ack_pending=[]
        publisher.store=type("Store",(),{})()
        publisher.snapshot=lambda _state: {}
        body={"instanceNo":10,"events":[]}
        sent=[]
        def post(*_args,**kwargs):
            sent.append(kwargs["headers"]["Authorization"])
            return Response(200)
        with patch("cartel.telemetry.requests.post",side_effect=post):
            publisher._send(body,"old-token",{},None)
        self.assertEqual(sent,["Bearer fresh-token"])
        self.assertEqual(publisher.guard.refreshes,1)


if __name__=="__main__":
    unittest.main()
