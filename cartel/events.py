"""Event basket preflight. Never fund one new leg without funding the others."""
import copy
import time


def confirmed_activity_reentry(state,condition,token,source_rows):
    """True when a confirmed source BUY needs a new local lot for this token."""
    pos=state.get('positions',{}).get(condition)
    if pos and pos.get('status')=='open':return False
    rows=[row for row in source_rows if str(row.get('asset') or '')==str(token)
          and row.get('_source_activity_only')]
    if not rows:return False
    if not pos:return any(row.get('_activity_buy_confirmed') for row in rows)
    if pos.get('status')!='sold' or str(pos.get('token') or '')!=str(token):return False
    if pos.get('sale_reason') not in ('source exit','source partial exit',
                                      'event budget rebalance',
                                      'event combination incomplete; unwind'):
        return False
    try:
        closed_at=max(float(pos.get(field) or 0.) for field in
                      ('sold_at','settled_at','closed_at','account_reconciled_at'))
    except (TypeError,ValueError):
        return False
    if closed_at<=0:return False
    buys=[]
    for row in rows:
        try:buys.append(float(row.get('_activity_last_buy_at') or 0.))
        except (TypeError,ValueError):continue
    return bool(any(row.get('_activity_buy_confirmed') for row in rows)
                and buys and max(buys)>closed_at+1e-6)


def log_event_incomplete(bot,key,stage,reason,*,seed=None,condition=None,token=None,
                         required=None,groups=None,candidates=None,checks=None,extra=None):
    """Persist a bounded, deduplicated explanation for a refused live basket."""
    import json
    from .identity import market_condition
    state=bot.store.state
    observed=[]
    for cid,positions in (groups or {}).items():
        for p in positions:
            if p.get('_event_key')!=key:continue
            observed.append(dict(condition=p.get('conditionId',cid),marketCondition=market_condition(p.get('conditionId',cid)),
                token=str(p.get('asset','')),source=p.get('source'),size=p.get('size'),
                eventKey=p.get('_event_key'),eventLegs=p.get('_event_legs',[])))
    candidate_rows=[]
    for row,market,source_rows in (candidates or []):
        candidate_rows.append(dict(condition=row.get('condition'),marketCondition=row.get('market_condition'),
            token=str(row.get('token','')),title=str(row.get('title') or market.get('question') or '')[:120],
            sourceNames=sorted({p.get('source') for p in source_rows if p.get('source')}),
            status='qualified'))
    if required is None:
        required=[]
        for positions in (groups or {}).values():
            for p in positions:
                if p.get('_event_key')==key:
                    required.extend(dict(condition=r.get('condition'),marketCondition=market_condition(r.get('condition','')),
                                         token=str(r.get('token','')),source=p.get('source'))
                                    for r in p.get('_event_legs',[]))
        required=list({(r['condition'],r['token'],r.get('source')):r for r in required}.values())
    detail=dict(stage=stage,event=key,eventParent=(seed or {}).get('_event_parent_slug'),
        eventMarketGroup=(seed or {}).get('_event_market_group'),marketCondition=market_condition(condition) if condition else None,
        condition=condition,token=str(token) if token is not None else None,reason=reason,
        requiredLegs=required or [],observedPositions=observed,candidateChecks=candidate_rows,
        checks=checks or {},extra=extra or {})
    text=json.dumps(detail,sort_keys=True,separators=(',',':'),default=str)
    # Keep diagnostics useful without allowing malformed metadata to grow state indefinitely.
    if len(text)>6000:text=text[:5980]+'...TRUNCATED'
    diagnostics=state.setdefault('event_incomplete_diagnostics',{})
    diag_key='|'.join((key,stage,str(condition or ''),str(token or '')))
    if diagnostics.get(diag_key)!=text:
        diagnostics[diag_key]=text
        if len(diagnostics)>500:
            for old in list(diagnostics)[:len(diagnostics)-500]:diagnostics.pop(old,None)
        getattr(bot,'error_logger',lambda _:None)('EVENT INCOMPLETE | '+text)
    return detail
import json

class EventMinimum(ValueError):
    """Valid target cannot meet exchange quantity/notional minimum."""


