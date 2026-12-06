"""Display-only history of the single source's most recently traded event."""
import json
import time
from .api import PublicAPI, DATA, GAMMA
from .sequence import fetch_activity


def _activity_topic(row):
    """Best-effort topic for fresh activity when Gamma has not indexed it yet."""
    text=' '.join(str(row.get(key,'')) for key in ('title','slug','event_slug','eventSlug')).lower()
    markers={
        'politics':('trump','biden','election','midterm','senate','congress','president',
                    'republican','democrat','government','prime-minister','geopolit',
                    'iran','israel','ukraine','ceasefire','nato','parliament'),
        'weather':('temperature','weather','rainfall','snowfall','precipitation','high temperature',
                   'low temperature','degrees c','degrees f'),
        'crypto':('bitcoin','ethereum','crypto','solana','xrp','dogecoin','btc','eth'),
        'esports':('esports','counter-strike','counter strike','cs2','dota 2','league of legends',
                   'valorant','starcraft'),
        'technology':('technology','artificial intelligence','openai','chatgpt','ai model'),
        'economy':('inflation','interest rate','federal reserve','fed rate','gdp','unemployment'),
        'culture':('box office','opening weekend','album','movie','film','grammy','oscars'),
    }
    return {topic for topic,terms in markers.items() if any(term in text for term in terms)}


def _condition_opened_at(api, wallet, row):
    """Return the newest BUY time for the selected market condition.

    This powers the "last market was opened" display. Using the oldest BUY
    for a condition made a recent re-entry/addition report the market's age
    from its first historical purchase, sometimes weeks earlier.
    """
    condition=row.get('condition_id')
    if condition:
        try:
            buys=[float(r['timestamp']) for r in fetch_activity(api,wallet,condition,time.time(),20)
                  if r.get('type')=='TRADE' and r.get('side')=='BUY']
            if buys:return max(buys)
        except Exception:
            pass
    return float(row['timestamp'])


