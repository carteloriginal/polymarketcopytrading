import threading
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
    def __init__(self):self.status=[];self.refreshes=0
    def refresh_access_token(self):
        self.refreshes+=1;self.access_token="fresh-token";return self.access_token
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


if __name__=="__main__":
    unittest.main()