def restore_fixed_event_scale(bot,key,scale):
    """Repair legacy cash-fitted scales only from a verifiable ratio source."""
    if not scale:return None
    if not any(scale.get(flag) for flag in ('cash_limited_entry','reduced_entry','cash_fitted')):
        return scale
    leader=scale.get('source');ratio=None
    try:
        from .trader_scale import configured_multiplier
        ratio=configured_multiplier(bot,leader)
    except (TypeError,ValueError):
        ratio=None
    if ratio is None:
        saved=scale.get('trader_scale_record') or bot.store.state.get('trader_scales',{}).get(
            str(dict(bot.traders).get(leader,'')).lower())
        try:
            candidate=float(saved.get('factor')) if saved else None
            if candidate and candidate>0:ratio=candidate
        except (TypeError,ValueError):ratio=None
    try:ratio=float(ratio)
    except (TypeError,ValueError):ratio=None
    if ratio is None or ratio<=0:
        reason='legacy cash-fitted event scale has no reliable configured or saved trader coefficient'
        waiting=bot.store.state.setdefault('event_scale_restore_waiting',{})
        if waiting.get(key)!=reason:
            getattr(bot,'error_logger',lambda _:None)('EVENT SCALE RESTORE WAIT | '+key+' | '+reason)
            waiting[key]=reason
        return None
    restored=dict(scale,factor=ratio,base_factor=ratio,basis='fixed_multiplier',
                  initial_budget=None,budget_policy='fixed_multiplier',multiplier_locked=True)
    for marker in ('cash_limited_entry','cash_limit_usd','reduced_entry','cash_fitted'):
        restored.pop(marker,None)
    bot.store.commit('EVENT_SCALE_RESTORE',dict(event_key=key,event_scale_record=restored))
    bot.store.state.setdefault('event_scale_restore_waiting',{}).pop(key,None)
    getattr(bot,'error_logger',lambda _:None)(
        f'EVENT SCALE RESTORED | {key} | source={leader} | ratio={ratio:.8g} | reason=legacy cash-fitted ratio')
    return bot.store.state.get('event_scales',{}).get(key,restored)


def refresh_event_intents(bot,holdings,event_keys=None):
    from .copy import material_rebalance,addition_needed
    from .market_event import event_is_stopped
    names={n for n,_ in holdings}
    managed={p.get('event_key') for p in bot.store.opened()}
    managed.update(o.get('row',{}).get('event_key') for o in bot.store.state.get('live_orders',{}).values() if not o.get('done'))
    managed.update(p.get('row',p).get('event_key') for p in bot.pending().values())
    managed.update(k for k,until in bot.store.state.get('manual_resume_events',{}).items() if until>time.time())
    compositions=dict(bot.store.state.get('event_source_targets',{}))
    models=dict(bot.store.state.get('event_coverage_models',{}))
    from .budget import source_rows
    verified=set()
    for key,scale in bot.store.state.get('event_scales',{}).items():
        if event_keys is not None and key not in event_keys:continue
        scale=restore_fixed_event_scale(bot,key,scale)
        if scale is None:continue
        if scale['source'] not in names:continue
        try:
            snapshot=source_rows(holdings,key,scale['source'],
                                 allow_empty=event_keys is not None and key in event_keys)
        except (ValueError,KeyError,TypeError):
            continue # A failed/incomplete read must not erase known missing legs.
        sizes={cid:float(p['size']) for cid,p in snapshot.items()}
        if 'budget_source_sizes' in scale and sizes!=scale['budget_source_sizes']:
            continue # Never mix an older scan with a newer execution scale.
        verified.add(key)
        compositions[key]={cid:dict(token=str(p['asset']),target_quantity=scale['factor']*float(p['size']))
                           for cid,p in snapshot.items()}
        from .basket_guard import coverage_model
        models[key]=coverage_model(list(snapshot.values())) or {}
    intents={cid:p for cid,p in bot.store.state.get('event_intents',{}).items()
             if (event_keys is not None and p['event_key'] not in event_keys) or
                (p['event_key'] not in verified and (p['event_key'] in managed or p['source'] not in names))}
    for name,rows in holdings:
        for p in rows:
            key=p.get('_event_key');scale=bot.store.state.get('event_scales',{}).get(key)
            if event_keys is not None and key not in event_keys:continue
            if key not in verified:continue
            if event_is_stopped(key,bot.store.state.get('manual_event_exits',{})):continue
            if not scale or scale['source']!=name:continue
            if not any(q.get('event_key')==key for q in bot.store.opened()) and bot.store.state.get('manual_resume_events',{}).get(key,0)<=time.time():continue
            cid=p['conditionId'];pos=bot.store.state['positions'].get(cid)
            if pos and pos['status']!='open':
                if pos['status']=='sold' and pos.get('sale_reason') in ('source exit','source partial exit','event budget rebalance'):pos=None
                else:continue
            target=scale['factor']*float(p['size'])
            if pos and abs(target-pos.get('minimum_sale_target',-1))<1e-8:continue
            from .copy import logical_position_quantity
            own=logical_position_quantity(bot.store.state,pos) if pos else 0.
            price=float(p['curPrice']) if p.get('curPrice') is not None else None
            if target-own>1e-8:
                intents[cid]=dict(event_key=key,token=str(p['asset']),source=name,target_quantity=target,reference_price=price,checked_at=time.time(),
                    reason=bot.store.state.get('event_intents',{}).get(cid,{}).get('reason','source_not_ready'))
    bot.store.commit('EVENT_INTENTS',dict(intents=intents,event_source_targets=compositions,event_coverage_models=models))

