"""Read-only public Polymarket data. No signing keys or order submission."""
from __future__ import annotations
import json
import math
import re
import time
from datetime import datetime, timezone
import requests
from .http import http_session
from requests.adapters import HTTPAdapter
from .requests import RequestControl

GAMMA = 'https://gamma-api.polymarket.com'
DATA = 'https://data-api.polymarket.com'
CLOB = 'https://clob.polymarket.com'


class MarketUnavailable(ValueError):
    """Market metadata or order book is not available from the API."""


class StaleBook(ValueError):
    """Book unavailable for execution, not a fatal portfolio error."""
    def __init__(self,message,book=None):
        super().__init__(message)
        self.book=book



def number(value):
    if value is None:
        raise ValueError('Null numeric value from API')
    value = float(value)
    if not math.isfinite(value):
        raise ValueError('Non-finite API number')
    return value


def optional_number(value):
    """Parse an optional API number without treating null as a numeric value."""
    return None if value is None else number(value)


def timestamp(value):
    if isinstance(value, (float, int)):
        return number(value)
    dt = datetime.fromisoformat(str(value).replace('Z', '+00:00'))
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()


def array(value):
    return json.loads(value) if isinstance(value, str) else value


def positions_pagewalk(api,wallet,status,max_pages,since=None,conditions=None,include_archived=None):
    # Trading and hedge checks keep archived OPEN rows because they can still
    # be relevant to a source's historical basket. Telemetry asks for current
    # inventory only and explicitly disables that broader view.
    include_archived=(status=='OPEN') if include_archived is None else bool(include_archived)
    try:return _positions_pagewalk(api,wallet,status,max_pages,since,conditions,include_archived,500)
    except ValueError as exc:
        if 'pagination made no progress' not in str(exc):raise
        return _positions_pagewalk(api,wallet,status,max_pages,since,conditions,include_archived,499)


def _positions_pagewalk(api,wallet,status,max_pages,since,conditions,include_archived,page_size):
    cursor=None;seen=set();rows={}
    stagnant=0
    for _ in range(max_pages):
        params=dict(user=wallet,status=status,limit=page_size,sort_by='TIMESTAMP',
                    sort_direction='DESC',filter_amount=0)
        if conditions:params['condition']=','.join(conditions)
        if status=='OPEN':params['include_archived']='true' if include_archived else 'false'
        if cursor:params['cursor']=cursor
        response=api.get(DATA,'/v2/positions',**params)
        if not isinstance(response,dict) or not isinstance(response.get('data'),list):raise ValueError('Invalid positions envelope')
        before=len(rows)
        for row in response['data']:
            if str(row.get('proxy_wallet','')).lower()!=wallet.lower():raise ValueError('Source wallet mismatch')
            if not row.get('token_id') or not row.get('condition_id'):raise ValueError('Missing position identity')
            if conditions and row['condition_id'] not in conditions:raise ValueError('Unexpected source condition')
            token=str(row['token_id'])
            if token in rows and rows[token]!=row:raise ValueError('Positions changed during pagination; retry')
            rows[token]=row
        # Only CLOSED may stop early; old OPEN holdings can be the other side
        # of a recent trade and must remain visible to the hedge checks.
        if since is not None and status=='CLOSED' and response['data']:
            stamps=[number(r['last_event_at']) for r in response['data']]
            if any(a<b for a,b in zip(stamps,stamps[1:])):raise ValueError('Positions timestamp order invalid')
            if stamps[-1]<since:return list(rows.values())
        paging=response['pagination']
        if not paging['has_more']:return list(rows.values())
        cursor=paging.get('next_cursor')
        if not cursor or cursor in seen:raise ValueError('Invalid positions cursor')
        seen.add(cursor)
        stagnant=stagnant+1 if len(rows)==before else 0
        if stagnant>=2:raise ValueError('Positions pagination made no progress; refusing partial portfolio')
    raise ValueError(f'Positions pagination incomplete after {max_pages} pages ({len(rows)} unique positions); refusing partial portfolio')


