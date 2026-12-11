"""Public trade notifications; snapshots remain authoritative for quantities.

Worker threads never place orders or mutate the journal. An overlapping durable
cursor survives retries/restarts; identical notifications cannot create orders.
"""
import collections
import hashlib
import json
import math
import re
import sqlite3
import time
from concurrent.futures import ThreadPoolExecutor
from .api import DATA,GAMMA,PublicAPI
from .sequence import fetch_activity
from .combos import (ComboRFQExecutor, activity_key, first_entry_timestamp,
    order_combo_activity, parse_combo_activity, tracking_decision)
from .i18n import localized_combo_reason as localized_reason


class ActivitySnapshotNotReady(RuntimeError):
    """The activity feed is newer than the indexed source-position snapshot."""
    def __init__(self,event,token,trade_at,snapshot_at,reason):
        super().__init__(reason)
        self.event=str(event or '')
        self.token=str(token or '')
        self.trade_at=float(trade_at or 0)
        self.snapshot_at=float(snapshot_at or 0)
        self.reason=str(reason)


def activity_copy_authority(notices):
    """Return whether a notice contains BUYs and tokens with confirmed SELLs.

    A BUY activity can authorize an entry, but it must never authorize an exit
    when an event-scoped position read temporarily omits the newly bought leg.
    """
    if isinstance(notices,dict):notices=(notices,)
    buy_seen=False;sell_tokens=set()
    for notice in notices or ():
        if not isinstance(notice,dict):continue
        trades=notice.get('tokens',{})
        if not isinstance(trades,dict):continue
        for token,trade in trades.items():
            if not isinstance(trade,dict):continue
            side=str(trade.get('side') or '').upper()
            if side=='BUY':buy_seen=True
            elif side=='SELL':sell_tokens.add(str(token))
    return buy_seen,sell_tokens


def pending_buy_tokens(notices):
    """Tokens whose latest queued source activity is BUY."""
    if isinstance(notices,dict):notices=(notices,)
    result=set()
    for notice in notices or ():
        if not isinstance(notice,dict):continue
        tokens=notice.get('tokens',{})
        if not isinstance(tokens,dict):continue
        result.update(str(token) for token,trade in tokens.items()
                      if isinstance(trade,dict) and str(trade.get('side') or '').upper()=='BUY')
    return result


def tracked_source_rows(bot,source):
    """Open lots and submitted BUYs owned by one source trader."""
    rows=[dict(pos,token=pos.get('token')) for pos in bot.store.opened()
          if source in ([pos.get('event_source')] if pos.get('event_source')
                        else pos.get('sources',[]))]
    for item in bot.pending().values():
        row=item.get('row',item)
        if source in ([row.get('event_source')] if row.get('event_source') else row.get('sources',[])):
            rows.append(dict(row,token=item.get('token') or row.get('token')))
    for order in bot.store.state.get('live_orders',{}).values():
        row=order.get('row',{})
        if (not order.get('done') and order.get('side')=='BUY'
                and source in ([row.get('event_source')] if row.get('event_source') else row.get('sources',[]))):
            rows.append(dict(row,token=order.get('token') or row.get('token')))
    return rows


def mark_notice_buys(rows,notice):
    """Tag only the tokens with a confirmed BUY in this activity notice."""
    buys={str(token):trade for token,trade in (notice.get('tokens') or {}).items()
          if isinstance(trade,dict) and str(trade.get('side') or '').upper()=='BUY'}
    for row in rows:
        token=str(row.get('asset') or row.get('token_id') or '')
        trade=buys.get(token)
        try:
            row['_activity_buy_confirmed']=bool(trade and
                float(row.get('_activity_last_buy_at') or 0.)>=float(trade.get('at') or 0.)-1e-6)
        except (TypeError,ValueError):row['_activity_buy_confirmed']=False
        if trade and row['_activity_buy_confirmed']:
            row['_activity_signal_id']=trade.get('activity_id') or ''
    return rows


def report_activity_error(bot,message):
    """Surface async activity failures in both the runtime log and dashboard."""
    errors=getattr(bot,'execution_errors',None)
    if errors is None:
        getattr(bot,'error_logger',lambda _:None)(message)
        return
    errors.append(message)
    # RuntimeErrors logs from append(); plain list fakes and maintenance tools do not.
    if not hasattr(errors,'report'):
        getattr(bot,'error_logger',lambda _:None)(message)


def activity_pagewalk(api,wallet,start,end):
    cursor=None;seen=set();rows=[]
    for _ in range(20):
        params=dict(user=wallet,start=int(start),end=int(end),limit=500)
        if cursor:params['cursor']=cursor
        response=api.get(DATA,'/v2/activity',**params)
        if not isinstance(response,dict) or not isinstance(response.get('data'),list):
            raise ValueError('Invalid activity response: expected object with data list')
        for row in response['data']:
            if not isinstance(row,dict):raise ValueError('Invalid activity row: expected object')
            if str(row.get('proxy_wallet','')).lower()!=wallet.lower():raise ValueError('Activity wallet mismatch')
            if not start<=float(row['timestamp'])<=end:continue
            rows.append(row)
        paging=response['pagination']
        if not paging['has_more']:return rows
        cursor=paging.get('next_cursor')
        if not cursor or cursor in seen:raise ValueError('Invalid activity cursor')
        seen.add(cursor)
    raise ValueError('Incomplete activity window')


def fetch_changes(wallet,start,end,background=False):
    api=PublicAPI()
    api.request_control.background=background
    try:return activity_pagewalk(api,wallet,start,end)
    finally:api.session.close()


def fetch_snapshot(wallet):
    api=PublicAPI()
    try:
        rows=api.positions(wallet)
        # Timestamp the completed snapshot read. Stamping before the request
        # counted proxy latency and time waiting in the worker queue as the
        # age of data that had not even been fetched yet.
        return time.time(),rows
    finally:api.session.close()


def fetch_combo_positions(wallet,condition=None,api=None):
    """Read authoritative Data API v2 combo positions with opaque cursors."""
    owned=api is None
    api=api or PublicAPI()
    cursor=None;seen_cursors=set();rows={}
    try:
        for _ in range(20):
            params={'user':wallet,'limit':1000}
            if condition:params['condition_id']=condition
            if cursor:params['cursor']=cursor
            response=api.get(DATA,'/v2/positions/combos',**params)
            if not isinstance(response,dict):raise ValueError('Invalid combo positions response')
            data=response.get('data')
            paging=response.get('pagination') or {}
            if isinstance(data,dict):
                paging=data.get('pagination') or paging
                data=data.get('data',data.get('combos'))
            if not isinstance(data,list):raise ValueError('Invalid combo positions response')
            for row in data:
                if not isinstance(row,dict):raise ValueError('Invalid combo position row')
                row_wallet=str(row.get('proxy_wallet') or row.get('wallet') or '').lower()
                if row_wallet and row_wallet!=wallet.lower():raise ValueError('Combo position wallet mismatch')
                cid=str(row.get('combo_condition_id') or row.get('condition_id') or '')
                pid=str(row.get('combo_position_id') or row.get('position_id') or '')
                if not cid or not pid:raise ValueError('Combo position is missing its identity')
                if condition and cid.lower()!=condition.lower():continue
                key=(cid.lower(),pid)
                if key in rows and rows[key]!=row:raise ValueError('Combo positions changed during pagination')
                rows[key]=row
            next_cursor=response.get('next_cursor') or paging.get('next_cursor')
            has_more=response.get('has_more',paging.get('has_more',bool(next_cursor)))
            if not has_more:return list(rows.values())
            if not next_cursor or next_cursor in seen_cursors:raise ValueError('Invalid combo position cursor')
            seen_cursors.add(next_cursor);cursor=next_cursor
        raise ValueError('Combo position pagination incomplete')
    finally:
        if owned:api.session.close()