def service_event_intents(bot,holdings,groups,counts,errors,*,snapshot_at=None,event_keys=None):
    from .copy import candidate
    from .api import StaleBook,MarketUnavailable
    # A newer owner snapshot must advance the scale before testing compatibility.
    # Otherwise a legitimate source trade is treated as a permanently stale plan.
    if snapshot_at is not None:
        from .budget import update_scales
        update_scales(bot,holdings,snapshot_at,event_keys=event_keys)
    # Execution may have observed this event after the background scan began.
    # Reuse that exact accepted snapshot, including sibling legs and source data.
    replacements={}
    for key,(owner,stamp,rows) in getattr(bot,'_event_source_snapshots',{}).items():
        if event_keys is not None and key not in event_keys:continue
        scale=bot.store.state.get('event_scales',{}).get(key,{})
        if (0<=time.time()-stamp<=60 and stamp==scale.get('budget_snapshot_at')
                and owner==scale.get('source') and (snapshot_at is None or stamp>snapshot_at)
                and any(p.get('event_key')==key for p in bot.store.opened())):
            replacements[(owner,key)]=copy.deepcopy(rows)
    if replacements:
        effective={name:list(rows) for name,rows in holdings}
        for (owner,key),rows in replacements.items():
            effective[owner]=[p for p in effective.get(owner,[]) if p.get('_event_key')!=key]+rows
        holdings=list(effective.items())
        replacement_holdings=[(owner,rows) for (owner,key),rows in replacements.items()]
        replacement_groups,_=bot.entry_groups(replacement_holdings)
        groups={cid:[p for p in ps if (p.get('source'),p.get('_event_key')) not in replacements]
                for cid,ps in groups.items()}
        for cid,ps in replacement_groups.items():groups.setdefault(cid,[]).extend(ps)
    refresh_event_intents(bot,holdings,event_keys=event_keys)
    owners={name for name,_ in holdings}
    from .budget import source_rows
    compatible=set();details={}
    for key,scale in bot.store.state.get('event_scales',{}).items():
        if event_keys is not None and key not in event_keys:continue
        scale=restore_fixed_event_scale(bot,key,scale)
        if scale is None:
            details[key]='legacy copy coefficient could not be safely restored';continue
        try:snapshot=source_rows(holdings,key,scale['source'])
        except (ValueError,KeyError,TypeError) as exc:
            details[key]=str(exc);continue
        if ('budget_source_sizes' not in scale or
            {cid:float(p['size']) for cid,p in snapshot.items()}==scale['budget_source_sizes']):
            compatible.add(key)
        else:
            sizes={cid:float(p['size']) for cid,p in snapshot.items()}
            changes=[dict(condition=cid,saved=scale['budget_source_sizes'].get(cid,0),observed=sizes.get(cid,0))
                     for cid in sorted(set(sizes)|set(scale['budget_source_sizes']))
                     if sizes.get(cid,0)!=scale['budget_source_sizes'].get(cid,0)]
            details[key]=json.dumps(dict(reason='source_snapshot_differs',snapshot_at=snapshot_at,
                scale_at=scale.get('budget_snapshot_at'),changes=changes),sort_keys=True)
    versions={cid:(i.get('target_quantity'),i.get('token'))
              for cid,i in bot.store.state.get('event_intents',{}).items()}
    candidates=[];reasons={cid:intent.get('reason','source_not_ready')
        for cid,intent in bot.store.state.get('event_intents',{}).items()
        if (event_keys is None or intent['event_key'] in event_keys) and intent['source'] not in owners}
    for cid,intent in list(bot.store.state.get('event_intents',{}).items()):
        if event_keys is not None and intent['event_key'] not in event_keys:continue
        if intent['source'] not in owners:continue
        expire_cash=getattr(bot,'expire_deferred_cash_entry',None)
        if callable(expire_cash) and expire_cash(intent['event_key']):
            reasons[cid]='cash_waiting';continue
        if bot.store.state.get('entry_no_retry',{}).get(cid)==intent.get('token'):
            reasons[cid]='entry_stopped';continue
        from .reconcile import active_event_orders
        if active_event_orders(bot.store.state,intent['event_key']):
            reasons[cid]='event_busy'
            continue
        if intent['event_key'] not in compatible:
            message=details.get(intent['event_key'],'source snapshot missing')
            reasons[cid]='source_snapshot_changed' if 'source_snapshot_differs' in message else 'source_not_ready'
            waiting=bot.store.state.setdefault('event_source_wait_diagnostics',{})
            diagnostic=dict(detail=message,target=intent['target_quantity'],token=intent['token'])
            if waiting.get(cid)!=diagnostic:
                getattr(bot,'error_logger',lambda _:None)('ENTRY WAIT | '+intent['event_key']+' | '+json.dumps(diagnostic,sort_keys=True))
                waiting[cid]=diagnostic
            continue
        bot.store.state.get('event_source_wait_diagnostics',{}).pop(cid,None)
        pos=bot.store.state['positions'].get(cid)
        if cid not in groups:
            reasons[cid]='source_group_missing';continue
        if pos and pos['status']!='open':
            if (pos['status']=='sold' and pos.get('sale_reason') in ('source exit','source partial exit','event budget rebalance')
                and not event_is_stopped(intent['event_key'],bot.store.state.get('manual_event_exits',{}))):
                pos=None
            else:
                reasons[cid]='closed';continue
        if bot.event_busy(cid):
            reasons[cid]='event_busy';continue
        try:
            market=bot.api.market(cid);ps=[p for p in groups[cid] if p['source']==intent['source']]
            if not ps:reasons[cid]='source_not_ready';continue
            from .copy import logical_position_quantity
            logical_held=logical_position_quantity(bot.store.state,pos) if pos else 0.
            target=intent['target_quantity']-logical_held
            if target<=1e-8:reasons[cid]='target_already_copied';continue
            book=bot.event_book(str(ps[0]['asset']),intent['event_key'])
            from .copy import levels
            asks=levels(book,'asks')
            row,reason=candidate(market,ps,book,dict(bot.event_config(intent['event_key']),_entry_quantity=target,_existing_add=bool(pos)),time.time())
            if row:candidates.append((row,market,ps))
            else:reasons[cid]=reason
        except StaleBook:reasons[cid]='stale_book'
        except MarketUnavailable:reasons[cid]='unavailable'
        except Exception as exc:errors.append('event pending '+cid+': '+str(exc));reasons[cid]='error'
    handled=set()
    for row,_,_ in sorted(candidates,key=lambda x:bot.allocation_rank(x[0])):
        key=row['event_key']
        if key in handled:continue
        handled.add(key);before=dict(counts)
        try:
            enter_event(bot,row,candidates,groups,counts)
            reason=next((k for k,v in counts.items() if v>before.get(k,0) and
                         (k.startswith('event_') or k=='cash_waiting')),'awaiting_execution')
        except StaleBook:reason='stale_book'
        except MarketUnavailable:reason='unavailable'
        except EventMinimum:counts['event_minimum']+=1;reason='event_minimum'
        except Exception as exc:errors.append('event pending '+row['condition']+': '+str(exc));reason='error'
        for r,_,_ in candidates:
            if r['event_key']==key:reasons[r['condition']]=reason
    from collections import Counter
    summary=dict(Counter(reason for reason in reasons.values()
                         if reason not in ('cash_waiting','event_balance')))
    if summary and summary!=bot.store.state.get('event_pending_summary'):
        getattr(bot,'error_logger',lambda _:None)('EVENT pending blockers: '+json.dumps(summary,sort_keys=True))
    bot.store.state['event_pending_summary']=summary
    for cid,reason in reasons.items():
        # Final source rechecks may replace/remove intents during execution.
        intent=bot.store.state['event_intents'].get(cid)
        if intent is not None and (intent.get('target_quantity'),intent.get('token'))==versions.get(cid):
            intent['reason']=reason
    from .reconcile import log_reconciliation
    log_reconciliation(bot)
    bot.store.save()