def fetch_last_market(wallet, previous=None, categories=None):
    api=PublicAPI()
    api.request_control.background=True
    api.request_control.budget_wait_seconds=30
    try:
        scope=sorted(categories or [])
        metadata=None;event=None;seen=set();cursor=None;seen_cursors=set();slug_cache={}
        # A single page of 100 rows is too shallow for active traders. Their
        # recent feed can contain hundreds of fills in unrelated categories,
        # hiding the latest event that matches this bot's configured scope.
        for _ in range(3):
            params=dict(user=wallet,limit=500)
            if cursor:params['cursor']=cursor
            response=api.get(DATA,'/v2/activity',**params)
            rows=response.get('data')
            if not isinstance(rows,list):raise ValueError('Invalid activity response')
            trades=[r for r in rows if r.get('type')=='TRADE']
            if any(str(r.get('proxy_wallet','')).lower()!=wallet.lower() for r in trades):
                raise ValueError('Activity wallet mismatch')
            for latest in sorted(trades,key=lambda r:float(r['timestamp']),reverse=True):
                if latest.get('side') not in (None,'BUY'):continue
                if latest.get('is_combo') is True or latest.get('isCombo') is True:
                    # Combo activity is a real source BUY, but Data API leaves
                    # both slug fields empty and Gamma does not index the
                    # synthetic combo condition as a regular market. Record
                    # its activity timestamp directly for this display-only
                    # last-market indicator. This does not authorize copying
                    # or bypass any live market/category checks.
                    condition=str(latest.get('condition_id') or latest.get('conditionId') or '')
                    position=str(latest.get('token_id') or latest.get('combo_position_id') or
                                 latest.get('position_id') or latest.get('activity_id') or
                                 latest.get('id') or '')
                    if not condition and not position:continue
                    try:opened_at=float(latest['timestamp'])
                    except (KeyError,TypeError,ValueError):continue
                    market='combo:'+condition+':'+position
                    if (previous and previous.get('wallet')==wallet
                        and previous.get('categories',[])==scope and previous.get('opened_at') is not None
                        and float(previous['opened_at'])>opened_at):
                        return previous
                    return dict(wallet=wallet,event=market,market=market,opened_at=opened_at,
                                categories=scope,time_basis='combo_activity')
                event=latest.get('event_slug') or latest.get('eventSlug')
                if not event:
                    cid=latest.get('condition_id')
                    if not cid:continue
                    if cid not in slug_cache:
                        markets=api.get(GAMMA,'/markets',condition_ids=cid)
                        slug_cache[cid]={e['slug'] for m in markets if m.get('conditionId')==cid
                                         for e in m.get('events',[]) if e.get('slug')}
                    slugs=slug_cache[cid]
                    # Recent activity rows may omit event_slug, and a market
                    # can be linked to multiple Gamma events. Skip ambiguous
                    # rows and keep searching instead of failing the display.
                    if len(slugs)!=1:continue
                    event=next(iter(slugs))
                market=latest.get('slug') or latest.get('condition_id') or event
                if event in seen:continue
                seen.add(event)
                try:
                    candidate=api.get(GAMMA,'/events/slug/'+event)
                    if (not isinstance(candidate,dict) or not candidate
                        or candidate.get('error') or candidate.get('type')=='not found error'
                        or not candidate.get('slug')):
                        raise ValueError('Gamma event metadata unavailable')
                except Exception:
                    # Activity can appear in Data API before Gamma publishes
                    # the event metadata. Use its BUY timestamp as a prompt
                    # fallback instead of leaving an old cached opening time.
                    topic=_activity_topic(latest)
                    if scope and not topic.intersection(scope):
                        continue
                    opened_at=_condition_opened_at(api,wallet,latest)
                    if (previous and previous.get('wallet')==wallet
                        and previous.get('categories',[])==scope
                        and previous.get('opened_at') is not None
                        and float(previous['opened_at'])>opened_at):
                        return previous
                    return dict(wallet=wallet,event=event,
                                market=market,opened_at=opened_at,categories=scope,
                                time_basis='activity_fallback')
                if scope:
                    from .source_data import category
                    tags=candidate.get('tags',[])
                    names={str(t.get(k,'')).strip().lower() for t in tags for k in ('slug','label')}
                    topic='esports' if names & {'esports','e-sports','esport','e-sport'} else category(dict(candidate,_tags=tags))
                    if topic not in scope:continue
                metadata=candidate
                break
            if metadata:break
            paging=response.get('pagination',{})
            if not paging.get('has_more'):break
            cursor=paging.get('next_cursor')
            if not cursor or cursor in seen_cursors:raise ValueError('Invalid activity cursor')
            seen_cursors.add(cursor)
        if metadata is None:
            return dict(wallet=wallet,opened_at=None,categories=scope)
        # Track the individual market condition, not the parent event: a
        # single event can contain markets opened at very different times.
        opened_at=_condition_opened_at(api,wallet,latest)
        # A later add to an older market must not move the displayed opening
        # time backwards from a newer market already seen.
        if (opened_at is not None and previous and previous.get('wallet')==wallet
            and previous.get('categories',[])==scope and previous.get('opened_at') is not None
            and float(previous['opened_at'])>opened_at):
            return previous
        return dict(wallet=wallet,event=event,market=market,opened_at=opened_at,categories=scope)
    finally:api.session.close()


def empty_positions_message(state, config, now):
    assigned=config.get('assigned_trader',{})
    opened=None
    if assigned:
        tracked_names={str(item.get('name')) for item in config.get('traders',[])
                       if isinstance(item,dict) and item.get('name')}
        if assigned.get('name'):tracked_names.add(str(assigned['name']))
        for identity in state.get('announced_entry_events',{}):
            try:
                details=json.loads(identity)
                sources=details[1] if isinstance(details,list) and len(details)>1 else []
            except (TypeError,ValueError):
                continue
            if tracked_names.intersection(map(str,sources or [])):
                return ''
        record=state.get('single_last_market',{})
        opened=record.get('opened_at') if (record.get('wallet')==assigned.get('wallet')
            and record.get('categories',[])==sorted(assigned.get('categories',[]))) else None
        status=state.get('single_last_market_status',{})
        if opened is None:
            if status.get('wallet')!=assigned.get('wallet'):return '  Last market opening time: loading...'
            return {'budget':'  Last market opening time: waiting for request budget.',
                    'loading':'  Last market opening time: loading...',
                    'error':'  Last market opening time: retrying after request error.'}.get(
                        status.get('status'),'  Last market opening time unavailable.')
        if opened is None:
            statuses=state.get('source_last_market_status',{})
            current=[statuses.get(wallet,{}).get('status') for wallet in traders]
            if 'budget' in current:return '  Last market opening time: waiting for request budget.'
            if 'loading' in current or not current or any(value is None for value in current):
                return '  Last market opening time: loading...'
            if 'error' in current:return '  Last market opening time: retrying after request error.'
            return '  Last market opening time unavailable.'
    else:
        return ' Waiting for positions matching the filters.'
    hours=max(0,int((now-opened)//3600))
    if hours==0:return '  Last market was opened less than 1 hour ago'
    return f'  Last market was opened {hours} hour'+('s' if hours!=1 else '')+' ago'
