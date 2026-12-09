"""Source-ratio basket sizing and target refresh for live event copying."""
import math
import time
import uuid


def source_rows(holdings,key,leader,*,allow_empty=False):
    rows={p['conditionId']:p for name,ps in holdings if name==leader for p in ps
          if p.get('_event_key')==key and float(p['size'])>.05}
    if not rows:
        if allow_empty:return {}
        raise ValueError('event scale: no source positions')
    required={(leg['condition'],str(leg['token'])) for p in rows.values() for leg in p.get('_event_legs',[])}
    if not required or not required<={(cid,str(p['asset'])) for cid,p in rows.items()}:
        raise ValueError('event scale: incomplete source basket')
    if any(p.get('_event_unverified') for p in rows.values()):
        raise ValueError('event scale: unverified source basket')
    return rows


def initial_scale(bot,key,leader,groups):
    rows=source_rows([(leader,[p for ps in groups.values() for p in ps if p['source']==leader])],key,leader)
    from .trader_scale import TraderScaleWaiting,attach_scale,shared_scale
    shared=shared_scale(bot,leader)
    if shared is None:
        raise TraderScaleWaiting('trader ratio: the server has not assigned a copy coefficient')
    factor=float(shared['factor'])
    if not math.isfinite(factor) or factor<=0:
        raise ValueError('trader ratio: invalid server coefficient')
    record=dict(source=leader,factor=factor,base_factor=factor,basis='fixed_multiplier',
                initial_budget=None,budget_policy='fixed_multiplier',multiplier_locked=True,
                budget_source_sizes={cid:float(p['size']) for cid,p in rows.items()},
                members={cid:str(p['asset']) for cid,p in rows.items()},
                copy_change_at=time.time())
    return attach_scale(bot,leader,record,shared,event_key=key)


def update_scales(bot,holdings,stamp,event_keys=None):
    """Refresh basket targets from source quantities using the server ratio."""
    from .trader_scale import configured_multiplier
    names={name for name,_ in holdings}
    waiting=bot.store.state.setdefault('event_budget_waiting',{})
    for key,scale in list(bot.store.state.get('event_scales',{}).items()):
        if event_keys is not None and key not in event_keys:continue
        leader=scale.get('source')
        if leader not in names:continue
        if stamp<scale.get('budget_snapshot_at',0):continue
        from .market_event import event_is_stopped
        if event_is_stopped(key,bot.store.state.get('manual_event_exits',{})):continue
        positions={p['condition']:p for p in bot.store.opened() if p.get('event_key')==key}
        if not positions:continue
        if hasattr(bot,'active') and any(o.get('row',{}).get('event_key')==key for o in bot.active()):continue
        if any(p.get('row',p).get('event_key')==key for p in bot.pending().values()):continue
        try:
            if not 0<=time.time()-stamp<=180:raise ValueError('stale source snapshot')
            rows=source_rows(holdings,key,leader,allow_empty=event_keys is not None and key in event_keys)
            ratio=configured_multiplier(bot,leader)
            if ratio is None or not math.isfinite(float(ratio)) or float(ratio)<=0:
                raise ValueError('server copy coefficient is unavailable')
            ratio=float(ratio)
            sizes={cid:float(p['size']) for cid,p in rows.items()}
            members=dict(scale.get('members',{}),**{cid:str(p['asset']) for cid,p in rows.items()})
            changed=(sizes!=scale.get('budget_source_sizes') or
                     abs(ratio-float(scale.get('factor',ratio)))>1e-12 or
                     members!=scale.get('members',{}))
            observe_copy_change(bot,key,rows,stamp)
            if changed:
                record=dict(scale,base_factor=ratio,factor=ratio,basis='fixed_multiplier',
                            initial_budget=None,budget_policy='fixed_multiplier',
                            multiplier_locked=True,budget_source_sizes=sizes,
                            budget_snapshot_at=stamp,members=members)
                bot.store.commit('EVENT_BUDGET_SCALE',dict(event_key=key,event_scale_record=record))
            waiting.pop(key,None)
            if not hasattr(bot,'_event_source_snapshots'):bot._event_source_snapshots={}
            bot._event_source_snapshots[key]=(leader,stamp,list(rows.values()))
        except Exception as exc:
            reason=str(exc)[:200]
            if waiting.get(key)!=reason:
                getattr(bot,'error_logger',lambda _:None)('EVENT source update waiting | '+key+' | '+reason)
            waiting[key]=reason


def observe_copy_change(bot,key,rows,stamp):
    """Only a change between two recent complete snapshots opens a buy window."""
    observations=bot.store.state.setdefault('event_copy_observations',{})
    sizes={cid:(str(p['asset']),round(float(p['size']),6)) for cid,p in rows.items()}
    previous=observations.get(key,{})
    if stamp<=previous.get('at',0):return
    before={k:tuple(v) for k,v in previous.get('sizes',{}).items()}
    changed=bool(before) and before!=sizes and 0<stamp-previous['at']<=180
    observations[key]=dict(at=stamp,sizes=sizes,
                           change_at=stamp if changed else previous.get('change_at',0))


def copy_window_open(bot,row):
    """Apply the configured source-change window without limiting trade size."""
    window=float(bot.c.get('event_copy_window_seconds',0) or 0)
    if window<=0 or not row.get('event_key'):return True
    observed=bot.store.state.get('event_copy_observations',{}).get(row['event_key'],{})
    changed_at=float(observed.get('change_at',0) or 0)
    return changed_at>0 and 0<=time.time()-changed_at<=window
