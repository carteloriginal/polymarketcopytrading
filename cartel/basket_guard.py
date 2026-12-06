"""Validate source token ratios and display actual settlement coverage."""
import itertools
import math
import time


def enabled(bot):
    return bool(bot.c.get('preserve_source_coverage'))


def _number(value):
    value=float(value)
    if not math.isfinite(value) or value<0:raise ValueError('invalid basket number')
    return value


def profit_taken_tokens(state,key,leader):
    """Only bot profit-taking exits are exempt; never manual/source exits."""
    return {str(p['token']) for p in state['positions'].values()
            if p.get('event_key')==key and p.get('event_source')==leader
            and p.get('status')=='sold' and
            str(p.get('sale_reason','')).startswith(('bid>=99c','bid>=99.5c'))}


def assess(source, held, purchases, factor, price_blocked=(), retired_tokens=(), diagnostic=None, allow_deficits=False):
    """Check token proportions; source historic prices do not constrain buys."""
    from .identity import market_condition
    factor=_number(factor)
    if not factor or not source:raise ValueError('missing basket scale/source')
    legs={}
    for p in source:
        token=str(p['asset']);qty=_number(p['size'])
        if token in legs:raise ValueError('invalid source basket')
        side=p.get('outcomeIndex')
        if side not in (0,1):raise ValueError('unknown binary outcome')
        if p.get('_event_unverified'):raise ValueError('unverified event')
        legs[token]=(market_condition(p['conditionId']),side,qty)
    expected={(str(r['token'])) for p in source for r in p.get('_event_legs',[])}
    if not expected or expected!=set(legs):raise ValueError('incomplete source basket')
    own={t:0. for t in legs};cost=0.
    for p in list(held)+list(purchases):
        token=str(p['token']);qty=_number(p['quantity'])
        if token not in own:
            if qty>.010001 and token not in retired_tokens:raise ValueError('foreign basket holding')
            continue
        own[token]+=qty;cost+=_number(p['debit'])
    excess={}
    for p in list(held)+list(purchases):
        token=str(p['token'])
        excess[token]=excess.get(token,0)+_number(p.get('minimum_buy_excess',0))
    for token,(_,_,qty) in legs.items():
        if token in price_blocked:continue
        target=qty*factor
        tolerance=max(.010001,target*.05)
        mismatch=max(0 if allow_deficits else target-own[token],own[token]-target-excess.get(token,0))
        if mismatch>tolerance:
            if diagnostic is not None:
                diagnostic.update(token=token,source_quantity=qty,factor=factor,
                                  target=target,held=sum(float(p['quantity']) for p in held if str(p['token'])==token),
                                  planned=sum(float(p['quantity']) for p in purchases if str(p['token'])==token),
                                  after=own[token],minimum_excess=excess.get(token,0))
            if own[token]>target and excess.get(token,0)>tolerance:
                return 'copy_quantity_below_minimum'
            return 'event_ratio_mismatch'
    return None