def reconcile_event_owners(bot,holdings,counts,errors):
    """Keep purchase attribution intact; retire legacy legs from other leaders."""
    from .copy import liquidation
    from .identity import market_condition
    from .reconcile import InventoryWait,record_inventory_wait
    from .api import MarketUnavailable,StaleBook
    scopes={}
    for _,rows in holdings:
        for p in rows:
            if p.get('_event_key'):
                scopes.setdefault(p['_event_key'],set()).add(market_condition(p['conditionId']))
    for key,scale in list(bot.store.state.get('event_scales',{}).items()):
        positions=[p for p in bot.store.opened() if p.get('event_key')==key or market_condition(p['condition']) in scopes.get(key,set())]
        changed=[p['condition'] for p in positions if p.get('event_source')!=scale['source'] or
                 p.get('event_foreign_source')!=(scale['source'] not in p.get('sources',[]))]
        if changed:bot.store.commit('EVENT_OWNER',dict(event_key=key,source=scale['source'],conditions=changed))
        for pos in positions:
            if not pos.get('event_foreign_source'):continue
            cid=pos['condition']
            if hasattr(bot,'active') and bot.active(cid):continue
            try:
                payout=bot.api.settlement(cid,pos['token'])
                if payout is not None:
                    bot.execute('SETTLE',dict(condition=cid,payout=payout));continue
                book=bot.api.book(pos['token'])
                gross=liquidation(book,pos['quantity'],0,pos['exponent'])
                proceeds=liquidation(book,pos['quantity'],pos['rate'],pos['exponent'])
                if proceeds is None or gross<1 or pos['quantity']<max(5,float(book.get('min_order_size',5))):
                    counts['event_owner_exit_waiting']+=1;continue
                bot.execute('SELL',dict(condition=cid,proceeds=proceeds,sale_fees=max(0,gross-proceeds),reason='event owner consolidation'))
                counts['event_owner_sold']+=1
            except InventoryWait as exc:
                record_inventory_wait(bot.store,key,cid,exc)
                counts['event_owner_exit_waiting']+=1
            except (MarketUnavailable,StaleBook):counts['event_owner_exit_waiting']+=1
            except Exception as exc:errors.append('event owner exit '+cid+': '+str(exc))


