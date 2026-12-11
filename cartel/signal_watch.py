"""Poll fresh-entry proofs without waiting for account reconciliation."""
import collections
import json
import math
import re
import time
from concurrent.futures import ThreadPoolExecutor
from .api import MarketUnavailable
from .i18n import localize


def _readable_market_title(value):
    value=' '.join(str(value or '').split())
    if not value or value.lower().startswith(('basket:','market:')):return False
    return not bool(re.fullmatch(r'(?:0x)?[0-9a-fA-F]{24,}|[0-9]{24,}',value))


_DEFER_LABELS={
    'event_cash_reserve':'свободные деньги ниже резерва для нового рынка',
    'event_balance':'не хватает свободного баланса на корзину',
    'cash_waiting':'недостаточно свободного баланса',
    'event_budget_limit':'превышен лимит бюджета события',
    'event_entry_not_allowed':'вход запрещён текущими правилами источника',
    'event_market_filter_disabled':'тематика рынка отключена в настройках инстанса',
    'event_market_category_unknown':'не удалось надёжно определить тематику рынка',
    'event_market_category_catalog_unavailable':'не удалось получить список категорий рынка',
    'event_coverage_unavailable':'не удалось подтвердить покрытие всех позиций корзины',
    'event_coverage_waiting':'проверка покрытия корзины ожидает данных',
    'event_identity_waiting':'не удалось однозначно сопоставить рынок с событием',
    'event_ratio_mismatch':'рассчитанные пропорции корзины не прошли проверку',
    'event_minimum':'объём одной или нескольких позиций ниже минимума ордера',
    'event_unavailable':'рынок временно недоступен',
    'event_not_open':'рынок закрыт или не принимает ордера',
    'event_spread':'спред выше допустимого',
    'event_incomplete':'не удалось собрать полную корзину рынка',
    'event_conflict':'обнаружен конфликт позиций/рынков',
    'event_awaiting_execution':'предыдущий ордер еще активен',
    'event_retry_backoff':'ожидается повтор после неисполненного ордера',
    'event_merge_pending':'ожидается завершение merge',
    'event_basket_pending':'предыдущая операция корзины ещё не завершена',
    'event_manual_exit':'для рынка установлен ручной выход',
    'event_account_wait':'ожидается сверка баланса/аккаунта',
    'event_rebalance_tolerance':'разница объёмов меньше порога ребалансировки',
    'event_external_order':'обнаружен внешний открытый ордер',
    'event_foreign_inventory':'обнаружен неучтённый остаток токенов',
    'event_empty_book':'нет предложений в книге ордеров',
    'event_insufficient_ask_depth':'недостаточно объёма продавцов',
    'event_source_changed':'объёмы или цена изменились при проверке — пересчёт',
    'event_recheck_changed':'условия входа изменились',
    'event_copy_target_unavailable':'не удалось определить размер копирования',
    'event_owner_exit_waiting':'обнаружен неучтённый остаток токенов',
    'event_trader_scale_waiting':'не удалось определить размер позиции трейдера',
    'limit_price_unavailable':'нет подходящей цены для лимитного ордера',
    'event_crossed_book':'стакан пересёкся; безопасную цену определить нельзя',
    'event_entry_price_distance':'цена ушла дальше допустимого отклонения',
    'event_balance_below_minimum':'доступного баланса недостаточно для минимального ордера',
    'event_no_executable_leg':'ни одна позиция корзины сейчас не исполнима',
    'stale_book':'стакан устарел',
    'unavailable':'данные рынка недоступны',
    'event_started':'ордерная корзина запущена',
    'event_deferred':'исполнитель отложил вход',
}

_FILTER_LABELS={
    'market_filter_disabled':'тематика рынка отключена в настройках инстанса',
    'market_category_unknown':'не удалось надёжно определить тематику рынка; сделка пропущена',
    'category_filtered':'категория выключена в конфиге',
    'empty_book':'нет предложений в книге ордеров',
    'crossed_book':'некорректный пересекающийся стакан',
    'spread':'спред выше лимита',
    'stale_book':'стакан устарел',
    'unavailable':'данные рынка недоступны',
    'outside_horizon':'рынок за пределами временного горизонта',
    'insufficient_ask_depth':'недостаточно объёма продавцов',
    'event_incomplete':'не удалось собрать все позиции рынка',
    'source_positions_blocked':'позиции трейдера не удалось сопоставить с рынками',
    'token_mismatch':'не удалось сопоставить токен позиции',
    'old_entry_filtered':'сделка слишком старая для входа',
    'event_minimum':'объём меньше минимального ордера',
    'event_rounding':'недостаточно объёма продавцов',
    'insufficient_ask_depth':'недостаточно объёма продавцов',
    'empty_book':'нет предложений в книге ордеров',
}

_SHORT_SKIP_REASONS={
    'empty_book':'no sell offers in the order book',
    'insufficient_ask_depth':'not enough sell volume',
    'event_insufficient_ask_depth':'not enough sell volume',
    'spread':'Bid–ask spread is above the allowed limit',
    'crossed_book':'Order book is inconsistent',
    'stale_book':'Order book is stale',
    'unavailable':'Market data is unavailable',
    'event_incomplete':'Could not verify the complete market basket',
    'event_ratio_mismatch':'Market basket proportions do not match',
    'event_balance':'Not enough available balance for the full basket',
    'event_cash_reserve':'Available balance is below the required reserve',
    'event_minimum':'Order is below the exchange minimum',
    'source_snapshot_no_event_positions':'Trader position is not confirmed in the latest snapshot',
    'source_positions_blocked':'Trader position could not be matched safely to a market',
    'stale_entry_price_drop':'цена слишком низкая',
    'entry_deferred':'Executor deferred entry',
    'event_deferred':'Executor deferred entry',
    'event_awaiting_execution':'previous order is still active',
}


def _source_entry_price(positions):
    weighted=[]
    for position in positions or []:
        try:
            size=float(position.get('size') or 0)
            price=float(position.get('avgPrice',position.get('avg_price')) or 0)
        except (TypeError,ValueError):
            continue
        if size>0 and 0<price<=1:weighted.append((size,price))
    total=sum(size for size,_ in weighted)
    return sum(size*price for size,price in weighted)/total if total else None


def _defer_summary(counts):
    """Render every blocker returned by the basket executor, not an arbitrary first key."""
    blockers=[(str(key),int(value)) for key,value in counts.items()
              if int(value)>0 and key not in ('event_started',)]
    if not blockers:
        blockers=[('event_deferred',1)]
    blockers.sort(key=lambda item:(item[0]=='event_deferred',item[0]))
    # Codes and counts are retained in structured diagnostics, not user logs.
    details=[localize(_DEFER_LABELS.get(key,'условия входа изменились')) for key,_ in blockers]
    return blockers[0][0], '; '.join(details), blockers