def fetch_combo_position(wallet,condition,position_id):
    api=PublicAPI();api.request_control.background=True
    try:
        rows=fetch_combo_positions(wallet,condition,api=api)
        row=next((item for item in rows if str(item.get('combo_position_id') or item.get('position_id'))==str(position_id)),None)
        if row is None:return None
        # Combo positions expose leg token IDs, not category metadata. Resolve
        # each condition through Gamma so the instance's normal topic filters
        # can be enforced before an RFQ quote is accepted.
        for leg in row.get('legs') or []:
            if not isinstance(leg,dict):continue
            leg_condition=str(leg.get('leg_condition_id') or leg.get('condition_id') or leg.get('conditionId') or '')
            if not leg_condition:continue
            matches=api.get(GAMMA,'/markets',condition_ids=leg_condition)
            matches=[market for market in matches if str(market.get('conditionId') or '').lower()==leg_condition.lower()]
            if len(matches)==1:
                metadata=dict(matches[0]);tags=list(metadata.get('tags') or [])
                for event in metadata.get('events') or []:
                    if isinstance(event,dict):tags.extend(event.get('tags') or [])
                metadata['_tags']=tags
                leg['_market_metadata']=metadata
        return row
    finally:api.session.close()


def combo_market_filter_reason(combo,config,wallet):
    """Fail closed unless every combo leg has metadata and is enabled."""
    # Standalone deliberately has no per-topic filter: it copies the selected
    # source without the service's instance policy.
    if str(config.get('mode') or '').strip().lower()=='standalone':return None
    categories=config.get('market_categories')
    if not isinstance(categories,list) or not categories:return 'market_category_unknown'
    assigned=next((item for item in config.get('assigned_traders',[])
                   if str(item.get('wallet') or '').lower()==str(wallet).lower()),None)
    filters=(assigned or {}).get('marketFilters',(assigned or {}).get('market_filters'))
    if not isinstance(filters,dict):filters=config.get('market_filters')
    if not isinstance(filters,dict):return 'market_category_unknown'
    legs=combo.get('legs')
    if not isinstance(legs,list) or len(legs)<2:return 'market_category_unknown'
    from .market_filters import market_filter_keys
    for leg in legs:
        metadata=leg.get('_market_metadata') if isinstance(leg,dict) else None
        if not isinstance(metadata,dict):return 'market_category_unknown'
        keys=market_filter_keys(metadata,categories)
        if not keys:return 'market_category_unknown'
        # The classifier deliberately returns `other` when no configured
        # category matches. Treat that as the user's explicit Other markets
        # bucket instead of rejecting every untagged/uncategorized combo leg.
        if any(filters.get(key,True) is False for key in keys):return 'market_filter_disabled'
    return None


def audit_entry(wallet,event,started,max_age=120):
    """Build a first-entry basket from confirmed activity, without positions polling."""
    return _audit_event_activity(wallet,event,started,require_fresh_buy=True)


def audit_event_snapshot(wallet,event,started,max_age=120):
    """Replay confirmed event trades into current source quantities, including full exits."""
    return _audit_event_activity(wallet,event,started,require_fresh_buy=False)


def _audit_event_activity(wallet,event,started,*,require_fresh_buy):
    api=PublicAPI();at=time.time()
    try:
        from .market_event import event_markets,split_basket_key
        parent,_=split_basket_key(event)
        if str(event).startswith('market:'):
            condition=str(event).split(':',1)[1]
            ids={condition}
            matches=api.get(GAMMA,'/markets',condition_ids=condition)
            markets=[m for m in matches if str(m.get('conditionId') or '').lower()==condition.lower()]
        else:
            metadata=api.get(GAMMA,'/events/slug/'+parent)
            markets=event_markets(metadata,event)
            ids={str(m['conditionId']) for m in markets}
        if not ids:raise ValueError('Empty event identity')
        history=[]
        for cid in sorted(ids):history.extend(fetch_activity(api,wallet,cid,at,20))
        at=time.time()
        history=[r for r in history if r['type'] not in ('REWARD','MAKER_REBATE','TAKER_REBATE','YIELD')]
        # The confirmed activity fills are the entry source of truth. The
        # positions endpoint can lag the trade by minutes, so it must not gate
        # ordinary market entries or determine their copied size.
        fresh_trades=[r for r in history if r['type']=='TRADE' and r.get('side') in ('BUY','SELL')
                      and started<=float(r['timestamp'])<=at]
        fresh_buys=[r for r in fresh_trades if r.get('side')=='BUY']
        if not fresh_trades or (require_fresh_buy and not fresh_buys):return at,None,[]
        # Keep the entry proof aligned with the latest source BUY. Using the
        # first-ever BUY made later fresh purchases look stale and left a
        # timed-out cash entry permanently blocked.
        proof_at=(max(float(r['timestamp']) for r in fresh_buys) if fresh_buys
                  else max(float(r['timestamp']) for r in fresh_trades))
        fresh_buy_keys={(str(r.get('condition_id') or r.get('conditionId') or ''),
                         str(r.get('token_id') or r.get('asset') or ''))
                        for r in fresh_buys}
        fresh_buy_ids={}
        for trade in fresh_buys:
            identity=(str(trade.get('condition_id') or trade.get('conditionId') or ''),
                      str(trade.get('token_id') or trade.get('asset') or ''))
            activity_id=str(trade.get('transactionHash') or trade.get('transaction_hash')
                            or trade.get('id') or hashlib.sha256(
                                json.dumps(trade,sort_keys=True).encode()).hexdigest())
            previous=fresh_buy_ids.get(identity)
            if previous is None or float(trade['timestamp'])>=previous[0]:
                fresh_buy_ids[identity]=(float(trade['timestamp']),activity_id)
        by_condition={str(m.get('conditionId')):m for m in markets}
        inventory={}
        for trade in sorted(history,key=lambda r:float(r['timestamp'])):
            if trade.get('type') not in ('TRADE','MERGE'):continue
            # A fresh BUY above authorizes this entry; reconstruct the source's
            # full live token quantity from the whole market history so earlier
            # buys are included and intervening sells are netted out.
            condition=str(trade.get('condition_id') or trade.get('conditionId') or '')
            if condition not in ids:continue
            try:quantity=float(trade.get('size'))
            except (TypeError,ValueError):continue
            if not math.isfinite(quantity) or quantity<=0:continue
            if trade.get('type')=='MERGE':
                market=by_condition.get(condition,{})
                tokens=market.get('clobTokenIds') or market.get('clob_token_ids') or []
                if isinstance(tokens,str):
                    try:tokens=json.loads(tokens)
                    except (TypeError,ValueError):tokens=[]
                for token in map(str,tokens):
                    slot=inventory.get((condition,token))
                    if slot:
                        removed=min(quantity,slot['size'])
                        slot['size']-=removed
                        slot['cost']=max(0.,slot['cost']-removed*slot['avg_price'])
                        slot['at']=float(trade['timestamp'])
                continue
            token=str(trade.get('token_id') or trade.get('asset') or '')
            if not token:continue
            key=(condition,token)
            slot=inventory.setdefault(key,dict(size=0.,cost=0.,avg_price=0.,at=0.,
                last_buy_at=0.,sample=trade))
            if trade.get('side')=='BUY':
                slot['size']+=quantity
                slot['last_buy_at']=float(trade['timestamp'])
                try:price=float(trade.get('price'))
                except (TypeError,ValueError):price=0.
                if math.isfinite(price) and 0<price<=1:slot['cost']+=quantity*price
                slot['avg_price']=slot['cost']/slot['size'] if slot['size']>0 else 0.
            elif trade.get('side')=='SELL':
                removed=min(quantity,slot['size'])
                slot['size']-=removed
                slot['cost']=max(0.,slot['cost']-removed*slot['avg_price'])
                slot['avg_price']=slot['cost']/slot['size'] if slot['size']>1e-9 else 0.
            else:continue
            slot['at']=float(trade['timestamp']);slot['sample']=trade
        positions=[]
        for (condition,token),slot in inventory.items():
            if slot['size']<=.05:continue
            trade=slot['sample'];market=by_condition.get(condition,{})
            positions.append(dict(conditionId=condition,asset=token,size=slot['size'],
                avgPrice=slot['avg_price'] or None,
                _activity_entry_price=slot['avg_price'] or None,
                title=trade.get('title') or market.get('question') or market.get('title') or '',
                question=market.get('question') or market.get('title') or '',
                outcome=trade.get('outcome') or '',slug=trade.get('slug') or market.get('slug') or '',
                proxyWallet=wallet,last_event_at=slot['at'],_activity_last_buy_at=slot['last_buy_at'],_event_key=event,
                _event_market_group=event,_signal_event_match=True,_source_activity_only=True,
                _activity_buy_confirmed=(condition,token) in fresh_buy_keys,
                _activity_signal_id=fresh_buy_ids.get((condition,token),(0,''))[1]))
        basket_legs=[dict(condition=p['conditionId'],token=p['asset']) for p in positions]
        for row in positions:row['_event_legs']=basket_legs
        # Return the feed's latest timestamp even when a rapid source exit
        # leaves no net new quantity, so the signal is not retried forever.
        return time.time(),proof_at,positions
    finally:api.session.close()


