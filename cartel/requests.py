"""In-process public request budget, metadata cache and aggregate counters."""
from collections import deque
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
import hashlib
import json
import os
import threading
import time
import uuid
from urllib.parse import urlsplit

import requests


PUBLIC_RATES = {'gamma-api.polymarket.com': 10, 'data-api.polymarket.com': 10,
                # CLOB and RPC traffic share upstream limits across all bot
                # workers. Conservative local pacing avoids bursts that the
                # SDK itself does not coordinate.
                'clob.polymarket.com': 5, 'polygon.drpc.org': 4}

_STATES = {}
_STATES_LOCK = threading.Lock()


def _process_state():
    """Share request scheduling and metadata cache across this process' threads."""
    pid=os.getpid()
    with _STATES_LOCK:
        state=_STATES.get(pid)
        if state is None:
            lock=threading.RLock()
            state={
                'condition':threading.Condition(lock),
                'next_at':{},
                'background_next_at':{},
                'waiters':{},
                'metadata':{},
                'metadata_fetching':set(),
                'metrics':{},
                'cleanup_at':0.,
            }
            _STATES[pid]=state
        return state


class LocalBudgetBusy(requests.Timeout):
    """Local backpressure: no HTTP request was sent. Safe to defer reads."""


class RequestControl:
    def __init__(self):
        self._state=_process_state()
        self.background=False

    def record(self, url, kind, seconds=0):
        """Keep small, private counters in memory; telemetry never gates trading."""
        parts=urlsplit(url)
        if parts.hostname not in PUBLIC_RATES:return
        literals={'v1','v2','markets','events','slug','tags','positions','closed-positions',
                  'activity','trades','book','books','prices','price','midpoint','spread',
                  'public-search','data','orders','order','balance-allowance','time',
                  'auth','api-key','derive-api-key','fee-rate','tick-size','neg-risk','value'}
        endpoint='/'+ '/'.join(s if s in literals else ':id' for s in parts.path.strip('/').split('/'))
        now=time.time();minute=int(now//60)
        state=self._state
        with state['condition']:
            if now>=state['cleanup_at']:
                state['metrics']={k:v for k,v in state['metrics'].items() if k[0]>=minute-1440}
                state['cleanup_at']=now+3600
            key=(minute,parts.hostname,endpoint,kind)
            count,total=state['metrics'].get(key,(0,0.))
            state['metrics'][key]=(count+1,total+max(0.,float(seconds or 0)))

    def defer_host(self,url,seconds):
        """Back off later requests to a host after an upstream rate limit."""
        host=urlsplit(url).hostname
        if host not in PUBLIC_RATES:return
        until=time.time()+max(0.,float(seconds))
        state=self._state
        with state['condition']:
            state['next_at'][host]=max(until,state['next_at'].get(host,0.))
            state['condition'].notify_all()

    @staticmethod
    def retry_after_seconds(response,default=10.,maximum=60.):
        value=response.headers.get('Retry-After')
        if value:
            try:delay=float(value)
            except (TypeError,ValueError):
                try:
                    stamp=parsedate_to_datetime(value)
                    if stamp.tzinfo is None:stamp=stamp.replace(tzinfo=timezone.utc)
                    delay=(stamp-datetime.now(timezone.utc)).total_seconds()
                except (TypeError,ValueError,OverflowError):delay=default
        else:delay=default
        return min(maximum,max(1.,delay))

    def acquire(self,url):
        host=urlsplit(url).hostname
        if host not in PUBLIC_RATES:return
        background=bool(self.background)
        ticket=uuid.uuid4().hex
        queue_key=host if background else host+':live'
        state=self._state;condition=state['condition']
        deadline=time.monotonic()+getattr(self,'budget_wait_seconds',30 if background else 5)
        admitted=False;start=0.
        with condition:
            queue=state['waiters'].setdefault(queue_key,deque())
            queue.append(ticket)
            try:
                while True:
                    now=time.time()
                    start=max(now,state['next_at'].get(host,now))
                    lane_ready=state['background_next_at'].get(host,0.)<=start
                    live_head=state['waiters'].get(host+':live')
                    background_head=state['waiters'].get(host)
                    turn=bool(background_head if background else live_head)
                    if turn:
                        turn=(background_head if background else live_head)[0]==ticket
                    background_due=bool(background_head) and lane_ready
                    admitted=turn and start-now<=2 and (
                        lane_ready if background else not background_due)
                    if admitted:
                        queue.popleft()
                        if not queue:state['waiters'].pop(queue_key,None)
                        state['next_at'][host]=start+1/PUBLIC_RATES[host]
                        if background:
                            state['background_next_at'][host]=start+1/(PUBLIC_RATES[host]*.3)
                        condition.notify_all()
                        break
                    remaining=deadline-time.monotonic()
                    if remaining<=0:
                        queue.remove(ticket)
                        if not queue:state['waiters'].pop(queue_key,None)
                        condition.notify_all()
                        break
                    condition.wait(min(.05,remaining))
            except BaseException:
                if ticket in queue:
                    queue.remove(ticket)
                    if not queue:state['waiters'].pop(queue_key,None)
                    condition.notify_all()
                raise
        if not admitted:
            self.record(url,'budget_deferred')
            raise LocalBudgetBusy('Local public API request budget busy')
        delay=max(0.,start-time.time())
        if delay:
            self.record(url,'wait',delay)
            time.sleep(delay)

    def cached(self,key,ttl,fetch):
        cache_url='https://gamma-api.polymarket.com/'+('events' if key[0]=='event' else 'markets')
        cache_key=hashlib.sha256(json.dumps(['metadata-v1',key],sort_keys=True).encode()).hexdigest()
        state=self._state;condition=state['condition'];deadline=time.monotonic()+2
        while True:
            with condition:
                row=state['metadata'].get(cache_key)
                if row and row[1]>time.time():
                    value=json.loads(row[0])
                    claimed=False
                elif cache_key not in state['metadata_fetching']:
                    state['metadata_fetching'].add(cache_key)
                    claimed=True;value=None
                else:
                    remaining=deadline-time.monotonic()
                    if remaining<=0:raise requests.Timeout('Metadata fetch is already running')
                    condition.wait(min(.05,remaining))
                    continue
            if not claimed:
                self.record(cache_url,'cache_hit')
                return value
            break
        try:
            value=fetch()
            payload=json.dumps(value)
            with condition:
                state['metadata'][cache_key]=(payload,time.time()+ttl)
                state['metadata_fetching'].discard(cache_key)
                condition.notify_all()
            return value
        except BaseException:
            with condition:
                state['metadata_fetching'].discard(cache_key)
                condition.notify_all()
            raise