def source_composition(rows,event):
    selected=[]
    for p in rows:
        if p.get('_event_key')!=event:continue
        raw_size=p.get('size')
        if raw_size is None:
            raise ValueError('Source position has null size while comparing event composition '
                f"(condition={p.get('conditionId') or p.get('condition_id') or 'unknown'}, "
                f"token={p.get('asset') or p.get('token_id') or 'unknown'})")
        size=float(raw_size)
        if size>.05:selected.append((str(p['asset']),size))
    return sorted(selected)


def fetch_signal(wallet,event,started=0):
    """Refresh a source signal from trade activity, never a positions snapshot."""
    from .activity_watch import audit_entry
    at,first,rows=audit_entry(wallet,event,started)
    # Use the confirmed source BUY timestamp, not the API response completion
    # time, when comparing against a previously closed destination position.
    return (first if first is not None else at),rows if first is not None else []


def _is_network_failure(exc):
    text=(type(exc).__name__+' '+str(exc)).lower()
    return any(marker in text for marker in (
        'proxyerror','connectionerror','connection aborted','connection reset',
        'readtimeout','connecttimeout','timed out','server disconnected',
        'temporary connection','network is unreachable','name resolution',
        'http 502','http 503','http 504'))


class SignalWatch:
    def __init__(self,bot,fetch=None,executor=None):
        self.bot=bot;self.fetch=fetch or self.fetch_activity_signal
        self.pool=executor or ThreadPoolExecutor(max_workers=2,thread_name_prefix='copy-entry-watch')
        self.jobs={};self.next_at={};self.polled=0;self.busy=False
        self.attempted={}
        self.outcomes={};self.active_signals=set();self.checked_at=0;self.scan_error=None
        self._restore_terminal_skips()

    def fetch_activity_signal(self,wallet,event):
        # Reconstruct the complete event inventory from confirmed activity,
        # including buys before this process started. A source may still hold
        # that position after a long network outage or a bot restart.
        return fetch_signal(wallet,event,0.)

    def _restore_terminal_skips(self):
        """Migrate existing visible SKIPs so a restart cannot retry them."""
        skipped=self.bot.store.state.get('skipped_source_events',{})
        traders=list(self.bot.traders)
        for action in self.bot.store.state.get('recent_actions',[]):
            if action.get('kind')!='ENTRY_WAIT' or not action.get('event_key'):continue
            sources=set(action.get('sources') or [])
            matches=[(wallet,name) for name,wallet in traders
                     if name in sources or (not sources and len(traders)==1)]
            for wallet,_ in matches:
                key=str(wallet).lower()+'|'+str(action['event_key'])
                deferred=self.bot.store.state.get('deferred_cash_entries',{}).get(str(action['event_key']))
                retry_text=(str(action.get('skip_reason') or '')+' '+str(action.get('reason') or '')).lower()
                retryable_cash=any(term in retry_text for term in
                    ('balance','cash_wait','insufficient','баланс','денег'))
                if deferred or retryable_cash:
                    if key in skipped:
                        self.bot.store.commit('ENTRY_SKIP_REOPEN',dict(key=key,
                            event_key=str(action['event_key']),skip_reason=action.get('skip_reason')))
                        skipped=self.bot.store.state.get('skipped_source_events',{})
                    continue
                # The activity feed can lead the open-position snapshot. This
                # wait is retryable, never a terminal copy skip. Also undo a
                # terminal marker created by the previous implementation.
                if action.get('skip_reason')==_SHORT_SKIP_REASONS['source_snapshot_no_event_positions']:
                    if key in skipped:
                        self.bot.store.commit('ENTRY_SKIP_REOPEN',dict(key=key,
                            event_key=str(action['event_key']),
                            skip_reason=_SHORT_SKIP_REASONS['source_snapshot_no_event_positions']))
                        skipped=self.bot.store.state.get('skipped_source_events',{})
                    elif any(item.get('kind')=='ENTRY_WAIT'
                             and item.get('event_key')==action['event_key']
                             and item.get('skip_reason')==_SHORT_SKIP_REASONS['source_snapshot_no_event_positions']
                             for item in self.bot.store.state.get('recent_actions',[])):
                        # Clear the stale dashboard SKIP left by the old behavior.
                        self.bot.store.commit('ENTRY_SKIP_REOPEN',dict(key=key,
                            event_key=str(action['event_key']),
                            skip_reason=_SHORT_SKIP_REASONS['source_snapshot_no_event_positions']))
                    continue
                if key in skipped:continue
                self.bot.store.commit('ENTRY_SKIP_TERMINAL',dict(key=key,
                    event_key=str(action['event_key']),wallet=str(wallet).lower(),
                    reason=str(action.get('skip_reason') or 'previously skipped')[:300]))
                skipped=self.bot.store.state.get('skipped_source_events',{})

    def close(self, wait=False):
        self.pool.shutdown(wait=wait,cancel_futures=True)

    def event_order_in_progress(self,event):
        """Return true when this event already has a pending entry attempt."""
        state=self.bot.store.state
        from .reconcile import active_event_orders
        if active_event_orders(state,event):return True
        if any((pending.get('row',pending).get('event_key')==event)
               for pending in state.get('pending',{}).values()):return True
        return any(order.get('event_key')==event and
                   order.get('status') not in ('complete','aborted')
                   for order in state.get('event_orders',{}).values())

    def record(self,signal,reason,detail='',*,quiet=False):
        self.outcomes[signal]=(time.time(),reason,detail)
        if reason=='source_snapshot_expired':
            # Keep the valid entry proof, but promptly fetch new quantities.
            self.next_at[signal]=0
        if not quiet:
            getattr(self.bot,'error_logger',lambda _:None)(localize(f'ENTRY {signal[0]} | {signal[1]} | {reason}'+(' | '+detail if detail else '')))

    def mark_skipped(self,signal,reason):
        """Persist a terminal copy-entry skip so an active source proof is not retried."""
        wallet,event=signal
        if str(event) in self.bot.store.state.get('deferred_cash_entries',{}):
            return
        key=str(wallet).lower()+'|'+str(event)
        skipped=self.bot.store.state.setdefault('skipped_source_events',{})
        if key in skipped:return
        self.bot.store.commit('ENTRY_SKIP_TERMINAL',dict(key=key,event_key=str(event),
            wallet=str(wallet).lower(),reason=str(reason or '')[:300]))

    def settled_event_keys(self):
        """Return event keys whose tracked positions have reached settlement."""
        state=self.bot.store.state
        history=list(state.get('positions',{}).values())+state.get('closed_positions',[])
        settled=[p for p in history if p.get('status')=='settled']
        keys={str(p.get('event_key')) for p in settled if p.get('event_key')}
        settled_conditions={str(p.get('condition') or '').split('|',1)[0].lower() for p in settled}
        for event,scale in state.get('event_scales',{}).items():
            members=scale.get('members',{}) if isinstance(scale,dict) else {}
            if any(str(cid).split('|',1)[0].lower() in settled_conditions for cid in members):
                keys.add(str(event))
        return keys

    def ignore_settled_signal(self,signal):
        if signal[1] not in self.settled_event_keys():return False
        self.ignore_terminal_signal(signal,'market already settled')
        return True

    def ignore_activity_predating_close(self,signal,signal_at,rows=None):
        """Silently discard old source exposure after our matching position closed.

        Event slugs are not always stable across activity, Gamma, and the local
        journal. Match by condition/token as well as event key so an old source
        holding cannot make us look up a closed market again after our position
        was sold.
        """
        try:activity_at=float(signal_at or 0)
        except (TypeError,ValueError):return False
        if activity_at<=0:return False
        _,event=signal
        state=self.bot.store.state
        history=list(state.get('positions',{}).values())+list(state.get('closed_positions',[]))
        terminal=[position for position in history
                  if position.get('status') in ('sold','settled','closed','resolved')]

        def condition(value):
            return str(value or '').split('|',1)[0].lower()

        matched_rows=[row for row in (rows or []) if isinstance(row,dict)]
        if matched_rows:
            # Every still-open source token must have a matching local closed
            # lot, and its last source BUY must predate that close. A genuinely
            # new BUY in the same market remains eligible for copying.
            row_matches=[]
            for row in matched_rows:
                cid=condition(row.get('conditionId') or row.get('condition_id'))
                token=str(row.get('asset') or row.get('token_id') or '')
                try:buy_at=float(row.get('_activity_last_buy_at') or activity_at)
                except (TypeError,ValueError):buy_at=activity_at
                close=max((max(float(position.get(field) or 0) for field in
                               ('sold_at','settled_at','closed_at','account_reconciled_at'))
                           for position in terminal
                           if condition(position.get('condition'))==cid
                           and str(position.get('token') or '')==token),default=0.)
                row_matches.append(bool(cid and token and close and buy_at<=close))
            if row_matches and all(row_matches):
                self.ignore_terminal_signal(signal,'source activity predates matching local position close')
                return True

        for position in history:
            if str(position.get('event_key') or '')!=str(event):continue
            if position.get('status') not in ('sold','settled','closed','resolved'):continue
            try:
                closed_at=max(float(position.get(field) or 0) for field in
                              ('settled_at','sold_at','closed_at','account_reconciled_at'))
            except (TypeError,ValueError):continue
            if closed_at and activity_at<=closed_at:
                self.ignore_terminal_signal(signal,'source activity predates recorded position close')
                return True
        return False

    def ignore_terminal_signal(self,signal,reason):
        _,event=signal
        deferred=self.bot.store.state.get('deferred_cash_entries',{})
        if event in deferred:
            self.bot.store.commit('LIVE_CASH_DEFERRED_CLEAR',dict(
                eventKey=event,reason=reason))
        self.mark_skipped(signal,reason)
        self.record(signal,'market_terminal',reason,quiet=True)

    def announce_source_market(self,event,name,rows,*,announce=True):
        """Get a readable source title, optionally exposing the event in UI."""
        sample=max(rows,key=lambda row:float(row.get('size',0) or 0)) if rows else {}
        title=str(sample.get('title') or sample.get('question') or event.replace('-',' '))
        condition=str(sample.get('conditionId') or sample.get('condition_id') or event)
        entry_price=sample.get('avgPrice',sample.get('avg_price'))
        try:
            if entry_price is None or float(entry_price)<=0:
                entry_price=sample.get('_activity_entry_price')
        except (TypeError,ValueError):
            entry_price=sample.get('_activity_entry_price')
        if announce and _readable_market_title(title):
            self.bot.announce_market(dict(event_key=event,condition=condition,title=title,
                                          token=sample.get('asset') or sample.get('token_id'),
                                          outcome=sample.get('outcome') or sample.get('outcome_name'),
                                          source_entry_price=entry_price,sources=[name],
                                          slug=sample.get('slug') or sample.get('_market_slug')))
        return title

    def visible_wait(self,event,name,title,reason,*,details=None,reason_code=None,wallet=None):
        """Keep one current, readable blocker in the dashboard per event."""
        reason=localize(str(reason or 'причина пока не уточнена'))[:500]
        notice_key='visible:'+reason
        diagnostic=details if isinstance(details,dict) else {}
        checks=diagnostic.get('candidateChecks') or []
        rejected=next((item for item in checks if isinstance(item,dict) and item.get('result')=='rejected'),{})
        if reason_code is None:reason_code=str(rejected.get('reason') or 'entry_deferred')
        short_reason=_SHORT_SKIP_REASONS.get(reason_code,reason[:140])
        source_price=rejected.get('sourceEntryPrice')
        if source_price is None:source_price=diagnostic.get('sourceEntryPrice')
        source_names=sorted({str(item.get('source')) for item in rejected.get('sourcePositions',[])
                             if isinstance(item,dict) and item.get('source')}) or [str(name)]
        has_visible_skip=any(action.get('kind')=='ENTRY_WAIT' and
                             action.get('event_key')==event and
                             action.get('skip_reason')==short_reason
                             for action in self.bot.store.state.get('recent_actions',[]))
        existing_skip=next((action for action in reversed(self.bot.store.state.get('recent_actions',[]))
                            if action.get('kind')=='ENTRY_WAIT' and action.get('event_key')==event
                            and action.get('skip_reason')==short_reason),None)
        title_upgrade=bool(existing_skip and _readable_market_title(title)
                           and not _readable_market_title(existing_skip.get('market_title')))
        if (self.bot.store.state.get('entry_wait_notices',{}).get(event)!=notice_key
                or not has_visible_skip or title_upgrade):
            skip_detail=None
            if (reason_code in ('insufficient_ask_depth','event_insufficient_ask_depth')
                    and rejected.get('allowedMaxPrice') is not None):
                skip_detail=(localize('максимальная цена')+': '
                    +f"{float(rejected['allowedMaxPrice']):.3f}; "
                    +localize('доступно')+': '
                    +f"{float(rejected.get('availableAskDepth') or 0):.2f}; "
                    +localize('требуется')+': '
                    +f"{float(rejected.get('requiredTokens') or 0):.2f} "
                    +localize('токенов'))
            self.bot.store.commit('ENTRY_WAIT',dict(event_key=event,reason=notice_key,
                market_title=str(title or event)[:120],skip_reason=short_reason,
                skip_detail=skip_detail,
                source_entry_price=source_price,
                sources=source_names,
                market_slug=rejected.get('marketSlug') or diagnostic.get('marketSlug'),
                condition=rejected.get('condition'),token=rejected.get('token'),
                text=f'{str(title or event)[:120]} | REASON: {short_reason}'))
        if hasattr(self.bot.store,'record_skipped_buy') and not self.bot.c.get('_standalone_mode'):
            balance_reason=reason_code in {'insufficient_balance','event_balance','event_cash_reserve',
                'event_balance_below_minimum','event_budget_limit'}
            self.bot.store.record_skipped_buy(event,dict(condition=rejected.get('condition'),
                token=rejected.get('token'),title=rejected.get('market') or title,
                outcome=rejected.get('outcome'),price=source_price,
                target_quantity=rejected.get('requiredTokens')),
                reason_code,reason,
                available_cash=diagnostic.get('availableCash') if balance_reason else None,
                required_cash=diagnostic.get('requiredCash') if balance_reason else None)
        self.mark_skipped((wallet or '' ,event),reason)

    def refresh_proof_and_reopen_new_buys(self,wallet,event,rows):
        """Refresh a verified activity proof and unlock only a later source BUY."""
        bot=self.bot;wallet_key=str(wallet or '').lower()
        if not wallet_key:return
        gate=bot.c.get('_fresh_entries')
        if not gate:return
        now=time.time();proof_key=wallet_key+'|'+str(event)
        proof=bot.store.state.get('activity_proofs',{}).get(proof_key)
        buys=[]
        for row in rows or []:
            if row.get('_event_key')!=event:continue
            try:buy_at=float(row.get('_activity_last_buy_at') or 0.)
            except (TypeError,ValueError):continue
            if buy_at>0 and buy_at<=now and (not gate.max_age or now-buy_at<=gate.max_age):
                buys.append((buy_at,str(row.get('conditionId') or row.get('condition_id') or ''),
                             str(row.get('asset') or row.get('token_id') or '')))
        if not buys:return
        latest=max(item[0] for item in buys)
        if proof is None or latest>float(proof):
            # audit_entry built these rows from confirmed TRADE history; this
            # advances a stale proof when a second buy arrives in an old event.
            bot.store.commit('ACTIVITY_PROOF',dict(key=proof_key,first=latest))
        stopped=bot.store.state.get('entry_no_retry',{})
        for buy_at,condition,token in sorted(buys,reverse=True):
            if not condition or not token:continue
            stop_key=next((key for key,value in stopped.items()
                if str(value or '')==token and str(key).split('|',1)[0].lower()==condition.lower()),None)
            if not stop_key:continue
            meta=bot.store.state.get('entry_no_retry_meta',{}).get(stop_key,{})
            baseline=float(meta.get('source_buy_at') or 0.)
            matching=[action for action in bot.store.state.get('recent_actions',[])
                if action.get('kind')=='ENTRY_WAIT' and action.get('event_key')==event
                and str(action.get('token') or '')==token
                and str(action.get('condition') or '').split('|',1)[0].lower()==condition.lower()
                and any(term in (str(action.get('skip_reason') or '')+' '+str(action.get('text') or '')).lower()
                        for term in ('balance','cash','баланс','денег'))]
            if baseline<=0 and matching:
                baseline=max(float(action.get('at') or 0.) for action in matching)
            if baseline<=0 or buy_at<=baseline:continue
            bot.store.commit('LIVE_ENTRY_RETRY_REOPEN',dict(condition=stop_key,token=token,
                event_key=event,sourceBuyAt=buy_at,previousSourceBuyAt=baseline))
            old_skip=next((action.get('skip_reason') for action in reversed(bot.store.state.get('recent_actions',[]))
                if action.get('kind')=='ENTRY_WAIT' and action.get('event_key')==event
                and str(action.get('token') or '')==token),None)
            terminal_key=wallet_key+'|'+str(event)
            if terminal_key in bot.store.state.get('skipped_source_events',{}) or old_skip:
                bot.store.commit('ENTRY_SKIP_REOPEN',dict(key=terminal_key,event_key=event,
                    skip_reason=old_skip))
            runtime=getattr(bot,'runtime',None)
            if runtime and hasattr(runtime,'info'):
                runtime.info('ACTIVITY newer source BUY reopened stopped token | %s | token=%s | %.3f > %.3f',
                             event,token[-12:],buy_at,baseline)
            stopped=bot.store.state.get('entry_no_retry',{})

    def service(self):
        if self.busy or getattr(self.bot,'_following_sources',False) or getattr(self.bot,'_source_watch_suspended',False):return
        self.busy=True
        suspended=getattr(self.bot,'_source_watch_suspended',False)
        self.bot._source_watch_suspended=True
        try:
            self._service()
        except OSError as exc:
            self.scan_error=str(exc)
            getattr(self.bot,'error_logger',lambda _:None)('ENTRY watch: '+str(exc))
        finally:
            try:self.publish()
            finally:
                self.busy=False;self.bot._source_watch_suspended=suspended

    def reconcile_active_positions(self, holdings):
        """Recover source positions that stayed open while this bot was offline.

        Startup deliberately avoids replaying old activity as new trades. Use
        current source inventory to discover candidate events, then reconstruct
        each event from confirmed trade history before attempting an entry.
        Closed markets never enter this path, and consume() still applies the
        normal market, price, balance and category checks.
        """
        bot=self.bot;now=time.time();wallets={name:wallet.lower() for name,wallet in bot.traders}
        running=set(self.jobs.values())
        for name,rows in holdings:
            wallet=wallets.get(name)
            if not wallet or not bot.source_entry_allowed(name):continue
            events=set()
            for row in rows or []:
                if float(row.get('size') or 0)<=.05:continue
                event=str(row.get('_event_key') or '')
                condition=str(row.get('conditionId') or row.get('condition_id') or '')
                if not condition:continue
                if not event:
                    from .market_event import basket_key
                    parent=str(row.get('event_slug') or row.get('eventSlug') or '')
                    market_slug=str(row.get('_market_slug') or row.get('slug') or row.get('marketSlug') or '')
                    event=basket_key(parent,market_slug,condition) if parent else 'market:'+condition
                local=bot.store.state.get('positions',{}).get(condition,{})
                if local.get('status')=='open' or condition in bot.pending():continue
                events.add(event)
            for event in sorted(events):
                signal=(wallet,event);proof_key=wallet+'|'+event
                if bot.active_event({'event_key':event}):continue
                if event in bot.store.state.get('manual_event_exits',{}):continue
                if proof_key in bot.store.state.get('activity_proofs',{}):continue
                if proof_key in bot.store.state.get('skipped_source_events',{}):continue
                if signal in running or self.next_at.get(signal,0)>now:continue
                if self.event_order_in_progress(event):continue
                if len(self.jobs)>=2:break
                self.jobs[self.pool.submit(self.fetch,wallet,event)]=signal
                running.add(signal);self.attempted[signal]=now
                self.record(signal,'checking')

    def publish(self):
        """Current signal counters, independent of cash and portfolio census."""
        now=time.time();bot=self.bot
        self.outcomes={k:v for k,v in self.outcomes.items() if now-v[0]<=600}
        counts=collections.Counter(markets_total=len(self.active_signals))
        mapping={
                 'source_exited':'source_changed','check_failed':'data_error',
                 'source_snapshot_no_event_positions':'source_changed',
                 'source_activity_no_open_quantity':'already_seen',
                 'source_snapshot_expired':'data_error',
                 'already_open':'already_seen','manual_exit':'already_seen','orders_pending':'already_seen',
                 'insufficient_balance':'insufficient_balance'}
        for key,(_,reason,detail) in self.outcomes.items():
            if key not in self.active_signals:continue
            if reason in mapping:counts[mapping[reason]]+=1
        wallets=dict(bot.traders);gate=bot.c['_fresh_entries']
        candidates=[r for r in bot.store.state.get('entry_candidates',[])
                    if now-r.get('checked_at',0)<=60 and not bot.active_event(r)
                    and bot.entry_row_allowed(r)
                    and any(gate.allowed(wallets.get(n,''),r.get('event_key',r['condition']))
                            for n in r.get('sources',[]))]
        counts['qualified']=len({r.get('event_key',r['condition']) for r in candidates})
        counts['queued']=counts['qualified']
        snapshot=dict(scanned_at=self.checked_at,updated_at=now,scope='fresh signals',
                      counts=dict(counts),error=self.scan_error)
        bot.store.state['entry_scan']=snapshot
        bot.last.update(counts=counts,scanned_at=self.checked_at)
        bot.store.save()

    def _service(self):
        now=time.time();bot=self.bot;gate=bot.c['_fresh_entries']
        names={w.lower():n for n,w in bot.traders if w not in bot.store.state.get('excluded_sources',{})
               }
        for job,signal in list(self.jobs.items()):
            if not job.done():continue
            del self.jobs[job]
            try:
                at,rows=job.result()
                self.next_at[signal]=now+(120 if self._is_cash_deferred(signal[1]) else 30)
                self.consume(signal,names.get(signal[0]),at,rows)
            except Exception as exc:
                self.next_at[signal]=now+(5 if _is_network_failure(exc) else 30)
                self.record(signal,'check_failed',str(exc)[:400])
        if now-self.polled<5:return
        self.polled=now
        self.next_at={k:v for k,v in self.next_at.items() if v>now-600}
        skipped=self.bot.store.state.get('skipped_source_events',{})
        signals=[(*key.split('|',1),first) for key,first in gate.activity_proofs().items()
                 if 0<=now-first and (not gate.max_age or now-first<=gate.max_age)
                 and (key.lower() not in skipped or self._is_cash_deferred(key.split('|',1)[1]))]
        signals=[signal for signal in signals
                 if not self.ignore_settled_signal((signal[0],signal[1]))]
        # Once this instance owns an open position in an event, the source
        # activity proof must not keep re-entering the first-entry scanner.
        # Source additions are handled by ActivityWatch/source_watch from
        # fresh trades and owner snapshots, independently of this scanner.
        active={(wallet,event) for wallet,event,_ in signals
                if bot.active_event({'event_key':event})}
        for signal in active:
            self.next_at.pop(signal,None)
            self.attempted.pop(signal,None)
            self.outcomes.pop(signal,None)
        signals=[signal for signal in signals if (signal[0],signal[1]) not in active]
        self.active_signals={(w,e) for w,e,_ in signals if w in names}
        self.checked_at=now;self.scan_error=None
        # Repeated retries must not starve other fresh eligible events.
        self.attempted={k:v for k,v in self.attempted.items() if k in self.active_signals}
        signals.sort(key=lambda s:self.attempted.get((s[0],s[1]),0))
        running=set(self.jobs.values())
        for wallet,event,first in signals:
            signal=(wallet,event)
            if wallet not in names:continue
            expire_cash=getattr(self.bot,'expire_deferred_cash_entry',None)
            if callable(expire_cash) and expire_cash(event):continue
            if signal in running or self.next_at.get(signal,0)>now:continue
            if self.event_order_in_progress(event):
                # The event already has an order working. Its order lifecycle
                # monitors fills and confirms the source position; duplicate
                # source activity must not create a visible skip or telemetry.
                self.next_at[signal]=now+60
                self.record(signal,'order_already_active',quiet=True)
                continue
            if bot.active_event({'event_key':event}):
                # A position may have opened while this poll batch was being
                # prepared. Drop the old first-entry signal silently.
                self.next_at.pop(signal,None)
                self.attempted.pop(signal,None)
                continue
            if event in bot.store.state.get('manual_event_exits',{}):self.record(signal,'manual_exit');self.next_at[signal]=now+60;continue
            if not bot.source_entry_allowed(names[wallet]):self.record(signal,'unassigned_source');self.next_at[signal]=now+30;continue
            if len(self.jobs)>=2:break
            self.jobs[self.pool.submit(self.fetch,wallet,event)]=signal
            self.attempted[signal]=now
            self.record(signal,'checking')

    def consume(self,signal,name,at,rows,_rebuilt=False):
        from .copy import candidate
        from .events import enter_event
        wallet,event=signal;bot=self.bot
        # A manual exit is an explicit stop for the whole event. An in-flight
        # history request may finish after the exit, so check again here before
        # rebuilding proofs, querying market data, or emitting a SKIP.
        if event in bot.store.state.get('manual_event_exits',{}):
            self.mark_skipped(signal,'manual exit')
            self.record(signal,'manual_exit',quiet=True)
            return
        self.refresh_proof_and_reopen_new_buys(wallet,event,rows)
        expire_cash=getattr(bot,'expire_deferred_cash_entry',None)
        if callable(expire_cash) and expire_cash(event):return
        if self.event_order_in_progress(event):
            self.next_at[signal]=time.time()+60
            self.record(signal,'order_already_active',quiet=True)
            return
        bot.store.state['entry_candidates']=[r for r in bot.store.state.get('entry_candidates',[]) if r.get('event_key')!=event]
        if self.ignore_settled_signal(signal):return
        if self.ignore_activity_predating_close(signal,at,rows):return
        if not name or not bot.c['_fresh_entries'].allowed(wallet,event):self.record(signal,'signal_expired_or_revoked');return
        if bot.active_event({'event_key':event}):
            # An event can already have a sibling position while the source
            # buys a token this instance does not hold. Copy that confirmed
            # fresh leg; additions to an already-held token remain with the
            # event-intent reconciler.
            fresh_unheld_buy=any(p.get('_activity_buy_confirmed') and
                not any(local.get('condition')==(p.get('conditionId') or p.get('condition_id'))
                        and local.get('token')==str(p.get('asset') or p.get('token_id') or '')
                        and local.get('status')=='open' for local in bot.store.opened())
                for p in rows)
            if not fresh_unheld_buy:
                self.next_at.pop(signal,None)
                self.attempted.pop(signal,None)
                return
        if not bot.source_entry_allowed(name):self.record(signal,'unassigned_source');return
        groups,blocked=bot.entry_groups([(name,rows)])
        event_rows=[p for p in rows if p.get('_signal_event_match') and float(p.get('size',0) or 0)>.05]
        # The source activity alone is not proof that the destination market
        # still exists. Defer MARKET FOUND until Gamma confirms its metadata.
        title=self.announce_source_market(event,name,event_rows,announce=False)
        groups={cid:[p for p in ps if p.get('_event_key')==event] for cid,ps in groups.items()}
        groups={cid:ps for cid,ps in groups.items() if ps}
        if not groups:
            if event_rows:
                diagnostic=dict(stage='source_basket_grouping',event=event,source=name,
                    blockedConditions=len(blocked),positions=[dict(condition=p.get('conditionId') or p.get('condition_id'),
                        marketCondition=p.get('market_condition') or p.get('conditionId') or p.get('condition_id'),
                        token=str(p.get('asset') or p.get('token_id') or ''),eventKey=p.get('_event_key'),
                        eventLegs=p.get('_event_legs',[]),size=p.get('size')) for p in event_rows])
                self.visible_wait(event,name,title,localize(
                    f'не удалось сопоставить позиции трейдера с рынками (заблокировано условий: {len(blocked)})'),
                    reason_code='source_positions_blocked',wallet=wallet)
                self.record(signal,'source_positions_blocked',json.dumps(diagnostic,sort_keys=True,separators=(',',':'),default=str))
            else:
                if event in bot.store.state.get('deferred_cash_entries',{}):
                    bot.store.commit('LIVE_CASH_DEFERRED_CLEAR',dict(eventKey=event,
                        reason='confirmed source activity has no open quantity in event'))
                # Activity history shows that the source BUY was fully offset
                # by a later SELL/MERGE before this entry was built. No open
                # quantity remains to copy, so do not poll positions and retry
                # the same entry indefinitely.
                self.mark_skipped(signal,'source_activity_no_open_quantity')
                self.record(signal,'source_activity_no_open_quantity',quiet=True)
            return
        # Resolve canonical market questions and source-ratio targets before
        # announcing, so rejected entries show the same calculated size.
        markets={}
        for cid in groups:
            try:market=bot.api.market_fresh(cid)
            except MarketUnavailable as exc:
                reason='market unavailable: '+str(exc)[:240]
                self.ignore_terminal_signal(signal,reason)
                # A confirmed market lookup failure is a terminal, actionable
                # reason. Network exceptions are handled separately and stay
                # retryable until connectivity returns.
                self.visible_wait(event,name,title,
                    localize('рынок временно недоступен')+' ('+str(exc)[:160]+')',
                    reason_code='unavailable',wallet=wallet)
                runtime=getattr(bot,'runtime',None)
                if runtime and hasattr(runtime,'info'):
                    runtime.info('ACTIVITY stale signal ignored; market unavailable | %s | %s | %s',
                                 event,cid,str(exc)[:240])
                return
            if market.get('closed') is True or str(market.get('closed','')).lower()=='true':
                self.ignore_terminal_signal(signal,'market already closed');return
            markets[cid]=market
        candidates=[];reasons=[];category_skips=[];candidate_checks=[]
        order_book_not_found=False
        sizing=None
        scale=bot.store.state.get('event_scales',{}).get(event)
        if not scale:
            from .budget import initial_scale
            from .trader_scale import TraderScaleWaiting
            try:sizing=initial_scale(bot,event,name,groups)
            except TraderScaleWaiting:
                sizing=None
        ratio=(float(sizing['factor']) if sizing else
               float(scale['factor']) if scale and scale.get('factor') is not None else None)
        if ratio is None:
            from .trader_scale import configured_multiplier
            ratio=configured_multiplier(bot,name)
        if ratio is None:
            assigned=bot.c.get('assigned_trader') or {}
            ratio=assigned.get('multiplier',bot.c.get('ratio'))
        for cid,market in markets.items():
            canonical_title=str(market.get('question') or market.get('title') or '').strip()
            if not canonical_title:continue
            ps=groups[cid];token=str(ps[0].get('asset') or '')
            from .api import array
            token_ids=array(market.get('clobTokenIds',[]));outcomes=array(market.get('outcomes',[]))
            outcome=(outcomes[token_ids.index(token)]
                     if token in token_ids and len(token_ids)==len(outcomes) else None)
            target=(sum(float(p.get('size') or 0) for p in ps)*float(ratio)
                    if ratio is not None else None)
            bot.announce_market(dict(event_key=event,condition=cid,title=canonical_title,
                token=token,outcome=outcome,source_entry_price=_source_entry_price(ps),
                source_target_quantity=target,sources=[name],slug=market.get('slug')))
        for cid,ps in groups.items():
            market=markets[cid]
            token=str(ps[0].get('asset') or '')
            try:
                book=bot.event_book(token,event)
            except MarketUnavailable:
                # CLOB returns 404 when this token has no order book. Treat
                # that as an empty book so the user gets the normal SKIP
                # reason instead of an audit traceback/retry loop.
                order_book_not_found=True
                book=dict(asset_id=token,bids=[],asks=[],timestamp=int(time.time()*1000))
            from .api import array
            token_ids=array(market.get('clobTokenIds',[]))
            outcomes=array(market.get('outcomes',[]))
            outcome=(outcomes[token_ids.index(token)]
                     if token in token_ids and len(token_ids)==len(outcomes) else None)
            factor=float(sizing['factor']) if sizing is not None else ratio
            config=(dict(bot.c,_entry_quantity=factor*sum(float(p['size']) for p in ps),
                         _entry_ratio=factor) if factor is not None else dict(bot.c))
            row,reason=candidate(market,ps,book,config,time.time())
            if row:
                latest_source_buy=max((float(p.get('_activity_last_buy_at') or 0.) for p in ps),default=0.)
                source_entry=float(row.get('source_entry_price') or 0.)
                executable_price=float(row.get('avg_price') or row.get('price') or 0.)
                if executable_price<=0:
                    from .copy import levels
                    quoted_asks=levels(book,'asks')
                    executable_price=quoted_asks[0][0] if quoted_asks else 0.
                price_drop=max(0.,source_entry-executable_price)
                drop_limit=float(bot.c.get('stale_entry_max_price_drop_cents',20))/100.
                # Delayed signals still copy an active source position. For
                # old positions, only decline when the executable buy price
                # has fallen materially below the source's average entry.
                # A higher current price is never rejected by this guard.
                if (latest_source_buy>0 and time.time()-latest_source_buy>60.
                        and source_entry>0 and executable_price>0 and price_drop>drop_limit+1e-9):
                    from .copy import levels
                    asks=levels(book,'asks')
                    current_price=asks[0][0] if asks else executable_price
                    reason_text='цена слишком низкая'
                    candidate_checks.append(dict(condition=cid,marketCondition=market.get('market_condition',cid),
                        token=token,outcome=outcome,marketSlug=market.get('slug'),result='rejected',
                        reason='stale_entry_price_drop',market=str(market.get('question') or market.get('title') or '')[:120],
                        bestAsk=current_price,sourceEntryPrice=source_entry,
                        requiredTokens=round(float(row.get('target_quantity') or row.get('size') or 0),6),
                        sourcePositions=[dict(source=p.get('source'),condition=p.get('conditionId'),
                            token=str(p.get('asset','')),size=p.get('size')) for p in ps]))
                    reasons.append(cid+':stale_entry_price_drop')
                    continue
                row['signal_feed']=True
                candidates.append((row,market,ps))
                candidate_checks.append(dict(condition=cid,marketCondition=market.get('market_condition',cid),
                    token=token,outcome=outcome,marketSlug=market.get('slug'),
                    result='accepted',market=str(market.get('question') or market.get('title') or '')[:120]))
            else:
                from .copy import levels
                asks=levels(book,'asks');bids=levels(book,'bids')
                from .copy import buy_spread_ceiling
                allowed_price=buy_spread_ceiling(book,config)
                if allowed_price is not None and asks:
                    tick=float(book.get('tick_size','.01'))
                    allowed_price=min(allowed_price,1.0-tick,
                                      asks[0][0]+float(bot.c.get('live_max_slippage',.02)))
                    allowed_price=math.floor((allowed_price+1e-9)/tick)*tick
                candidate_checks.append(dict(condition=cid,marketCondition=market.get('market_condition',cid),
                    token=token,outcome=outcome,marketSlug=market.get('slug'),
                    result='rejected',reason=reason,
                    market=str(market.get('question') or market.get('title') or '')[:120],
                    bestAsk=asks[0][0] if asks else None,bestBid=bids[0][0] if bids else None,
                    allowedMaxPrice=allowed_price,
                    bestAskSize=asks[0][1] if asks else None,
                    availableAskDepth=round(sum(size for price,size in asks
                                                if allowed_price is not None and price<=allowed_price+1e-9),6),
                    requiredTokens=round(float(ratio)*sum(float(p.get('size') or 0) for p in ps),6)
                        if ratio is not None else None,
                    sourceEntryPrice=_source_entry_price(ps),
                    sourcePositions=[dict(source=p.get('source'),condition=p.get('conditionId'),token=str(p.get('asset','')),size=p.get('size')) for p in ps]))
                if reason=='market_filter_disabled':
                    category_skips.append((cid,market,ps))
                else:
                    reasons.append(cid+':'+reason)
        # A signal is actionable only when every currently required leg qualifies.
        saved=[r for r in bot.store.state.get('entry_candidates',[]) if r.get('event_key')!=event]
        # A disabled leg intentionally disables copying the whole live basket.
        # Do not turn that policy decision into a skipped-trade notification or error.
        if category_skips:
            bot.store.state['entry_candidates']=saved
            self.record(signal,'market_filtered',quiet=True);return
        if reasons or not candidates:
            bot.store.state['entry_candidates']=saved
            detail=json.dumps(dict(stage='source_candidate_validation',event=event,source=name,
                reason='basket has at least one rejected or missing leg',requiredConditions=sorted(groups),
                candidateChecks=candidate_checks,failedChecks=reasons),sort_keys=True,separators=(',',':'),default=str)
            reason_counts=collections.Counter(item.rsplit(':',1)[-1] for item in reasons)
            summary='; '.join(_FILTER_LABELS.get(code,'рынок не прошёл проверку входа')
                              for code,count in sorted(reason_counts.items())) or 'рынок не прошёл проверку входа'
            if 'stale_entry_price_drop' in reason_counts:
                summary=localize('цена слишком низкая')
            primary=next((item for item in candidate_checks if item.get('result')=='rejected'),{})
            # The source positions endpoint can put a condition/token ID in
            # its title field. Prefer Gamma's canonical question captured
            # during candidate validation for both MARKET FOUND and SKIP.
            display_title=str(primary.get('market') or title or event)
            if primary.get('market'):
                bot.announce_market(dict(event_key=event,
                    condition=primary.get('condition'),title=display_title,
                    token=primary.get('token'),outcome=primary.get('outcome'),
                    source_entry_price=primary.get('sourceEntryPrice'),
                    sources=[name],slug=primary.get('marketSlug')))
            required_cash=None
            if primary.get('reason')=='insufficient_ask_depth':
                required_cash=(float(primary.get('requiredTokens') or 0)*float(primary.get('bestAsk') or 0))
                limit=primary.get('allowedMaxPrice')
                if limit is not None:
                    summary+=(' ('+localize('максимальная цена')+' '+f"{float(limit):.3f}"
                        +'; '+f"{float(primary.get('availableAskDepth') or 0):.2f} "
                        +localize('из')+f" {float(primary.get('requiredTokens') or 0):.2f} "
                        +localize('токенов')+')')
            self.visible_wait(event,name,display_title,localize(summary),
                details=dict(candidateChecks=candidate_checks,availableCash=round(bot.available_cash(),4),
                             requiredCash=round(required_cash,4) if required_cash is not None else None),
                reason_code=next((str(item.get('reason')) for item in candidate_checks
                                  if item.get('result')=='rejected'),'entry_deferred'),wallet=wallet)
            if order_book_not_found:
                self.mark_skipped(signal,'CLOB returned 404 for the token order book')
            self.record(signal,'market_filtered',detail);return
        candidates.sort(key=lambda item:bot.entry_rank(item[0]))
        for candidate_row,_,source_rows in candidates:
            activity_ids=sorted({str(p.get('_activity_signal_id')) for p in source_rows
                if p.get('_activity_buy_confirmed') and p.get('_activity_signal_id')})
            if activity_ids:
                import hashlib
                raw='|'.join((event,str(candidate_row.get('condition')),str(candidate_row.get('token')),
                              *activity_ids))
                candidate_row['source_activity_id']=hashlib.sha256(raw.encode()).hexdigest()[:24]
        bot.store.state['entry_candidates']=saved+[r for r,_,_ in candidates]
        fast=getattr(bot,'fast_source_groups',{})
        for cid,ps in groups.items():fast[cid]=(at,ps)
        bot.fast_source_groups=fast
        if hasattr(bot,'groups'):bot.groups.update(groups)
        # Prefer a token with a confirmed fresh BUY and no matching open local
        # lot. This lets enter_event rebuild that token's full source target,
        # instead of selecting an unrelated event sibling as the basket seed.
        from .events import confirmed_activity_reentry
        reentry_seed=next((row for row,_,source_rows in candidates
            if confirmed_activity_reentry(bot.store.state,row.get('condition'),row.get('token'),source_rows)),None)
        seed=reentry_seed or candidates[0][0]
        bot.announce_market(dict(seed,event_key=event))
        if any(b.get('event_key')==event and b['status'] not in ('complete','aborted') for b in bot.store.state.get('event_orders',{}).values()):self.record(signal,'orders_pending');return
        counts=collections.Counter()
        bot._entry_recheck_snapshot=None
        enter_event(bot,seed,candidates,groups,counts)
        # Cover a race where an order was created after the initial guard but
        # the event executor returned before its normal started marker landed.
        if self.event_order_in_progress(event):
            self.record(signal,'order_already_active',quiet=True)
            bot.store.save()
            return
        # A fast maker can be fully matched and removed from the active-order
        # view before this audit resumes. enter_event records event_started
        # when it durably creates the order or applies a fill, so retain that
        # evidence instead of reporting a false SKIPPED_BUY.
        started=bool(counts.get('event_started') or counts.get('limit_order_pending') or
            bot.active_event(seed) or any(b.get('event_key')==event and
            b['status'] not in ('complete','aborted')
            for b in bot.store.state.get('event_orders',{}).values()))
        snapshot=getattr(bot,'_entry_recheck_snapshot',None)
        if not started and not _rebuilt and snapshot and snapshot[:2]==(event,name):
            if source_composition(rows,event)!=source_composition(snapshot[3],event):
                self.record(signal,'source_changed_replanning')
                return self.consume(signal,name,snapshot[2],snapshot[3],_rebuilt=True)
        if started:
            self.record(signal,'submitted',json.dumps(dict(counts),sort_keys=True))
        if not started:
            reason,reason_text,blockers=_defer_summary(counts)
            unknown=[key for key,_ in blockers if key not in _DEFER_LABELS]
            if unknown:
                getattr(bot,'error_logger',lambda _:None)(
                    'ENTRY blocker has no display mapping | '+json.dumps(
                        dict(event=event,blockers=unknown),sort_keys=True,separators=(',',':')))
            execution_detail=getattr(bot,'event_execution_detail',None) or {}
            if reason=='event_insufficient_ask_depth' and execution_detail.get('max_price') is not None:
                available=float(execution_detail.get('available') or 0)
                target=float(execution_detail.get('target') or 0)
                reason_text+=(' ('+localize('максимальная цена')+' '
                    +f"{float(execution_detail['max_price']):.3f}; "
                    +localize('доступно')+f": {available:.2f}; "
                    +localize('требуется')+f": {target:.2f} "
                    +localize('токенов')+')')
            if reason in ('event_no_action','event_manual_exit'):
                self.record(signal,'already_seen',reason,quiet=True)
                bot.store.save()
                return
            available=bot.available_cash()
            required=sum(float(r.get('entry_budget') or 0) for r,_,_ in candidates)
            diagnostic=dict(event=event,source=name,reason=reason,blockers=blockers,
                summary=reason_text,
                available_cash=round(available,4),required_cash=round(required,4),
                legs=[dict(condition=r.get('condition'),token=r.get('token'),
                           quantity=round(float(r.get('size') or r.get('quantity') or 0),6),
                           price=round(float(r.get('price') or 0),6),
                           budget=round(float(r.get('entry_budget') or 0),4))
                      for r,_,_ in candidates])
            self.record(signal,'execution_deferred',json.dumps(diagnostic,sort_keys=True,separators=(',',':')))
            labels={'fresh_source_recheck_failed':'свежий вход трейдера не подтверждён при повторной проверке',
                    'balance_not_confirmed':'баланс не подтверждён',
                    'new_event_cash_reserve':'свободный баланс ниже резерва для нового рынка',
                    'event_cash_reserve':'свободный баланс ниже резерва для нового рынка',
                    'insufficient_balance':'недостаточно свободного баланса',
                    'event_balance':'недостаточно свободного баланса',
                    'event_budget_limit':'превышен бюджет события',
                    'copy_quantity_below_minimum':'копируемый объём ниже минимума биржи; нужен минимальный ордер',
                    'event_ratio_mismatch':'пропорции корзины не совпали с целевыми',
                    'no_executable_quantity_within_price_and_budget':'нет исполнимого количества в пределах цены и бюджета',
                    'entry_filters_changed':'условия входа изменились',
                    'no_remaining_target':'нет оставшегося объёма для покупки'}
            message=labels.get(reason,reason_text)
            display_reasons={
                'event_deferred':'исполнитель отложил вход',
                'event_awaiting_execution':'предыдущий ордер еще активен',
            }
            display_reason=localize(display_reasons.get(reason,reason_text))
            if len(blockers)>1:message=reason_text
            elif reason in display_reasons:message=display_reason
            notice_key=reason+'|'+reason_text
            if hasattr(bot.store,'record_skipped_buy') and not bot.c.get('_standalone_mode'):
                code='insufficient_balance' if reason in ('event_balance','event_cash_reserve','cash_waiting') else reason
                details_text=(display_reason if len(blockers)==1 and reason in display_reasons
                              else reason_text)
                if reason in ('event_balance','event_cash_reserve'):
                    from .i18n import entry_wait_detail
                    ratio=bot.c.get('assigned_trader',{}).get('multiplier','unknown')
                    details_text+='; '+entry_wait_detail('insufficient_balance',ratio=f'{float(ratio):.8g}' if isinstance(ratio,(int,float)) else str(ratio),
                        cash=f'{available:.2f}',required=f'{required:.2f}')
                seed_row=dict(seed)
                if diagnostic.get('legs'):
                    first=diagnostic['legs'][0]
                    seed_row.update(condition=first.get('condition'),token=first.get('token'),
                                    target_quantity=first.get('quantity'),price=first.get('price'))
                balance_reason=code in {'insufficient_balance','event_balance','event_cash_reserve',
                    'event_balance_below_minimum','event_budget_limit'}
                bot.store.record_skipped_buy(event,seed_row,code,details_text,
                    available_cash=available if balance_reason else None,
                    required_cash=required if balance_reason else None)
            if bot.store.state.get('entry_wait_notices',{}).get(event)!=notice_key:
                bot.store.commit('ENTRY_WAIT',dict(event_key=event,reason=notice_key,
                    text=message+' | '+seed['title'][:55]+' | '+name))
            if event in bot.store.state.get('deferred_cash_entries',{}):
                # Cash is transient. Keep the original source proof and ask
                # for a new source snapshot promptly; never terminally skip.
                self.next_at[signal]=time.time()+5
                self.record(signal,'cash_deferred',json.dumps(diagnostic,sort_keys=True,separators=(',',':')),quiet=True)
                bot.store.save()
                return
            self.mark_skipped(signal,reason_text)
        bot.store.save()

    def _is_cash_deferred(self,event):
        return str(event) in self.bot.store.state.get('deferred_cash_entries',{})
