"""TTL cache for slow-changing CLOB metadata (market info, settlement status).

Order books are never cached here: prices stay as fresh as before. Only explicit display reads may fall back to stale metadata. Trading refreshes
and settlement checks propagate failures instead of returning old values. A TTL <= 0 disables a cache.
"""
import copy
import threading
import time

import requests


class CachedAPI:
    def __init__(self, api, market_ttl=90., settlement_ttl=45., stale_ttl=60.):
        self._api = api
        self._lock = threading.Lock()
        self._cache = {}
        self.market_ttl = market_ttl
        self.settlement_ttl = settlement_ttl
        self.stale_ttl = stale_ttl
        self.stats = dict(hit=0, miss=0, stale=0)

    def __getattr__(self, name):
        # Only reached for names not defined on the wrapper (book, positions, get, ...).
        return getattr(self._api, name)

    def _cached(self, key, ttl, load, allow_stale=False):
        if ttl <= 0:
            return load()
        now = time.monotonic()
        with self._lock:
            hit = self._cache.get(key)
        if hit and now - hit[0] < ttl:
            self.stats['hit'] += 1
            return copy.deepcopy(hit[1])
        try:
            value = load()
        except requests.RequestException:
            # Includes 429 "too many error responses": fall back to the last known value.
            if allow_stale and hit and now - hit[0] < self.stale_ttl:
                self.stats['stale'] += 1
                return copy.deepcopy(hit[1])
            raise
        self.stats['miss'] += 1
        with self._lock:
            if len(self._cache) > 5000:
                cutoff = now - self.stale_ttl
                self._cache = {k: v for k, v in self._cache.items() if v[0] >= cutoff}
            self._cache[key] = (now, copy.deepcopy(value))
        return value

    @staticmethod
    def _key(kind, args, kwargs):
        return (kind, args, tuple(sorted(kwargs.items())))

    def market(self, *args, **kwargs):
        return self._cached(self._key('market', args, kwargs), self.market_ttl,
                            lambda: self._api.market(*args, **kwargs))

    def market_fresh(self, condition):
        load=getattr(self._api,'market_fresh',self._api.market)
        return load(condition)

    def market_display(self, *args, **kwargs):
        return self._cached(self._key('market', args, kwargs), min(self.market_ttl,self.stale_ttl),
                            lambda: self._api.market(*args, **kwargs), allow_stale=True)

    def settlement(self, *args, **kwargs):
        # None is not final: never extend an old unresolved result during an outage.
        return self._api.settlement(*args, **kwargs)