def recover_event_scales(bot,holdings,counts):
    from .identity import market_condition
    events={}
    for name,rows in holdings:
        for p in rows:
            key=p.get('_event_key')
            if key:events.setdefault(key,{})[name]=p.get('_event_legs',[])
    known={r['condition']:key for key,by_source in events.items() for legs in by_source.values() for r in legs}
    # Split legacy event-wide ownership into the new market-scoped baskets.
    # Never move an identity while an old live execution can still reconcile it.
    condition_keys={}
    for key,by_source in events.items():
        for legs in by_source.values():
            for leg in legs:condition_keys.setdefault(market_condition(leg['condition']),set()).add(key)
    for pos in list(bot.store.state.get('positions',{}).values()):
        old=pos.get('event_key');targets=condition_keys.get(market_condition(pos.get('condition','')),set())
        if not old or old in events:continue
        if len(targets)>1:
            detail=dict(event=sorted(targets),legacyEvent=old,condition=pos.get('condition'),
                marketCondition=market_condition(pos.get('condition','')),token=pos.get('token'),
                reason='legacy position maps to multiple market baskets; refusing automatic migration')
            getattr(bot,'error_logger',lambda _:None)('EVENT IDENTITY WAIT | '+json.dumps(detail,sort_keys=True))
            for target in targets:bot.store.state.setdefault('event_identity_waiting',{})[target]=detail['reason']
            continue
        if len(targets)!=1:continue
        new=next(iter(targets))
        if old==new:continue
        active=any(not o.get('done') and o.get('row',{}).get('event_key')==old for o in bot.store.state.get('live_orders',{}).values())
        active=active or any(b.get('event_key')==old and b.get('status') not in ('complete','aborted') for b in bot.store.state.get('event_orders',{}).values())
        active=active or any(p.get('row',p).get('event_key')==old for p in bot.pending().values())
        if active:
            reason=f'legacy event {old} has active orders; waiting before market-scoped identity migration'
            bot.store.state.setdefault('event_identity_waiting',{})[new]=reason
            getattr(bot,'error_logger',lambda _:None)('EVENT IDENTITY WAIT | '+json.dumps(dict(event=new,legacyEvent=old,
                condition=pos.get('condition'),marketCondition=market_condition(pos.get('condition','')),reason=reason),sort_keys=True))
            continue
        legacy_scale=bot.store.state.get('event_scales',{}).get(old)
        if legacy_scale and new not in bot.store.state.get('event_scales',{}):
            mapped_conditions={market_condition(leg['condition']) for legs in events[new].values() for leg in legs}
            migrated=copy.deepcopy(legacy_scale)
            migrated['members']={cid:token for cid,token in migrated.get('members',{}).items()
                                if market_condition(cid) in mapped_conditions}
            if 'budget_source_sizes' in migrated:
                migrated['budget_source_sizes']={cid:size for cid,size in migrated['budget_source_sizes'].items()
                                                 if market_condition(cid) in mapped_conditions}
            bot.store.commit('EVENT_SCALE',dict(event_key=new,event_scale_record=migrated))
        bot.store.commit('EVENT_OWNER',dict(event_key=new,source=pos.get('event_source') or pos['sources'][0],conditions=[pos['condition']]))
        bot.store.state.setdefault('event_identity_waiting',{}).pop(new,None)
    for pos in bot.store.opened():
        if pos.get('event_key'):known[pos['condition']]=pos['event_key'];continue
        if pos['condition'] in known:continue
        try:
            metadata=bot.api.market(pos['condition'])
            slugs={e['slug'] for e in metadata.get('events',[]) if e.get('slug')}
            if len(slugs)==1:
                key=slugs.pop();known[pos['condition']]=key;events.setdefault(key,{})
        except Exception:
            counts['event_identity_waiting']+=1
    for key,by_source in events.items():
        cids={r['condition'] for legs in by_source.values() for r in legs}
        cids.update(cid for cid,event in known.items() if event==key)
        owned=[p for p in bot.store.state['positions'].values() if p['condition'] in cids and p.get('sources')]
        if not owned:continue
        existing=bot.store.state.get('event_scales',{}).get(key)
        if existing:
            changed=[p['condition'] for p in owned if p.get('event_source')!=existing['source'] or
                     p.get('event_foreign_source')!=(existing['source'] not in p.get('sources',[]))]
            if changed:bot.store.commit('EVENT_OWNER',dict(event_key=key,source=existing['source'],conditions=changed))
            continue
        first=min(owned,key=lambda p:p.get('opened_at',0));leader=first['sources'][0]
        if leader not in dict(holdings):continue
        from .budget import initial_scale
        from .trader_scale import TraderScaleWaiting
        try:record=initial_scale(bot,key,leader,holdings)
        except (TraderScaleWaiting,ValueError,KeyError,TypeError):
            counts['event_trader_scale_waiting']+=1;continue
        bot.store.commit('EVENT_SCALE',dict(event_key=key,event_scale_record=record))
        bot.store.commit('EVENT_OWNER',dict(event_key=key,source=leader,conditions=[p['condition'] for p in owned]))