def check(bot,key,rows,purchases,live=False):
    if not enabled(bot):return True
    rows=list(rows);purchases=list(purchases)
    diagnostic={};source=[];held=[];model=None;price_blocked=set();scale={}
    try:
        scale=bot.store.state.get('event_scales',{}).get(key) or rows[0]['event_scale_record']
        leader=scale['source']
        if live:
            wallet=dict(bot.traders).get(leader)
            if not wallet:raise ValueError('missing source wallet')
            started=time.time()
            from .identity import market_condition
            conditions={market_condition(r['condition']) for r in rows}
            conditions.update(market_condition(p['condition']) for p in bot.store.opened() if p.get('event_key')==key)
            snapshot=getattr(bot,'_basket_source_snapshot',None)
            if snapshot and snapshot[:2]==(key,leader) and 0<=started-snapshot[2]<=5:
                # Reuse the final source recheck from this execution attempt,
                # not a background or persisted snapshot. Avoid a third HTTP scan.
                source=snapshot[3]
            else:
                source=bot.api.positions(wallet,conditions=sorted(conditions))
            if time.time()-started>60:raise ValueError('source snapshot expired')
            source=[p for p in source if p.get('_event_key')==key and float(p['size'])>.05]
            # Preserve the exact final snapshot for a bounded plan rebuild.
            bot._entry_recheck_snapshot=(key,leader,started,source)
        else:
            source=rows[0].get('basket_source',[])
        held=[dict(p) for p in bot.store.opened() if p.get('event_key')==key]
        from .copy import accepted_buy_excess
        for p in held:
            p['minimum_buy_excess']=accepted_buy_excess(bot.store.state,p)
        model=coverage_model(source)
        bot.store.state.setdefault('event_coverage_models',{})[key]=model or {}
        from .copy import levels,buy_minimum_met,minimum_add_quantity
        purchased={str(p['token']) for p in purchases}
        price_blocked=profit_taken_tokens(bot.store.state,key,leader)
        for p in source:
            token=str(p['asset'])
            if token in purchased:continue
            from .api import MarketUnavailable
            try:book=bot.event_book(token,key)
            except MarketUnavailable:
                if not held:raise
                book={'asks':[],'bids':[]}
                price_blocked.add(token)
            asks=levels(book,'asks')
            own=sum(h['quantity'] for h in held if str(h['token'])==token)
            prior_excess=sum(h.get('minimum_buy_excess',0) for h in held if str(h['token'])==token)
            logical_own=max(0.,own-prior_excess)
            target=scale['factor']*float(p['size'])
            deficit=target-logical_own
            if deficit<0 and not levels(book,'bids'):
                # Cannot sell without a buyer. Permit sibling buys while the
                # actual retained cost remains included in the event budget.
                # This is a preflight exception, not a persisted waiver of sales.
                for h in held:
                    if str(h['token'])==token:
                        h['minimum_buy_excess']=max(h.get('minimum_buy_excess',0),-deficit)
            # A confirmed exchange-minimum buy may exceed the ratio target.
            # Recalculate that allowance against this fresh source snapshot;
            # the candidate's earlier source size can differ by a few shares.
            if asks and deficit>1e-8 and not buy_minimum_met(deficit,book,asks[0][0]):
                min_qty=minimum_add_quantity(deficit,book,asks[0][0])
                planned_qty=sum(float(x['quantity']) for x in purchases if str(x['token'])==token)
                rounding_slack=max(.02,min_qty*.03)
                has_minimum_uplift=any(str(x['token'])==token and x.get('minimum_order_applied') for x in purchases)
                if has_minimum_uplift and planned_qty>0 and planned_qty<=min_qty+rounding_slack:
                    total_excess=max(0.,own+planned_qty-target)
                    incremental=max(0.,total_excess-prior_excess)
                    for purchase in purchases:
                        if str(purchase['token'])==token:
                            purchase['minimum_buy_excess']=max(float(purchase.get('minimum_buy_excess',0)),incremental)
        # Only the bot's verified previous opposite side may be awaiting exit.
        # Arbitrary holdings and missing source legs remain blocking.
        from .identity import market_condition
        retired=set();source_tokens={str(p['asset']) for p in source}
        for p in held:
            if p.get('event_source')!=leader or str(p['token']) in source_tokens:continue
            cid=market_condition(p['condition'])
            siblings=[r for r in source if market_condition(r['conditionId'])==cid]
            if not siblings:continue
            from .copy import array
            ids=set(map(str,array(bot.api.market(p['condition'])['clobTokenIds'])))
            if len(ids)==2 and str(p['token']) in ids and any(str(r['asset']) in ids-{str(p['token'])} for r in siblings):
                retired.add(str(p['token']))
        reason=assess(source,held,purchases,scale['factor'],price_blocked,retired,diagnostic,
                      allow_deficits=bool(live and held))
    except (ValueError,KeyError,TypeError,IndexError) as exc:
        reason='event_coverage_unavailable: '+str(exc)
    waiting=bot.store.state.setdefault('event_coverage_waiting',{})
    details=bot.store.state.setdefault('event_coverage_diagnostics',{})
    if reason:
        from .identity import market_condition
        checks=dict(coverageVerified=bool(model),sourceLegCount=len(source),heldLegCount=len(held),
                    plannedLegCount=len(purchases),ratio=scale.get('factor') if 'scale' in locals() else None,
                    priceBlockedTokens=sorted(price_blocked) if 'price_blocked' in locals() else [])
        expanded=dict(stage='ratio_and_coverage_check',event=key,reason=reason,
            marketConditions=sorted({market_condition(p.get('conditionId',p.get('condition',''))) for p in list(source)+held+list(purchases)}),
            requiredPositions=[dict(condition=p.get('conditionId'),marketCondition=market_condition(p.get('conditionId','')),
                                     token=str(p.get('asset','')),source=p.get('source'),size=p.get('size')) for p in source],
            heldPositions=[dict(condition=p.get('condition'),marketCondition=market_condition(p.get('condition','')),
                                token=str(p.get('token','')),quantity=p.get('quantity')) for p in held],
            plannedPositions=[dict(condition=p.get('condition'),marketCondition=market_condition(p.get('condition','')),
                                   token=str(p.get('token','')),quantity=p.get('quantity'),debit=p.get('debit')) for p in purchases],
            failedTokenCheck=diagnostic,checks=checks)
        import json
        expanded_text=json.dumps(expanded,sort_keys=True,separators=(',',':'),default=str)
        if len(expanded_text)>6000:expanded_text=expanded_text[:5980]+'...TRUNCATED'
        if waiting.get(key)!=reason or details.get(key)!=diagnostic:
            getattr(bot,'error_logger',lambda message:None)('EVENT basket blocked | '+expanded_text)
        details[key]=diagnostic
        bot.store.state.setdefault('event_incomplete_diagnostics',{})[key+'|ratio_and_coverage_check']=expanded_text
        waiting[key]=reason
        for intent in bot.store.state.get('event_intents',{}).values():
            if intent.get('event_key')==key:intent['reason']=reason
        bot.store.save()
        return False
    waiting.pop(key,None)
    details.pop(key,None)
    return True