class ActivityWatch:
    def __init__(self,bot,fetch=fetch_changes,snapshot=fetch_snapshot,audit=audit_entry,
                 executor=None,audit_event=audit_event_snapshot):
        self.bot=bot;self.fetch=fetch;self.snapshot=snapshot;self.audit=audit
        self.audit_event=audit_event
        self.pool=executor or ThreadPoolExecutor(max_workers=10,thread_name_prefix='copy-activity')
        self.jobs={};self.due={};self.busy=False
        self.combo_executor=ComboRFQExecutor()
        self.combo_jobs={};self.combo_due={};self.combo_last_snapshot=0.
        self.display_pool=None;self.display_job=None;self.display_due=0.
        # A persisted cursor's `started` value belongs to an older process.
        # Reusing it on restart replays arbitrarily old source history as if
        # it were a new entry. Keep only the short overlap needed to catch
        # trades around startup; current owner snapshots still reconcile
        # positions already copied by this bot.
        now=time.time();startup_from=now-120.
        cursors=bot.store.state.setdefault('activity_cursors',{})
        self.recovered_wallets=set()
        stale_unavailable={str(action.get('event_key')) for action in
            bot.store.state.get('recent_actions',[])
            if action.get('kind')=='ENTRY_WAIT'
            and str(action.get('skip_reason') or '').casefold() in {
                'market data is unavailable','данные рынка недоступны',
                'рынок временно недоступен'}
            and float(action.get('at') or 0)<startup_from
            and action.get('event_key')}
        if stale_unavailable:
            bot.store.state['recent_actions']=[action for action in
                bot.store.state.get('recent_actions',[])
                if not (action.get('kind')=='ENTRY_WAIT'
                    and action.get('event_key') in stale_unavailable
                    and str(action.get('skip_reason') or '').casefold() in {
                        'market data is unavailable','данные рынка недоступны',
                        'рынок временно недоступен'})]
            notices=bot.store.state.setdefault('entry_wait_notices',{})
            for event in stale_unavailable:notices.pop(event,None)
        for _,wallet in getattr(bot,'traders',[]):
            wallet=str(wallet).lower()
            old=cursors.get(wallet,{})
            record=dict(old)
            record.update(started=startup_from,cursor=now,history_cursor=now)
            record['pending']={event:notice for event,notice in old.get('pending',{}).items()
                if float((notice or {}).get('at') or 0)>=startup_from}
            record['combo_pending']={key:item for key,item in old.get('combo_pending',{}).items()
                if float((item or {}).get('timestamp') or 0)>=startup_from}
            self.save(wallet,record)
            # Recent events are recovered by the normal poll overlap. Never
            # launch a process-start backfill across the old persisted cursor.
            self.recovered_wallets.add(wallet)
        self.snapshot_lag_retries={}
        self.snapshot_lag_logs={}
        gate=bot.c.get('_fresh_entries')
        if gate:
            gate.activity_proofs=lambda:bot.store.state.get('activity_proofs',{})
            gate.deferred_events=lambda:bot.store.state.get('deferred_cash_entries',{})

    def close(self, wait=False):
        self.pool.shutdown(wait=wait,cancel_futures=True)
        if self.display_pool:self.display_pool.shutdown(wait=wait,cancel_futures=True)

    def update_last_market(self,now):
        assigned=self.bot.c.get('assigned_trader',{})
        if not assigned:return
        if self.display_job and self.display_job.done():
            delay=60
            try:
                record=self.display_job.result()
                self.bot.store.commit('SINGLE_LAST_MARKET',record)
                self.bot.store.state['single_last_market_status']=dict(wallet=assigned['wallet'],status='ready')
            except Exception as exc:
                from .requests import LocalBudgetBusy
                self.bot.store.state['single_last_market_status']=dict(
                    wallet=assigned['wallet'],status='budget' if isinstance(exc,LocalBudgetBusy) else 'error')
                delay=10
                getattr(self.bot,'error_logger',lambda _:None)('Last market display: '+str(exc)[:150])
            self.display_job=None;self.display_due=now+delay
        if self.display_job or now<self.display_due:return
        if not self.display_pool:
            self.display_pool=ThreadPoolExecutor(max_workers=1,thread_name_prefix='last-market-display')
        from .last_market import fetch_last_market
        self.bot.store.state['single_last_market_status']=dict(wallet=assigned['wallet'],status='loading')
        self.display_job=self.display_pool.submit(fetch_last_market,assigned['wallet'],
                                                  self.bot.store.state.get('single_last_market'),assigned.get('categories',[]))

    def save(self,wallet,record):
        self.bot.store.commit('ACTIVITY_CURSOR',dict(wallet=wallet,record=record))

    def ingest(self,wallet,rows,end,history=False):
        state=self.bot.store.state;record=dict(state['activity_cursors'][wallet])
        seen=dict(record.get('seen',{}));pending=dict(record.get('pending',{}))
        combo_seen=dict(record.get('combo_seen',{}));combo_pending=dict(record.get('combo_pending',{}))
        combo_rows=[];fast_trades=collections.defaultdict(list);fast_last_side={};confirmed_sells=[]
        for r in rows:
            at=float(r['timestamp'])
            key=hashlib.sha256(json.dumps(r,sort_keys=True).encode()).hexdigest()
            is_combo=r.get('is_combo') is True or r.get('isCombo') is True
            if at<record['started']:continue
            if is_combo:
                try:item=parse_combo_activity(wallet,r)
                except (ValueError,TypeError,KeyError) as exc:
                    if history:continue
                    getattr(self.bot,'error_logger',lambda _:None)(
                        f'COMBO activity rejected {wallet} | {type(exc).__name__}')
                    continue
                if item is None:continue
                if item['dedupe_key'] in combo_seen:continue
                combo_seen[item['dedupe_key']]=item['timestamp']
                # Backfill advances the cursor only. Historical combo trades
                # must not create pending orders or user-visible decisions.
                if history:continue
                if item['side']=='BUY' and not self.bot.c.get('copy_combos',True):
                    self._combo_finish(wallet,item,'SKIPPED_FILTERED',localized_reason('combo_disabled'))
                    continue
                combo_rows.append(item)
                continue
            if key in seen and not history:continue
            seen[key]=at
            if r['type']!='TRADE' or r.get('side') not in ('BUY','SELL'):continue
            # Historical scans exist only to advance a legacy cursor. Entry
            # signals come from the live poll window, never from old trades.
            if history:continue
            parent_event=r.get('event_slug') or r.get('eventSlug')
            has_source_event=bool(parent_event)
            condition_id=r.get('condition_id') or r.get('conditionId')
            market_slug=r.get('slug') or r.get('marketSlug')
            if not parent_event and condition_id:
                # Activity rows sometimes omit event_slug. Resolve the market
                # identity before falling back to market:<condition>, which
                # loses the basket scope and fails live coverage checks.
                try:
                    markets=self.bot.api.get(GAMMA,'/markets',condition_ids=condition_id)
                    matches=[m for m in markets if str(m.get('conditionId') or '').lower()==str(condition_id).lower()]
                    if len(matches)==1:
                        market=matches[0]
                        event_slugs={str(item.get('slug')) for item in market.get('events',[])
                                     if isinstance(item,dict) and item.get('slug')}
                        if len(event_slugs)==1:parent_event=next(iter(event_slugs))
                        market_slug=market_slug or market.get('slug')
                except Exception:
                    pass
            if not parent_event and condition_id:parent_event='market:'+str(condition_id)
            if not parent_event:continue
            from .market_event import basket_key
            event=basket_key(parent_event,market_slug,condition_id)
            token=str(r.get('token_id') or r.get('asset') or '')
            if (not history and has_source_event and market_slug and condition_id and token
                    and not re.search(r'(?i)-game-\d+(?=-|$)',str(market_slug))):
                identity=(event,str(condition_id),token)
                if at>=fast_last_side.get(identity,(0,''))[0]:
                    fast_last_side[identity]=(at,str(r['side']))
                fast_trades[identity].append(r)
            if r['side']=='BUY' and not history:
                stopped=state.get('entry_no_retry',{})
                stop_key=next((candidate for candidate,value in stopped.items()
                    if str(value or '')==token and str(candidate).split('|',1)[0].lower()==str(condition_id).lower()),None)
                if stop_key:
                    meta=state.get('entry_no_retry_meta',{}).get(stop_key,{})
                    baseline=float(meta.get('source_buy_at') or 0.)
                    matching_actions=[action for action in state.get('recent_actions',[])
                        if action.get('kind')=='ENTRY_WAIT' and action.get('event_key')==event
                        and str(action.get('token') or '')==token
                        and str(action.get('condition') or '').split('|',1)[0].lower()==str(condition_id).lower()
                        and any(term in (str(action.get('skip_reason') or '')+' '+str(action.get('text') or '')).lower()
                                for term in ('balance','cash','баланс','денег'))]
                    if baseline<=0 and matching_actions:
                        baseline=max(float(action.get('at') or 0.) for action in matching_actions)
                    # A new source fill is the only signal allowed to reopen a
                    # token stopped after the one quiet cash retry. Merely
                    # seeing the same old position again must stay terminal.
                    if baseline>0 and at>baseline:
                        self.bot.store.commit('LIVE_ENTRY_RETRY_REOPEN',dict(
                            condition=stop_key,token=token,event_key=event,
                            sourceBuyAt=at,previousSourceBuyAt=baseline))
                        terminal_key=wallet.lower()+'|'+event
                        terminal=state.get('skipped_source_events',{}).get(terminal_key)
                        old_skip=next((action.get('skip_reason') for action in reversed(state.get('recent_actions',[]))
                            if action.get('kind')=='ENTRY_WAIT' and action.get('event_key')==event
                            and str(action.get('token') or '')==token),None)
                        if terminal or old_skip:
                            self.bot.store.commit('ENTRY_SKIP_REOPEN',dict(
                                key=terminal_key,event_key=event,skip_reason=old_skip))
                        runtime=getattr(self.bot,'runtime',None)
                        if runtime and hasattr(runtime,'info'):
                            runtime.info('ACTIVITY newer source BUY reopened stopped token | %s | token=%s | %.3f > %.3f',
                                         event,token[-12:],at,baseline)
                terminal_key=wallet.lower()+'|'+event
                terminal=state.get('skipped_source_events',{}).get(terminal_key)
                # A terminal SKIP suppresses retries of the same activity, but
                # must not suppress a genuinely new source BUY in that market.
                # Poll rows are individually deduplicated above by their full
                # activity payload. An indexer can reveal a real fill late,
                # with an on-chain timestamp earlier than the SKIP; the
                # arrival of a previously unseen row is the reliable signal.
                # Startup/history backfills remain excluded so old rows do not
                # reopen terminal skips after a restart.
                if terminal:
                    proof_key=wallet.lower()+'|'+event
                    self.bot.store.commit('ENTRY_SKIP_REOPEN',dict(
                        key=terminal_key,event_key=event,clear_activity_proof=proof_key))
                    runtime=getattr(self.bot,'runtime',None)
                    if runtime and hasattr(runtime,'info'):
                        runtime.info('ACTIVITY fresh source BUY reopened skipped market | %s | sourcePurchaseAt %.3f',
                                     event,at)
            old=pending.get(event,{})
            activity_ref=str(r.get('transactionHash') or r.get('transaction_hash') or
                             r.get('id') or key[:16])[:24]
            if r['side']=='SELL':
                try:sell_size=float(r.get('size'))
                except (TypeError,ValueError):sell_size=0.
                if math.isfinite(sell_size) and sell_size>0:
                    confirmed_sells.append(dict(event=event,conditionId=str(condition_id or ''),
                        asset=token,size=sell_size,timestamp=at,activityId=activity_ref,
                        dedupeId=key,
                        title=r.get('title') or r.get('question') or '',
                        slug=r.get('slug') or r.get('marketSlug') or ''))
            getattr(self.bot,'error_logger',lambda _:None)(
                f'ACTIVITY detected {wallet} | {event} | {r["side"]} | '
                f'id={activity_ref} | age {max(0,time.time()-at):.1f}s')
            tokens=dict(old.get('tokens',{}));token=str(r.get('token_id',''))
            if at>=tokens.get(token,{}).get('at',0):tokens[token]=dict(at=at,side=r['side'],activity_id=activity_ref)
            pending[event]=dict(at=max(at,old.get('at',0)),buy=r['side']=='BUY' or old.get('buy',False),tokens=tokens)
        for item in order_combo_activity(combo_rows):
            item_key=item['dedupe_key'];combo_seen[item_key]=item['timestamp']
            combo_pending[item_key]=item
            if item['side']=='BUY':
                self.bot.store.commit('SOURCE_PURCHASE_OBSERVED',dict(key=item_key,wallet=wallet,
                    event='combo:'+item['condition_id'],trader=next(
                        (n for n,w in self.bot.traders if w.lower()==wallet.lower()),wallet),
                    market=item['title'],condition=item['condition_id'],outcome='Combo',
                    tokens=item['size'],price=item['price'],sourcePurchaseAt=item['timestamp'],
                    transactionHash=item['transaction_hash'],activityId=item['activity_id'],combo=True))
            getattr(self.bot,'error_logger',lambda _:None)(
                f"ACTIVITY combo {wallet} | {item['condition_id']} | {item['position_id']} | "
                f"{item['side']} | id={item['activity_id'] or item['dedupe_key'][:12]} | "
                f"at={item['timestamp']:.3f}")
        if len(combo_seen)>50000:
            combo_seen=dict(sorted(combo_seen.items(),key=lambda entry:entry[1])[-40000:])
        field='history_cursor' if history else 'cursor'
        record[field]=max(record.get(field,0),end)
        record.update(seen={k:v for k,v in seen.items() if v>=time.time()-240},pending=pending,
                      combo_seen=combo_seen,combo_pending=combo_pending)
        self.save(wallet,record)
        fast_entries=collections.defaultdict(list)
        for identity,trades in fast_trades.items():
            event,condition,token=identity
            latest_at,latest_side=fast_last_side.get(identity,(0,''))
            if latest_side!='BUY':continue
            latest_sell=max((float(row['timestamp']) for row in trades if row.get('side')=='SELL'),default=0.)
            valid=[]
            for trade in trades:
                if trade.get('side')!='BUY' or float(trade['timestamp'])<latest_sell:continue
                try:size=float(trade.get('size'));price=float(trade.get('price'))
                except (TypeError,ValueError):continue
                if math.isfinite(size) and size>.05 and math.isfinite(price) and 0<price<=1:
                    valid.append((trade,size,price))
            if not valid:continue
            quantity=sum(item[1] for item in valid)
            average=sum(size*price for _,size,price in valid)/quantity
            sample=max(valid,key=lambda item:float(item[0]['timestamp']))[0]
            fast_entries[event].append(dict(conditionId=condition,asset=token,size=quantity,
                avgPrice=average,_activity_entry_price=average,
                title=sample.get('title') or sample.get('question') or '',
                question=sample.get('title') or sample.get('question') or '',
                outcome=sample.get('outcome') or '',slug=sample.get('slug') or sample.get('marketSlug') or '',
                proxyWallet=wallet,last_event_at=max(float(row['timestamp']) for row,_,_ in valid),
                _activity_last_buy_at=max(float(row['timestamp']) for row,_,_ in valid),
                _event_key=event,_event_market_group=event,_signal_event_match=True,
                _source_activity_only=True,_activity_buy_confirmed=True))
        entries=[]
        for event,positions in fast_entries.items():
            legs=[dict(condition=row['conditionId'],token=row['asset']) for row in positions]
            for row in positions:row['_event_legs']=legs
            entries.append((event,time.time(),positions))
        self.last_confirmed_sells=sorted(confirmed_sells,key=lambda row:row['timestamp'])
        return entries

    def service(self):
        bot=self.bot
        if self.busy or getattr(bot,'_following_sources',False) or getattr(bot,'_source_watch_suspended',False):return
        self.busy=True
        try:self._service()
        finally:self.busy=False
        self.update_last_market(time.time())

    def _combo_finish(self, wallet, item, status, reason='', *, order=None):
        """Durably record a combo decision before removing its source notice."""
        bot=self.bot
        if order is not None:
            bot.store.commit('LIVE_COMBO_ORDER',dict(order,status=status,reason=reason))
        text=reason or status.lower().replace('_',' ')
        bot.store.commit('COMBO_DECISION',dict(dedupe_key=item['dedupe_key'],key=item['key'],
            wallet=wallet,condition_id=item['condition_id'],position_id=item['position_id'],
            status=status,text=text))
        record=dict(bot.store.state['activity_cursors'][wallet])
        pending=dict(record.get('combo_pending',{}));pending.pop(item['dedupe_key'],None)
        record['combo_pending']=pending;self.save(wallet,record)

    def _service_combos(self, now, eligible):
        """Resolve source combo tracking and execute through official RFQ only."""
        bot=self.bot;state=bot.store.state
        for job,info in list(self.combo_jobs.items()):
            if not job.done():continue
            del self.combo_jobs[job]
            wallet,item=info
            try:
                row=job.result()
                if row is None:
                    if now-float(item.get('timestamp') or now)>120:
                        from .messages import pending_explanation
                        self._combo_finish(wallet,item,'SKIPPED_SOURCE_CLOSED',
                            pending_explanation('source_group_missing'))
                    else:self.combo_due[item['key']]=now+5
                    continue
                first=first_entry_timestamp(row)
                if first is None:
                    if now-float(item.get('timestamp') or now)>120:
                        from .messages import pending_explanation
                        self._combo_finish(wallet,item,'SKIPPED_SOURCE_CLOSED',
                            pending_explanation('source_group_missing'))
                    else:self.combo_due[item['key']]=now+5
                    continue
                record=state['activity_cursors'][wallet]
                # Eligibility belongs to this activity signal, not to the
                # combo token's first-ever entry. A source can add to a combo
                # that was already open before this bot started; that new BUY
                # must still be copied. Historical recovery remains excluded
                # by comparing the activity timestamp with the cursor start.
                decision=tracking_decision(float(item.get('timestamp') or first),record['started'])
                assigned=bot.c.get('assigned_trader',{})
                multiplier=assigned.get('multiplier')
                if multiplier is None:
                    self.combo_due[item['key']]=now+10
                    continue
                track=dict(key=item['key'],wallet=wallet,condition_id=item['condition_id'],
                    position_id=item['position_id'],first_entry_at=first,
                    tracking_started_at=record['started'],decision=decision,
                    outcome_index=row.get('outcome_index'),outcome=row.get('outcome_label') or item.get('outcome') or 'YES',
                    title=item.get('title') or row.get('title') or 'Combo position',
                    source_size=float(row.get('current_size') or 0),multiplier=float(multiplier),
                    legs=row.get('legs') or [],source_status=str(row.get('status') or '').upper(),
                    updated_at=now)
                bot.store.commit('COMBO_TRACK',track)
                self.combo_due.pop(item['key'],None)
            except Exception as exc:
                if now-float(item.get('timestamp') or now)>120:
                    from .messages import pending_explanation
                    self._combo_finish(wallet,item,'SKIPPED_SOURCE_UNAVAILABLE',
                        pending_explanation('market_category_unknown'))
                else:
                    self.combo_due[item['key']]=now+10
                    getattr(bot,'error_logger',lambda _:None)(
                        f'COMBO tracking lookup failed {wallet} | {type(exc).__name__}')

        # Never start the second trade for a combo while the first is unresolved.
        heads={}
        for wallet,name in eligible.items():
            record=state.get('activity_cursors',{}).get(wallet,{})
            items=order_combo_activity(list(record.get('combo_pending',{}).values()))
            for item in items:heads.setdefault(item['key'],(wallet,item,name))
        active_keys={info[1]['key'] for info in self.combo_jobs.values()}
        for key,(wallet,item,name) in heads.items():
            track=state.get('combo_tracking',{}).get(key)
            if item['side']=='SELL':
                # A source SELL removes the combo from its open-position poll
                # immediately. Use our already-confirmed combo inventory and
                # saved leg metadata to copy the exit; never wait for the
                # source's now-closed position to reappear in a poll.
                held=state.get('combo_positions',{}).get(key)
                if not held or held.get('status')!='open' or float(held.get('quantity') or 0)<=1e-8:
                    self._combo_finish(wallet,item,'IGNORED_UNTRACKED_SELL')
                    continue
                if not track:
                    assigned=bot.c.get('assigned_trader',{})
                    multiplier=assigned.get('multiplier')
                    if multiplier is None:
                        self.combo_due[key]=now+10
                        continue
                    track=dict(key=key,wallet=wallet,condition_id=item['condition_id'],
                        position_id=item['position_id'],first_entry_at=held.get('opened_at'),
                        tracking_started_at=state.get('activity_cursors',{}).get(wallet,{}).get('started',now),
                        decision='eligible',outcome_index=item.get('outcome_index'),
                        outcome=held.get('outcome') or item.get('outcome') or 'YES',
                        title=held.get('title') or item.get('title') or 'Combo position',
                        source_size=item.get('size') or 0,multiplier=float(multiplier),
                        legs=held.get('legs') or [],source_status='CLOSED',updated_at=now)
                    bot.store.commit('COMBO_TRACK',track)
                    self.combo_due.pop(key,None)
            if not track and key not in active_keys and now>=self.combo_due.get(key,0):
                # BUY still needs authoritative leg information for the RFQ
                # route. SELL is handled from the locally tracked inventory
                # above because its source is normally already absent.
                if item['side']=='SELL':
                    continue
                self.combo_jobs[self.pool.submit(fetch_combo_position,wallet,item['condition_id'],item['position_id'])]=(wallet,item)
                self.combo_due[key]=now+5
                continue
            if not track:continue
            if track.get('decision')=='preexisting':
                self._combo_finish(wallet,item,'SKIPPED_PREEXISTING',localized_reason('pre_tracking'))
                continue
            if track.get('decision')!='eligible':
                self._combo_finish(wallet,item,'REFUSED','Combo position tracking state is invalid')
                continue
            if item['side']=='BUY':
                # Combo entries always use the atomic RFQ route below. The
                # ordinary CLOB limit-entry setting intentionally does not
                # apply to a combo position.
                from .messages import pending_explanation
                if track.get('source_status') not in ('OPEN','ACTIVE') or float(track.get('source_size') or 0)<=0:
                    self._combo_finish(wallet,item,'SKIPPED_SOURCE_CLOSED',
                        pending_explanation('source_group_missing'))
                    continue
                filter_reason=combo_market_filter_reason(track,bot.c,wallet)
                if filter_reason:
                    self._combo_finish(wallet,item,'SKIPPED_FILTERED',pending_explanation(filter_reason))
                    continue
            if not hasattr(bot,'gateway'):
                self._combo_finish(wallet,item,'REFUSED','Combo execution is available only in live mode through official Polymarket RFQ')
                continue

            order=state.get('combo_orders',{}).get(item['dedupe_key'])
            if order and order.get('status') in ('FILLED','FAILED','REFUSED'):
                self._combo_finish(wallet,item,order['status'],order.get('reason',''),order=order)
                continue
            if order and order.get('status') in ('QUOTE_READY','ACCEPTING','EXECUTING'):
                quote=order.get('quote')
            else:
                order=dict(dedupe_key=item['dedupe_key'],key=key,wallet=wallet,
                    condition_id=item['condition_id'],position_id=item['position_id'],
                    side=item['side'],status='QUOTING',source_activity_id=item.get('activity_id'))
                bot.store.commit('LIVE_COMBO_ORDER',order)
                try:
                    bot.account()
                    available=bot.available_cash()
                    multiplier=track.get('multiplier')
                    if multiplier is None or not math.isfinite(float(multiplier)) or float(multiplier)<=0:
                        raise RuntimeError('Server copy coefficient is unavailable for combo RFQ')
                    execution_item=dict(item,multiplier=float(multiplier))
                    if item['side']=='SELL':
                        held=state.get('combo_positions',{}).get(key)
                        held_size=float(held.get('quantity') or 0) if held and held.get('status')=='open' else 0.
                        desired=item['size']*execution_item['multiplier']
                        if held_size<=1e-8:
                            raise RuntimeError('No locally tracked combo position is available to sell')
                        execution_item['size']=min(desired,held_size)
                    quote=self.combo_executor.request_quote(track,execution_item,available_cash=available)
                    order.update(status='QUOTE_READY',quote=quote)
                    bot.store.commit('LIVE_COMBO_ORDER',order)
                except Exception as exc:
                    reason=(str(exc) if isinstance(exc,RuntimeError) else
                            'Official combo RFQ quote failed ('+type(exc).__name__+')')
                    self._combo_finish(wallet,item,'REFUSED',reason,order=order)
                    continue
            if not quote:
                self.combo_due[key]=now+5;continue
            try:
                order.update(status='ACCEPTING')
                bot.store.commit('LIVE_COMBO_ORDER',order)
                result=self.combo_executor.accept_and_wait(quote)
                if result.get('status')!='FILLED':
                    reason='Official combo RFQ ended with '+str(result.get('status') or 'unknown')
                    self._combo_finish(wallet,item,'FAILED',reason,order=order)
                    continue
                if item['side']=='BUY':
                    quantity=float(quote['taker_amount']);cash_amount=float(quote['maker_amount'])
                    gross_amount=cash_amount;fee_amount=0.
                else:
                    quantity=float(quote['maker_amount']);cash_amount=float(quote['net_receive'] or 0)
                    gross_amount=float(quote.get('taker_amount') or cash_amount)
                    fee_amount=max(0.,gross_amount-cash_amount)
                if quantity<=0 or cash_amount<0:
                    raise ValueError('Official RFQ fill returned invalid amounts')
                order.update(status='FILLED',tx_hash=result.get('tx_hash'))
                bot.store.commit('LIVE_COMBO_ORDER',order)
                bot.store.commit('LIVE_COMBO_FILL',dict(dedupe_key=item['dedupe_key'],key=key,
                    side=item['side'],condition_id=item['condition_id'],position_id=item['position_id'],
                    quantity=quantity,cash_amount=cash_amount,gross_amount=gross_amount,
                    fee_amount=fee_amount,source_wallet=wallet,source_name=name,
                    title=track.get('title'),outcome=track.get('outcome'),legs=track.get('legs'),
                    tx_hash=result.get('tx_hash')))
                self._combo_finish(wallet,item,'FILLED','',order=order)
            except Exception as exc:
                # Once acceptance may have reached the exchange, retain the
                # exact quote and pending notice for an idempotent status retry.
                order.update(status='EXECUTING',last_error=type(exc).__name__)
                bot.store.commit('LIVE_COMBO_ORDER',order)
                self.combo_due[key]=now+5
                getattr(bot,'error_logger',lambda _:None)(
                    f'COMBO execution unresolved {key} | {type(exc).__name__}')

    def _service(self):
        bot=self.bot;now=time.time();names={w.lower():n for n,w in bot.traders}
        owners={p.get('event_source') or n for p in bot.store.opened() for n in p.get('sources',[])}
        eligible={w:n for w,n in names.items() if n in owners or bot.source_entry_allowed(n)}
        for job,info in list(self.jobs.items()):
            if not job.done():continue
            del self.jobs[job];kind,wallet,event,end=info
            retry_audit=False
            phase='read completed request'
            audit_rows=[]
            try:
                result=job.result()
                if kind in ('poll','history','recovery'):
                    self.ingest(wallet,result,end,history=kind!='poll')
                    if kind=='poll':
                        # A confirmed source SELL is actionable on its own.
                        # Route it directly; event replay remains a later
                        # reconciliation path and cannot delay this attempt.
                        source_name=names.get(str(wallet).lower())
                        for sale in getattr(self,'last_confirmed_sells',[]):
                            try:bot.follow_confirmed_source_sell(source_name,sale)
                            except Exception as exc:
                                getattr(bot,'error_logger',lambda _:None)(
                                    f'ACTIVITY direct sell failed {wallet} | '
                                    f'{sale.get("activityId") or "unknown"} | '
                                    f'{type(exc).__name__}: {str(exc)[:160]}')
                    if kind=='recovery':self.recovered_wallets.add(wallet)
                elif kind=='event_snapshot':
                    phase='apply confirmed event activity'
                    at,proof_at,rows=result
                    notice=bot.store.state['activity_cursors'][wallet].get('pending',{}).get(event,{})
                    # Activity history can index a confirmed fill a few seconds
                    # after the poll feed. Retry only that event replay; never
                    # wait on the trader's wallet-wide positions endpoint.
                    if proof_at is None or float(proof_at)<float(notice.get('at') or 0)-1.0:
                        retry_audit=True
                        self.due[(kind,wallet,event)]=time.time()+3
                        continue
                    rows=mark_notice_buys(rows,notice)
                    if bot.c.get('copy_both_outcomes'):rows=bot.api.normalize(rows)
                    bot.trader_source_snapshots=getattr(bot,'trader_source_snapshots',{})
                    bot.trader_source_snapshots[wallet]=(at,rows)
                    counts=collections.Counter();errors=[]
                    event_keys={event}
                    owned={p['condition'] for p in bot.store.opened()
                           if p.get('event_key')==event and
                           names[wallet] in ([p['event_source']] if p.get('event_source') else p.get('sources',[]))}
                    has_buy_activity,confirmed_sell_tokens=activity_copy_authority(notice)
                    if owned and not has_buy_activity:
                        # This is an event-scoped read, not a complete owner
                        # snapshot. After a BUY, a lagging/empty result must
                        # not be interpreted by _follow_sources as a full exit.
                        bot._confirmed_activity_tokens=confirmed_sell_tokens
                        try:
                            bot._follow_sources([(names[wallet],rows)],{},counts,errors,
                                only_conditions=owned,snapshot_at=at,event_keys=event_keys)
                        finally:bot._confirmed_activity_tokens=set()
                        groups,_=bot.entry_groups([(names[wallet],rows)])
                        from .events import service_event_intents
                        service_event_intents(bot,[(names[wallet],rows)],groups,counts,errors,
                                              snapshot_at=at,event_keys=event_keys)
                    elif rows and getattr(bot,'signal_watch',None):
                        source_name=names.get(wallet)
                        fresh_unheld_buy=any(p.get('_activity_buy_confirmed') and
                            not any(local.get('condition')==(p.get('conditionId') or p.get('condition_id'))
                                     and local.get('token')==str(p.get('asset') or p.get('token_id') or '')
                                     and local.get('status')=='open' for local in bot.store.opened())
                            for p in rows)
                        if owned and has_buy_activity and not fresh_unheld_buy:
                            # The event trade history is complete for this
                            # event. Use it to execute an additional source BUY
                            # without letting its BUY notification authorize
                            # any source-exit reconciliation.
                            groups,_=bot.entry_groups([(source_name,rows)])
                            from .events import service_event_intents
                            service_event_intents(bot,[(source_name,rows)],groups,counts,errors,
                                                  snapshot_at=at,event_keys=event_keys)
                        else:
                            # A confirmed BUY into a token with no local open
                            # lot is a fresh full-position entry, even when a
                            # sibling token keeps the event active.
                            bot.signal_watch.consume((wallet,event),source_name,at,rows)
                    for error in errors:getattr(bot,'error_logger',lambda _:None)(error)
                elif kind=='snapshot':
                    phase='apply owner snapshot'
                    at,rows=result
                    if time.time()-at>60:raise ValueError('Activity snapshot expired')
                    pending=bot.store.state['activity_cursors'][wallet].get('pending',{})
                    owned_positions=tracked_source_rows(bot,names[wallet])
                    owned_tokens={str(p.get('token') or ''):p for p in owned_positions}
                    for key,notice in pending.items():
                        # A copied BUY remains an exit guard until the complete
                        # owner snapshot actually contains that token at or
                        # after the confirmed trade. Match by token as well as
                        # event key: event and market slugs can differ across
                        # Polymarket activity and positions endpoints.
                        for token,trade in notice.get('tokens',{}).items():
                            if str(trade.get('side') or '').upper()!='BUY':continue
                            owned=owned_tokens.get(str(token))
                            if owned is None:continue
                            position=next((p for p in rows if str(p['asset'])==token),None)
                            try:position_event_at=float((position or {}).get('last_event_at') or 0)
                            except (TypeError,ValueError):position_event_at=0.
                            if position is None or position_event_at<float(trade.get('at') or 0):
                                raise ActivitySnapshotNotReady(owned.get('event_key') or key,token,trade['at'],
                                    position_event_at,
                                    'positions API has not indexed the activity trade')
                    if bot.c.get('copy_both_outcomes'):rows=bot.api.normalize(rows)
                    bot.trader_source_snapshots=getattr(bot,'trader_source_snapshots',{})
                    bot.trader_source_snapshots[wallet]=(at,rows)
                    # Complete owner snapshot: siblings and exits are all present.
                    counts=collections.Counter();errors=[]
                    _,bot._confirmed_activity_tokens=activity_copy_authority(pending.values())
                    try:bot.source_watch._ready_owner(names[wallet],at,rows,counts,errors)
                    finally:bot._confirmed_activity_tokens=set()
                    for error in errors:getattr(bot,'error_logger',lambda _:None)(error)
                    for lag_key in list(self.snapshot_lag_retries):
                        if lag_key[0]==wallet:self.snapshot_lag_retries.pop(lag_key,None)
                    for lag_key in list(self.snapshot_lag_logs):
                        if lag_key[0]==wallet:self.snapshot_lag_logs.pop(lag_key,None)
                else:
                    phase='apply audited entry snapshot'
                    at,first,rows=result
                    audit_rows=rows if isinstance(rows,list) else []
                    if first is not None:
                        bot.store.commit('ACTIVITY_PROOF',dict(key=wallet+'|'+event,first=first))
                        if bot.c.get('copy_both_outcomes'):rows=bot.api.normalize(rows)
                        bot.signal_watch.consume((wallet,event),names.get(wallet),at,rows)
                    else:
                        # A poll notification can arrive before the event
                        # history endpoint exposes the same trade. Keep the
                        # signal and retry until the BUY appears in event history.
                        retry_audit=True
                        self.due[(kind,wallet,event)]=time.time()+5
                        getattr(bot,'error_logger',lambda _:None)(f'ACTIVITY audit waiting {wallet} | {event} | fresh BUY not yet confirmed by event history')
                if kind not in ('poll','history','recovery'):
                    record=dict(bot.store.state['activity_cursors'][wallet]);pending=dict(record.get('pending',{}))
                    for key,value in list(pending.items()):
                        if retry_audit or value['at']>end:continue
                        if kind=='snapshot':
                            open_owned=tracked_source_rows(bot,names[wallet])
                            observed_tokens={str(p.get('token') or '') for p in open_owned}
                            if pending_buy_tokens(value)&observed_tokens:
                                pending.pop(key);continue
                            if any(p.get('event_key')==key for p in open_owned):
                                pending.pop(key)
                        elif kind=='event_snapshot':
                            observed_tokens={str(p.get('token') or '')
                                for p in tracked_source_rows(bot,names[wallet])}
                            if pending_buy_tokens(value)&observed_tokens:continue
                            if key==event:pending.pop(key)
                        elif (key==event and
                              not (pending_buy_tokens(value)&{
                                  str(p.get('token') or '')
                                  for p in tracked_source_rows(bot,names[wallet])})):
                            pending.pop(key)
                    record['pending']=pending;self.save(wallet,record)
            except Exception as exc:
                from .requests import LocalBudgetBusy
                from .copy import is_rate_limited
                if (kind=='snapshot' and isinstance(exc,ValueError) and
                        str(exc)=='Activity snapshot expired'):
                    # The source-position request completed too late to be
                    # authoritative. Do not surface this expected stale-read
                    # condition as an error; quietly fetch a fresh snapshot.
                    # Keep the pending activity notice so the next snapshot
                    # can still reconcile the trader's open position.
                    self.due[(kind,wallet,event)]=time.time()+5
                    continue
                if isinstance(exc,ActivitySnapshotNotReady):
                    # Polymarket's activity and positions endpoints can become
                    # consistent at different times. Keep the pending notice,
                    # do not apply a stale owner snapshot, and retry with
                    # bounded backoff instead of counting normal API lag as a
                    # bot error on every cycle.
                    lag_key=(wallet,exc.event,exc.token)
                    lag=self.snapshot_lag_retries.setdefault(lag_key,{'first':now,'attempts':0})
                    lag['attempts']+=1
                    base=max(5.,float(bot.c.get('activity_poll_seconds',5) or 5))
                    delay=min(60.,base*(2**min(lag['attempts'],4)))
                    self.due[(kind,wallet,event)]=now+delay
                    last_log=self.snapshot_lag_logs.get(lag_key,0.)
                    if not last_log or now-last_log>=60:
                        snapshot_time=(f'{exc.snapshot_at:.3f}' if exc.snapshot_at>0 else 'missing')
                        runtime=getattr(bot,'runtime',None)
                        if runtime and hasattr(runtime,'info'):
                            runtime.info('ACTIVITY snapshot waiting | %s | %s | token %s | '
                                'trade_at %.3f > position_last_event_at %s | retry in %ss',
                                exc.event,exc.reason,exc.token,exc.trade_at,snapshot_time,int(delay))
                        self.snapshot_lag_logs[lag_key]=now
                    continue
                transient_contention=(isinstance(exc,LocalBudgetBusy) or is_rate_limited(exc) or (
                        isinstance(exc,sqlite3.OperationalError) and
                        any(word in str(exc).lower() for word in ('locked','busy'))))
                if transient_contention:
                    # Polls overlap the last 120 seconds, so deferring one read
                    # cannot lose a trade. Avoid turning temporary rate limits
                    # and shared-queue backpressure into repeated red errors.
                    delay=max(15. if is_rate_limited(exc) else 10.,
                              float(bot.c.get('activity_poll_seconds',5)))
                    self.due[(kind,wallet,event)]=now+delay
                    continue
                from .copy import temporary_network_error
                if temporary_network_error(exc):
                    # Connectivity failures should use the shared transient
                    # NETWORK indicator, not a red audit traceback/context.
                    # Keep the task queued so the same audit retries shortly.
                    self.due[(kind,wallet,event)]=now+10
                    report_activity_error(bot,'NETWORK: Temporary connection error')
                    continue
                self.due[(kind,wallet,event)]=now+10
                report_activity_error(bot,
                    f'ACTIVITY {kind} [{phase}] {wallet}: {type(exc).__name__}: {str(exc)[:180]}')
                if phase=='apply audited entry snapshot':
                    import traceback
                    import json
                    row_details=[dict(condition=p.get('conditionId') or p.get('condition_id'),
                        token=str(p.get('asset') or p.get('token_id') or ''),size=p.get('size'),
                        avgPrice=p.get('avgPrice'),eventKey=p.get('_event_key'))
                        for p in audit_rows if isinstance(p,dict)][:40]
                    report_activity_error(bot,'ACTIVITY audit context | '
                        +json.dumps(dict(event=event,positions=row_details),sort_keys=True,
                            separators=(',',':'),default=str)[:5000])
                    report_activity_error(bot,'ACTIVITY audit traceback:\n'+traceback.format_exc())
                elif isinstance(exc,AttributeError) and "object has no attribute 'get'" in str(exc):
                    import traceback
                    getattr(bot,'error_logger',lambda _:None)(
                        'ACTIVITY traceback:\n'+traceback.format_exc())
        cursors=bot.store.state.setdefault('activity_cursors',{})
        # Separate quotas keep slow owner snapshots/audits from consuming all
        # poll workers. Oldest scheduling time wins, independent of ownership.
        def count(kind):return sum(i[0]==kind for i in self.jobs.values())
        for wallet,name in eligible.items():
            if wallet not in cursors:
                self.save(wallet,dict(started=now,cursor=now,pending={},seen={}))
        for wallet,name in sorted(eligible.items(),key=lambda x:self.due.get(('poll',x[0],None),0)):
            if count('poll')>=6:break
            if any(i[0]=='poll' and i[1]==wallet for i in self.jobs.values()):continue
            if now<self.due.get(('poll',wallet,None),0):continue
            record=cursors[wallet]
            if 'history_cursor' not in record:
                record=dict(record,history_cursor=record['cursor']);self.save(wallet,record)
            end=now
            self.jobs[self.pool.submit(self.fetch,wallet,max(record['started'],now-120),end)]=('poll',wallet,None,end)
            self.due[('poll',wallet,None)]=now+bot.c.get('activity_poll_seconds',5)
        candidates=[]
        for wallet,name in eligible.items():
            record=cursors[wallet]
            for event,notice in list(record.get('pending',{}).items()):
                terminal_key=wallet.lower()+'|'+event
                if terminal_key in bot.store.state.get('skipped_source_events',{}):
                    # SignalWatch owns the terminal decision. Remove its
                    # activity proof too, so an old BUY cannot be audited and
                    # announced again while it remains inside the age window.
                    record=dict(record,pending={k:v for k,v in record.get('pending',{}).items()
                                                if k!=event})
                    self.save(wallet,record)
                    cursors[wallet]=record
                    continue
                held=any(p.get('event_key')==event and name in ([p['event_source']] if p.get('event_source') else p.get('sources',[])) for p in bot.store.opened())
                submitted=any(not order.get('done') and order.get('side')=='BUY'
                    and order.get('row',{}).get('event_key')==event
                    and name in order.get('row',{}).get('sources',[])
                    for order in bot.store.state.get('live_orders',{}).values())
                if submitted and not held:continue
                # Replay the confirmed trades for this event. A wallet-wide
                # positions snapshot is slower and can lag the very BUY/SELL
                # that already arrived through the activity feed.
                kind='event_snapshot' if held else 'audit';jobevent=event
                if not held and not notice['buy']:
                    getattr(bot,'error_logger',lambda _:None)(f'ACTIVITY entry rejected {wallet} | {event} | no BUY activity')
                    record=dict(record,pending={k:v for k,v in record.get('pending',{}).items() if k!=event})
                    self.save(wallet,record);continue
                if not held and not bot.source_entry_allowed(name):continue
                candidates.append((self.due.get((kind,wallet,jobevent),0),kind,wallet,jobevent,notice['at']))
        for due,kind,wallet,event,at in sorted(candidates):
            if count(kind)>={'snapshot':1,'event_snapshot':2,'audit':2}[kind]:continue
            if now<due or any(i[0]==kind and i[1]==wallet and i[2]==event for i in self.jobs.values()):continue
            record=cursors[wallet]
            kwargs={}
            if kind=='snapshot':job=self.pool.submit(self.snapshot,wallet)
            elif kind=='event_snapshot':job=self.pool.submit(self.audit_event,wallet,event,record['started'],**kwargs)
            else:job=self.pool.submit(self.audit,wallet,event,record['started'],**kwargs)
            end=max(v['at'] for v in record['pending'].values()) if kind=='snapshot' else at
            self.jobs[job]=(kind,wallet,event,end)
            self.due[(kind,wallet,event)]=now+5

        # The live poll overlaps by two minutes and is the sole source of new
        # entry signals. Do not walk historical pages after startup: that
        # resurrects resolved markets and produces false “market unavailable”
        # skips for old source trades.
        self._service_combos(now,eligible)