class PublicAPI:
    def __init__(self):
        self.session = http_session()
        self.session.headers['User-Agent'] = 'cryptocartel-robot-live/1.0'
        self.session.mount('https://', HTTPAdapter(max_retries=0))
        self.request_control = RequestControl()
        self.request_retries = 2
        self.cache = {}

    def get(self, base, path, **params):
        url = base + path
        for attempt in range(self.request_retries + 1):
            self.request_control.acquire(url)
            started = time.monotonic()
            try:
                r = self.session.get(url, params=params, timeout=(5, 20))
            except requests.RequestException:
                self.request_control.record(url, 'network_error', time.monotonic()-started)
                raise
            self.request_control.record(url, str(r.status_code), time.monotonic()-started)
            if r.status_code==429:
                self.request_control.defer_host(
                    url,self.request_control.retry_after_seconds(r))
            # Do not amplify rate limiting with immediate retries.
            if r.status_code not in (500, 502, 503, 504) or attempt == self.request_retries:
                break
            r.close()
            time.sleep(.5 * (2 ** attempt))
        r.raise_for_status()
        return r.json()

    def cached(self, key, ttl, fetch):
        return self.request_control.cached(key, ttl, fetch)

    def resolve(self, trader):
        wallet = trader.get('wallet', '').lower()
        if re.fullmatch(r'0x[0-9a-f]{40}', wallet):
            return wallet
        name = trader['profile'].rstrip('/').split('/')[-1].lstrip('@')
        data = self.get(GAMMA, '/public-search', q=name, search_profiles='true', limit_per_type=20)
        hits = {p['proxyWallet'].lower() for p in data.get('profiles', [])
                if isinstance(p,dict) and isinstance(p.get('proxyWallet'),str)
                and str(p.get('name', '')).casefold() == name.casefold()}
        if len(hits) != 1:
            raise ValueError(f'Cannot uniquely resolve @{name}; specify wallet in config')
        return hits.pop()

    def positions_value(self, wallet):
        response=self.get(DATA,'/v2/value',user=wallet)
        # Data API v2 returns one object in a {data: ...} envelope, unlike
        # the retired v1 /value route, which returned a list of {user,value}.
        row=response.get('data') if isinstance(response,dict) else None
        if not isinstance(row,dict):raise ValueError('Invalid portfolio value response')
        proxy_wallet=row.get('proxy_wallet') or row.get('user')
        if str(proxy_wallet or '').lower()!=wallet.lower():
            raise ValueError('Portfolio value wallet does not match request')
        value=number(row['value'])
        if not math.isfinite(value) or value<0:raise ValueError('Invalid portfolio value')
        return value

    def positions(self, wallet, conditions=None):
        from .market_event import basket_key
        # Cursor pagination has no legacy 10,000-offset ceiling. Include all
        # positive holdings (even archived) before any hedge filters.
        if conditions is None:
            rows = positions_pagewalk(self, wallet, 'OPEN', 200)
        else:
            ids=sorted(set(conditions));rows=[]
            for offset in range(0,len(ids),20):
                rows.extend(positions_pagewalk(self,wallet,'OPEN',200,conditions=ids[offset:offset+20]))
        # A condition-filtered snapshot alone cannot detect sibling outcomes.
        # Expand mutually exclusive events before checking their exposure.
        events={};exclusive_events=set();augmented_events=set();condition_slugs={}
        by_event={}
        for r in rows:
            slug=r.get('event_slug') or r.get('eventSlug')
            if slug:by_event.setdefault(slug,set()).add(r['condition_id'])
        uncertain={r['condition_id'] for r in rows if r.get('negative_risk') and not (r.get('event_slug') or r.get('eventSlug'))}
        for slug,cids in by_event.items():
            if conditions is None and len(cids)<2:continue
            try:
                event=self.cached(('event',slug),300,lambda slug=slug:self.get(GAMMA,'/events/slug/'+slug))
                ids={m['conditionId'] for m in event.get('markets',[]) if m.get('conditionId')}
                if not cids<=ids:raise ValueError('Incomplete event outcome metadata')
                events[slug]=ids
                condition_slugs.update({str(m['conditionId']):str(m.get('slug') or '')
                                        for m in event.get('markets',[]) if m.get('conditionId')})
                if event.get('negRisk'):exclusive_events.add(slug)
                if event.get('negRiskAugmented'):augmented_events.add(slug)
                if conditions is not None:
                    extra=sorted(ids-set(conditions))
                    if extra:
                        # Do not combine the seed's earlier quantities with
                        # later sibling quantities. Replace the whole event.
                        complete=[];event_ids=sorted(ids)
                        for offset in range(0,len(event_ids),20):
                            complete.extend(positions_pagewalk(self,wallet,'OPEN',200,conditions=event_ids[offset:offset+20]))
                        rows=[r for r in rows if r['condition_id'] not in ids]+complete
            except (requests.RequestException,ValueError,KeyError,TypeError):
                uncertain.update(cids)
        normalized=[dict(r, proxyWallet=r['proxy_wallet'], asset=str(r['token_id']),
                     conditionId=r['condition_id'], size=number(r['current_size']),
                     # Polymarket can return an open position before its
                     # average entry price is populated. Size is sufficient
                     # for copy sizing; a missing entry price must not abort
                     # the entire source snapshot.
                     avgPrice=optional_number(r.get('avg_price')), curPrice=r.get('current_price'),
                     currentValue=r.get('current_value'), endDate=r.get('end_date'),
                     outcomeIndex=r.get('outcome_index'), oppositeAsset=r.get('opposite_token_id'))
                for r in rows if number(r['current_size']) > 0]
        # Added sibling queries can overlap; never double source quantities.
        normalized=list({(p['conditionId'],p['asset']):p for p in normalized}.values())
        for slug,ids in events.items():
            if slug not in exclusive_events:continue
            sides={0:set(),1:set()}
            for p in normalized:
                if p['conditionId'] in ids and p['size']>.05:
                    index=p.get('outcomeIndex')
                    if index not in (0,1):uncertain.add(p['conditionId'])
                    else:sides[index].add(p['conditionId'])
            # YES on different exclusive winners splits the bet; NO on several
            # alternatives covers each other's losing outcomes. YES A / NO B
            # is compatible and is not an opposing hedge.
            blocked=ids if any(len(cids)>1 for cids in sides.values()) else set()
            for p in normalized:
                if p['conditionId'] in blocked:p['_event_hedged']=True
        event_legs={}
        for p in normalized:
            slug=p.get('event_slug') or p.get('eventSlug')
            if slug and p['size']>.05:
                market_slug=p.get('slug') or p.get('marketSlug') or condition_slugs.get(p['conditionId'])
                if market_slug:p['_market_slug']=market_slug
                key=basket_key(slug,market_slug,p['conditionId'])
                event_legs.setdefault(key,[]).append(dict(condition=p['conditionId'],token=p['asset']))
        for p in normalized:
            if p['conditionId'] in uncertain:p['_event_unverified']=True
            slug=p.get('event_slug') or p.get('eventSlug')
            if slug:
                market_slug=p.get('slug') or p.get('marketSlug') or condition_slugs.get(p['conditionId'])
                if market_slug:p['_market_slug']=market_slug
                key=basket_key(slug,market_slug,p['conditionId'])
                p['_event_parent_slug']=slug
                p['_event_market_group']=key
                p['_event_key']=key
                p['_event_exclusive']=slug in exclusive_events
                p['_event_conditions']=sorted(events.get(slug,[])) if slug not in augmented_events else []
                p['_event_legs']=event_legs.get(key,[])
        return normalized

    def market_fresh(self, condition):
        return self.market(condition, fresh=True)

    def market(self, condition, fresh=False):
        def fetch():
            rows = self.get(GAMMA, '/markets', condition_ids=condition)
            matches = [m for m in rows if m.get('conditionId', '').lower() == condition.lower()]
            if not matches:
                raise MarketUnavailable('Market not found: '+condition)
            if len(matches) != 1:
                raise ValueError('Market not uniquely found: ' + condition)
            m = dict(matches[0])
            tags = self.get(GAMMA, f"/markets/{m['id']}/tags")
            if not isinstance(tags, list) or not tags:
                raise ValueError('Market category unavailable; cannot exclude crypto')
            m['_tags'] = tags
            return m
        return fetch() if fresh else self.cached(('market', condition), 120, fetch)

    def book(self, token):
        # Retry once; do not silently accept an old order book.
        for attempt in range(2):
            try:
                b = self.get(CLOB, '/book', token_id=token, **({'_fresh': time.time_ns()} if attempt else {}))
            except requests.HTTPError as exc:
                if exc.response is not None and exc.response.status_code==404:
                    raise MarketUnavailable('Order book not found: '+str(token)) from exc
                raise
            if str(b.get('asset_id')) != str(token):
                raise ValueError('Book token mismatch')
            at = number(b['timestamp']) / 1000
            age = time.time() - at
            if -5 <= age <= 60:
                return b
        raise StaleBook(f'Book timestamp age {age:.0f}s; skipped after retry',book=b if age>=0 else None)

    def settlement(self, condition, token):
        try:
            m = self.get(CLOB, '/markets/' + condition)
        except requests.HTTPError as exc:
            if exc.response is None or exc.response.status_code!=404:raise
            m = {}
        tokens = m.get('tokens', [])
        winners = [t for t in tokens if t.get('winner') is True]
        if m.get('closed') and len(winners) == 1 and any(str(t.get('token_id')) == token for t in tokens):
            return float(str(winners[0]['token_id']) == token)
        # No inference from near-1 prices. Include officially resolved split/void.
        rows = self.get(GAMMA, '/markets', condition_ids=condition, closed='true')
        for g in rows:
            if g.get('conditionId') != condition or g.get('umaResolutionStatus') != 'resolved':
                continue
            ids, prices = array(g.get('clobTokenIds', [])), array(g.get('outcomePrices', []))
            if token in ids and len(prices) == len(ids):
                ps = list(map(number, prices))
                if all(0 <= p <= 1 for p in ps) and abs(sum(ps)-1) < 1e-8:
                    return ps[ids.index(token)]
        return None

    def leaderboard(self, period, limit=50, wallet=None):
        args = dict(timePeriod=period, orderBy='PNL', category='OVERALL')
        if wallet:
            return self.get(DATA, '/v1/leaderboard', user=wallet, limit=1, **args)
        rows = []
        for offset in range(0, min(limit, 1000), 50):
            page = self.get(DATA, '/v1/leaderboard', offset=offset,
                            limit=min(50, limit-offset), **args)
            rows.extend(page)
            if len(page) < min(50, limit-offset):
                break
        return rows

    def pnl_series(self, wallet):
        d = self.get(DATA, '/v2/user-pnl', user=wallet, interval='max', fidelity='1d')
        return d['data']['points']