def coverage_model(source):
    """Verified payout identities; never infer exhaustive outcomes from holdings."""
    from .identity import market_condition
    if not source or any(p.get('_event_unverified') for p in source):return None
    legs={}
    for p in source:
        if p.get('outcomeIndex') not in (0,1):return None
        legs[str(p['asset'])]=(market_condition(p['conditionId']),p['outcomeIndex'])
    exclusive=all(p.get('_event_exclusive') for p in source)
    if exclusive:
        conditions=set(source[0].get('_event_conditions',[]))
        if not conditions or any(set(p.get('_event_conditions',[]))!=conditions for p in source):return None
        if not {c for c,_ in legs.values()}<=conditions:return None
    else:
        conditions={c for c,_ in legs.values()}
        if len(conditions)>12:return None
    return dict(legs=legs,conditions=sorted(conditions),exclusive=exclusive,checked_at=time.time())


def covered_event_keys(state):
    from .market_event import event_is_stopped
    result=set()
    for key,model in state.get('event_coverage_models',{}).items():
        if event_is_stopped(key,state.get('manual_event_exits',{})):continue
        if not 0<=time.time()-model.get('checked_at',0)<=300:continue
        positions=[p for p in state.get('positions',{}).values() if p.get('event_key')==key and p.get('status')=='open' and p.get('quantity',0)>0]
        if len(positions)<2:continue
        try:
            cost=sum(_number(p['debit']) for p in positions)
            legs=model['legs'];conditions=model['conditions']
            if not cost or any(str(p['token']) not in legs for p in positions):continue
            scenarios=({c:c==winner for c in conditions} for winner in conditions) if model['exclusive'] else (
                dict(zip(conditions,values)) for values in itertools.product((False,True),repeat=len(conditions)))
            if all(sum(_number(p['quantity']) for p in positions
                       if outcome[legs[str(p['token'])][0]]==(legs[str(p['token'])][1]==0))+1e-8>=cost
                   for outcome in scenarios):result.add(key)
        except (ValueError,KeyError,TypeError):continue
    return result