def enter_event(bot,seed,candidates,groups,counts):
    from .copy import candidate,event_identity,number
    previous=getattr(bot,'_source_watch_suspended',False)
    busy=getattr(bot,'busy',None)
    bot._source_watch_suspended=True
    if busy is not None:bot.busy=True
    try:
        key=seed['event_key'];state=bot.store.state
        def blocked(counter,reason,stage,condition=None,token=None,required=None,checks=None,extra=None):
            counts[counter]+=1
            log_event_incomplete(bot,key,stage,reason,seed=seed,condition=condition,token=token,
                required=required,groups=groups,candidates=candidates,checks=checks,extra=extra)
            return True
        if str(state.get('entry_no_retry',{}).get(seed.get('condition')) or '')==str(seed.get('token') or ''):
            # A terminal cash timeout has already stopped this exact source
            # entry. Suppress all follow-up diagnostics for it, including
            # generic identity/scale/basket failures.
            counts['event_no_action']+=1
            return True
        identity_wait=state.get('event_identity_waiting',{}).get(key)
        if identity_wait:
            return blocked('event_incomplete','legacy_event_identity_ambiguous','identity_migration',
                checks={'legacyIdentityResolved':False},extra={'waiting':identity_wait})
        from .market_event import event_is_stopped
        from .reconcile import active_event_orders
        if active_event_orders(state,key):
            counts['event_awaiting_execution']+=1
            return True
        if event_is_stopped(key,state.get('manual_event_exits',{})):
            counts['event_manual_exit']+=1
            return True
        if any(p.get('event_key')==key and p.get('event_foreign_source') for p in bot.store.opened()):
            return blocked('event_owner_exit_waiting','foreign_inventory_requires_exit','ownership_check',checks={'foreignInventory':False})
        if any(b['event_key']==key and b['status'] not in ('complete','aborted') for b in state.get('event_orders',{}).values()):
            counts['event_awaiting_execution']+=1
            return True
        # A confirmed BUY after this bot sold the same token is a fresh
        # position entry. Rebuild its target from the source's full current
        # token quantity; do not require unrelated sibling positions to make
        # a complete event basket before copying it.
        seed_condition=seed.get('condition')
        seed_token=str(seed.get('token') or '')
        seed_sources=groups.get(seed_condition,[])
        activity_reentry=confirmed_activity_reentry(state,seed_condition,seed_token,seed_sources)
        if activity_reentry:
            groups={seed_condition:[dict(p,_event_legs=[dict(condition=seed_condition,
                token=seed_token)]) for p in seed_sources if str(p.get('asset') or '')==seed_token]}
        ps=groups.get(seed['condition'],[])
        if not ps:return blocked('event_incomplete','seed_source_positions_missing','source_snapshot_check',seed.get('condition'),seed.get('token'),checks={'seedPositions':False})
        # Refresh the seed's complete source portfolio requirements, not a list
        # assembled before the second full source scan.
        scale=state.get('event_scales',{}).get(key)
        if scale:
            scale=restore_fixed_event_scale(bot,key,scale)
            if scale is None:
                return blocked('event_trader_scale_waiting','event_scale_restore_unverified','scale_check',checks={'fixedRatioRestored':False})
        restart_budget=bool(scale and any(p.get('event_key')==key and p.get('status') in ('sold','settled') for p in state['positions'].values())
            and not any(p.get('event_key')==key for p in bot.store.opened())
            and not any(p.get('row',p).get('event_key')==key for p in bot.pending().values())
            and not any(not o.get('done') and o.get('row',{}).get('event_key')==key for o in state.get('live_orders',{}).values()))
        if restart_budget:scale=None
        # One leader per event: mixing portfolios of several traders destroys
        # the meaning of a shared hedge ratio.
        if scale:
            leader=scale['source']
        else:
            eligible=[p for p in ps if p['source'] in seed['sources']]
            if not eligible:return blocked('event_incomplete','no_eligible_source_for_seed','leader_selection',checks={'eligibleLeader':False},extra={'seedSources':seed.get('sources',[])})
            leader=min(eligible,key=lambda p:bot.entry_rank(dict(seed,sources=[p['source']])) )['source']
            event_cids={leg['condition'] for p in ps for leg in p.get('_event_legs',[])}
            earlier=[p for p in state['positions'].values() if p['condition'] in event_cids and p.get('sources')]
            if earlier:leader=min(earlier,key=lambda p:p.get('opened_at',0))['sources'][0]
        selected=[p for p in ps if p['source']==leader]
        requirements=[dict(leg,source=leader) for p in selected for leg in p.get('_event_legs',[])]
        required={}
        for r in requirements:
            cid=r['condition']
            if cid in required and required[cid]['token']!=r['token']:
                return blocked('event_conflict','condition_has_multiple_required_tokens','source_composition',cid,r['token'],required=list(required.values()),checks={'uniqueTokenPerCondition':False})
            required.setdefault(cid,dict(token=r['token'],sources={leader}))
        if not required:return blocked('event_incomplete','source_basket_has_no_required_legs','source_composition',checks={'requiredLegsPresent':False})
        # A cash retry window (or another terminal entry rule) can permanently
        # mark one required token as non-retryable. Do not turn that terminal
        # decision into a fresh generic event_incomplete skip on every source
        # scan, and never submit the remaining legs of a basket on their own.
        terminal_entries=state.get('entry_no_retry',{})
        if any(str(terminal_entries.get(cid) or '')==str(r['token'])
               for cid,r in required.items()):
            counts['event_no_action']+=1
            return True
        if not scale:
            from .budget import initial_scale
            from .trader_scale import TraderScaleWaiting
            try:scale=initial_scale(bot,key,leader,groups)
            except TraderScaleWaiting:
                return blocked('event_trader_scale_waiting','trader_scale_unavailable','scale_check',required=[dict(condition=c,token=r['token']) for c,r in required.items()],checks={'ratioAvailable':False})
            scale['created_at']=time.time()
            if restart_budget:
                bot.store.commit('EVENT_SCALE_RESTART',dict(event_key=key,event_scale_record=scale))
        scale=copy.deepcopy(scale)
        strict=bool(bot.c.get('preserve_source_coverage'))
        basket_source=[copy.deepcopy(p) for ps in groups.values() for p in ps
                       if p['source']==leader and p.get('_event_key')==key]
        scale.setdefault('members',{}).update({cid:r['token'] for cid,r in required.items()})
        event_c=bot.event_config(key)
        candidate_ids={r['condition'] for r,_,_ in candidates}
        from .basket_guard import profit_taken_tokens
        profit_taken=profit_taken_tokens(state,key,leader)
        rows=[]
        for cid,r in required.items():
            if str(r['token']) in profit_taken:continue
            pos=state['positions'].get(cid)
            sources=[p for p in groups.get(cid,[]) if p['source'] in r['sources'] and str(p['asset'])==r['token']]
            if {p['source'] for p in sources}!=r['sources']:
                return blocked('event_incomplete','required_source_leg_missing', 'source_leg_check',cid,r['token'],
                    [dict(condition=c,token=x['token'],sources=sorted(x['sources'])) for c,x in required.items()],
                    {'sourceNamesPresent':sorted({p['source'] for p in sources}),'sourceNamesRequired':sorted(r['sources'])})
            source_qty=sum(number(p.get('size',0)) for p in sources)
            adding=bool(pos and pos['status']=='open' and pos['token']==r['token'])
            from .copy import accepted_buy_excess,logical_position_quantity
            logical_held=logical_position_quantity(state,pos) if adding else 0.
            target=scale['factor']*source_qty-logical_held
            if adding and abs(scale['factor']*source_qty-pos.get('minimum_sale_target',-1))<1e-8:continue
            unwind_reentry=bool(pos and pos['status']=='sold'
                                and pos.get('sale_reason')=='event combination incomplete; unwind'
                                and source_qty>.05
                                and key not in state.get('manual_event_exits',{}))
            rotating=bool(pos and pos['status']=='sold' and pos.get('rotation_token')==r['token'] and pos.get('sale_reason') in ('source exit','source partial exit','event budget rebalance'))
            confirmed_reentry=bool(activity_reentry and cid==seed_condition and
                                   pos and pos.get('status')=='sold')
            source_reentry=bool(pos and pos['status']=='sold' and pos.get('sale_reason') in ('source exit','source partial exit','event budget rebalance','event combination incomplete; unwind')
                                and (event_c['_continuing_event'] or confirmed_reentry) and source_qty>.05
                                and key not in state.get('manual_event_exits',{}))
            rotating=rotating or source_reentry or unwind_reentry
            if pos:
                if adding and scale['factor']*source_qty-logical_held<=1e-8:continue
                if not adding and not rotating:
                    return blocked('event_incomplete','existing_position_cannot_be_added_or_rotated','existing_position_check',cid,r['token'],
                        checks={'positionStatus':pos.get('status'),'sameToken':pos.get('token')==r['token'],'adding':adding,'rotating':rotating})
            from .copy import levels
            from .api import MarketUnavailable
            try:asks=levels(bot.event_book(r['token'],key),'asks')
            except MarketUnavailable:
                return blocked('event_unavailable','market_book_unavailable','book_check',cid,r['token'],checks={'bookAvailable':False})
            from .copy import buy_minimum_met
            if cid in bot.pending() or (hasattr(bot,'active') and bot.active(cid)):
                counts['event_awaiting_execution']+=1
                return True
            if (not adding and cid not in candidate_ids and not unwind_reentry) or state.get('entry_retry_after',{}).get(cid,0)>time.time():
                return blocked('event_incomplete','required_leg_candidate_missing_or_in_retry_backoff','candidate_check',cid,r['token'],
                    checks={'candidatePresent':cid in candidate_ids,'adding':adding,'unwindReentry':unwind_reentry,
                            'entryNoRetry':False,'retryAfter':state.get('entry_retry_after',{}).get(cid,0)})
            sources=[p for p in groups.get(cid,[]) if p['source'] in r['sources'] and str(p['asset'])==r['token']]
            if {p['source'] for p in sources}!=r['sources']:
                return blocked('event_incomplete','required_source_leg_changed_during_preflight','source_recheck',cid,r['token'],
                    checks={'sourceNamesPresent':sorted({p['source'] for p in sources}),'sourceNamesRequired':sorted(r['sources'])})
            m=bot.api.market(cid);book=bot.event_book(r['token'],key)
            row,reason=candidate(m,sources,book,dict(event_c,_entry_quantity=target,_existing_add=adding),time.time())
            if not row:
                return blocked('event_'+reason,'candidate_rejected: '+str(reason),'candidate_validation',cid,r['token'],
                    checks={'candidateAccepted':False,'sourceQuantity':source_qty,'targetQuantity':target,'bestAsk':asks[0][0] if asks else None})
            if not buy_minimum_met(row['quantity'],book,row['avg_price']):
                return blocked('event_minimum','buy_quantity_below_exchange_minimum','exchange_minimum_check',cid,r['token'],
                    checks={'quantity':row.get('quantity'),'averagePrice':row.get('avg_price'),'minimumMet':False})
            row=copy.deepcopy(row);row.pop('rank',None)
            full_source_target=scale['factor']*source_qty
            prior_excess=accepted_buy_excess(state,pos) if adding else 0.
            row['source_target_quantity']=full_source_target
            row['minimum_buy_excess']=max(0.,max(0.,(pos['quantity'] if adding else 0.)+
                float(row.get('quantity',0))-full_source_target)-prior_excess)
            if (source_reentry or unwind_reentry) and pos.get('rotation_token')!=r['token']:
                bot.store.commit('ROTATION',dict(condition=cid,token=r['token']))
            row.update(opened_at=time.time(),event_key=key,event_source=leader,event_scale_record=copy.deepcopy(scale),mark_value=None,mark_gross=None)
            # SignalWatch builds these source rows from confirmed TRADE BUY
            # activity. That fill is already the entry proof; a second wallet
            # positions request immediately before posting the live order only
            # adds latency and can lag the confirmed trade.
            row['source_trade_confirmed']=bool(sources) and all(
                p.get('_source_activity_only') and p.get('_activity_last_buy_at')
                for p in sources)
            if activity_reentry and cid==seed_condition:
                row['confirmed_activity_reentry']=True
            if strict:row['basket_source']=basket_source
            if rotating:row['rotation']=True
            if adding:row['source_add_sizes']={leader:source_qty}
            rows.append(row)
        if not rows:
            if state.get('event_scales',{}).get(key)!=scale:
                bot.store.commit('EVENT_SCALE',dict(event_key=key,event_scale_record=scale))
            counts['event_no_action']+=1
            return True
        entries={p['condition']:p for p in bot.store.opened()}
        entries.update({cid:p.get('row',p) for cid,p in bot.pending().items()})
        if hasattr(bot,'active'):
            for order in bot.active():entries.setdefault(order['condition'],order['row'])
        for cid in bot.reservations():entries.setdefault(cid,state['positions'][cid])
        entries.update({p['condition']:p for p in rows})
        if hasattr(bot,'account'):bot.account()
        before_orders=set(state.get('live_orders',{}))
        before_positions={cid:p.get('quantity') for cid,p in state.get('positions',{}).items()}
        bot.event_execution_reason=None
        bot.execute_event(rows,key)
        started=set(state.get('live_orders',{}))!=before_orders or any(before_positions.get(cid)!=p.get('quantity') for cid,p in state.get('positions',{}).items())
        reason=getattr(bot,'event_execution_reason',None) or state.get('event_coverage_waiting',{}).get(key)
        counts['event_started' if started else (reason.split(':',1)[0] if reason else 'event_deferred')]+=1
        return True
    finally:
        bot._source_watch_suspended=previous
        if busy is not None:bot.busy=busy
