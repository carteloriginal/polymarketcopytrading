"""Read-only targeted source polling; all state changes stay on the trading thread."""
import collections
import time
from concurrent.futures import ThreadPoolExecutor
from .api import PublicAPI
from .requests import LocalBudgetBusy
from .copy import one_sided, rotation_reservations


def fetch_source(wallet, conditions):
    api=PublicAPI();started=time.time()
    try:return started,api.positions(wallet,conditions=conditions)
    finally:api.session.close()


class SourceWatch:
    def __init__(self,bot,interval=120,fetch=fetch_source,executor=None):
        self.bot=bot;self.interval=interval;self.fetch=fetch
        self.pool=executor or ThreadPoolExecutor(max_workers=6,thread_name_prefix='copy-source-watch')
        self.jobs={};self.next_at=0;self.results={};self.applied=set();self.observed={}
        self.targets={};self.failures=set();self.busy=False
        self.processed_owners=set()

    def close(self, wait=False):
        self.pool.shutdown(wait=wait,cancel_futures=True)

    def service(self):
        bot=self.bot
        if self.busy or getattr(bot,'_following_sources',False) or getattr(bot,'_source_watch_suspended',False) or not bot.c.get('follow_source_changes'):return
        self.busy=True
        try:self._service()
        finally:self.busy=False

    def _service(self):
        bot=self.bot;now=time.time()
        if 'errors' not in bot.last:bot.last['errors']=bot.new_errors()
        errors=bot.last['errors']
        counts=bot.last.setdefault('counts',collections.Counter())
        if not isinstance(counts,collections.Counter):
            counts=collections.Counter(counts);bot.last['counts']=counts
        for job,name in list(self.jobs.items()):
            if not job.done():continue
            del self.jobs[job]
            try:
                at,rows=job.result()
                if bot.c.get('copy_both_outcomes'):rows=bot.api.normalize(rows)
                if now-at>180:raise ValueError('Targeted source snapshot expired')
                if not self._confirm_pending_buys(name,at,rows):
                    # An owner snapshot taken before a confirmed BUY is
                    # indexed is incomplete for exits. Retry it without
                    # allowing the missing token to look like a source SELL.
                    self.failures.add(name)
                    self.next_at=now+5
                    continue
                self.results[name]=(at,rows)
                # Retain the latest complete targeted read between polling rounds.
                # Trader sizing must never fetch a full portfolio on the main loop.
                if now-at<=180:
                    import copy
                    wallet=dict(bot.traders).get(name,'').lower()
                    if wallet:
                        if not hasattr(bot,'trader_source_snapshots'):bot.trader_source_snapshots={}
                        bot.trader_source_snapshots[wallet]=(at,copy.deepcopy(rows))
            except LocalBudgetBusy:
                # An incomplete read must never authorize exits or additions.
                # Retry the round promptly without presenting backpressure as
                # an exchange/trading error. Metrics retain the deferral.
                self.failures.add(name)
                self.next_at=min(self.next_at,now+2)
                counts['request_budget_deferred']+=1
            except Exception as exc:
                self.failures.add(name)
                errors.append(f'source watch {name}: {exc}')
        if bot.c.get('copy_both_outcomes'):
            for name,(stamp,rows) in list(self.results.items()):
                if name in self.processed_owners:continue
                self.processed_owners.add(name)
                if now-stamp>180:continue
                self._ready_owner(name,stamp,rows,counts,errors)
        # Process exits as soon as this position's own sources have replied.
        # Other traders cannot authorize holding a source position that exited.
        for cid,identity in self.targets.items():
            if cid in self.applied:continue
            p=bot.store.state['positions'].get(cid,{})
            if (p.get('token'),p.get('opened_at'))!=identity:
                self.applied.add(cid);continue
            names=[p['event_source']] if p.get('event_source') else p.get('sources',[])
            if not names:continue
            if any(n in self.failures for n in names):
                bot.store.state.setdefault('source_exit_observations',{}).pop(cid,None)
                self.applied.add(cid);continue
            if not all(n in self.results for n in names):continue
            stamp=min(self.results[n][0] for n in names)
            bot.follow_sources([(n,self.results[n][1]) for n in names],{},counts,errors,
                               only_conditions={cid},snapshot_at=stamp)
            self.applied.add(cid)
        if self.targets and not self.jobs and bot.c.get('copy_both_outcomes'):
            self.targets={};bot.store.save()
        if self.targets and not self.jobs:
            fresh=all(now-at<=180 for at,_ in self.results.values())
            expected=getattr(self,'expected_names',{n for n,_ in bot.traders})
            if not self.failures and fresh and set(self.results)==expected:
                holdings=[(n,self.results[n][1]) for n in expected]
                if bot.c.get('copy_both_outcomes'):
                    from .events import recover_event_scales,reconcile_event_owners
                    recover_event_scales(bot,holdings,counts)
                    reconcile_event_owners(bot,holdings,counts,errors)
                groups,_=bot.entry_groups(holdings);ready={}
                stamp=min((r[0] for r in self.results.values()),default=now)
                for cid,ps in groups.items():
                    for p in ps:
                        ready.setdefault(cid,[]).append(p)
                if bot.c.get('copy_both_outcomes'):
                    from .events import service_event_intents
                    service_event_intents(bot,holdings,ready,counts,errors,snapshot_at=stamp)
                # Per-market freshness must not refresh unrelated pending orders.
                fast=getattr(bot,'fast_source_groups',{})
                for cid in self.targets:fast[cid]=(stamp,ready.get(cid,[]))
                bot.fast_source_groups=fast
                bot.follow_additions(holdings,ready,counts,errors,only_conditions=set(self.targets),snapshot_at=stamp)
                sold={cid for cid,identity in self.targets.items() if bot.store.state['positions'].get(cid,{}).get('status')=='sold' and
                      (bot.store.state['positions'][cid].get('token'),bot.store.state['positions'][cid].get('opened_at'))==identity}
                bot.follow_sources(holdings,ready,counts,errors,only_conditions=sold,snapshot_at=stamp)
            else:self.observed={}
            self.targets={};bot.store.save()
        if self.jobs or now<self.next_at:return
        self.next_at=now+self.interval
        positions={p['condition']:p for p in bot.store.opened()}
        for cid in rotation_reservations(bot.store.state,now):positions[cid]=bot.store.state['positions'][cid]
        if not positions:return
        self.targets={cid:(p['token'],p.get('opened_at')) for cid,p in positions.items()}
        self.results={};self.failures=set();self.applied=set();self.processed_owners=set()
        owners={n for p in positions.values() for n in ([p['event_source']] if p.get('event_source') else p.get('sources',[]))}
        self.expected_names=owners if bot.c.get('copy_both_outcomes') else {n for n,_ in bot.traders}
        for name,wallet in sorted(bot.traders,key=lambda x:x[0] not in owners):
            if name not in self.expected_names:continue
            from .identity import market_condition
            targets={cid for cid,p in positions.items() if name in ([p['event_source']] if p.get('event_source') else p.get('sources',[]))} if bot.c.get('copy_both_outcomes') else set(self.targets)
            self.jobs[self.pool.submit(self.fetch,wallet,sorted({market_condition(c) for c in targets}))]=name

    def _confirm_pending_buys(self,name,stamp,rows):
        bot=self.bot;wallet=str(dict(bot.traders).get(name,'')).lower()
        cursors=bot.store.state.get('activity_cursors',{})
        record=cursors.get(wallet)
        if not record:return True
        from .activity_watch import pending_buy_tokens,tracked_source_rows
        tracked={str(row.get('token') or '') for row in tracked_source_rows(bot,name)}
        if not tracked:return True
        by_token={str(row.get('asset') or row.get('token_id') or ''):row for row in rows}
        pending=dict(record.get('pending',{}));changed=False
        for event,notice in list(pending.items()):
            buy_tokens=pending_buy_tokens(notice)&tracked
            for token in buy_tokens:
                trade=notice.get('tokens',{}).get(token,{})
                try:trade_at=float(trade.get('at') or 0.)
                except (TypeError,ValueError):trade_at=0.
                position=by_token.get(token)
                try:position_at=float((position or {}).get('last_event_at') or 0.)
                except (TypeError,ValueError):position_at=0.
                if (stamp+1e-6<trade_at or position is None
                        or position_at+1e-6<trade_at):return False
                notice=dict(notice);tokens=dict(notice.get('tokens',{}));tokens.pop(token,None)
                notice['tokens']=tokens
                notice['buy']=any(str(item.get('side') or '').upper()=='BUY'
                                  for item in tokens.values() if isinstance(item,dict))
                if tokens:pending[event]=notice
                else:pending.pop(event,None)
                changed=True
        if changed:
            updated=dict(record,pending=pending)
            activity=getattr(bot,'activity_watch',None)
            if activity and hasattr(activity,'save'):activity.save(wallet,updated)
            else:bot.store.commit('ACTIVITY_CURSOR',dict(wallet=wallet,record=updated))
        return True

    def _ready_owner(self,name,stamp,rows,counts,errors):
        bot=self.bot;holdings=[(name,rows)]
        from .events import recover_event_scales,reconcile_event_owners,service_event_intents
        recover_event_scales(bot,holdings,counts)
        reconcile_event_owners(bot,holdings,counts,errors)
        groups,_=bot.entry_groups(holdings);ready={}
        for cid,ps in groups.items():
            for p in ps:
                ready.setdefault(cid,[]).append(p)
        owned={p['condition'] for p in bot.store.opened() if name in ([p['event_source']] if p.get('event_source') else p.get('sources',[]))}
        # Process excess inventory before spending cash on deficits. Do not count
        # the same snapshot twice in the general per-position exit loop.
        bot._follow_sources(holdings,{},counts,errors,only_conditions=owned,snapshot_at=stamp)
        self.applied.update(owned)
        service_event_intents(bot,holdings,ready,counts,errors,snapshot_at=stamp)
        fast=getattr(bot,'fast_source_groups',{})
        for cid in owned:fast[cid]=(stamp,ready.get(cid,[]))
        bot.fast_source_groups=fast
        bot.follow_additions(holdings,ready,counts,errors,only_conditions=owned,snapshot_at=stamp)
