"""Apply the copy coefficient assigned remotely to this bot instance."""
import math
import time
import uuid


class TraderScaleWaiting(ValueError):
    """The server has not provided a usable coefficient yet."""


def configured_multiplier(bot, leader):
    """Return the shared instance ratio for any currently assigned trader."""
    assigned=bot.c.get('assigned_traders') or ([bot.c.get('assigned_trader')]
                                                if bot.c.get('assigned_trader') else [])
    wallet=str(dict(bot.traders).get(leader,'')).lower()
    for item in assigned:
        if (leader==item.get('name') or
                (wallet and wallet==str(item.get('wallet','')).lower())):
            value=item.get('multiplier',bot.c.get('ratio'))
            if value is not None:return float(value)
    # A removed trader may still own open positions. Keep managing those
    # positions with their journaled coefficient, while source_entry_allowed()
    # prevents any new entry from that removed assignment.
    store=getattr(bot,'store',None)
    if wallet and store is not None:
        saved=store.state.get('trader_scales',{}).get(wallet)
        try:
            value=float(saved.get('factor')) if saved else None
            if value is not None and math.isfinite(value) and value>0:return value
        except (TypeError,ValueError):pass
    for scale in getattr(getattr(bot,'store',None),'state',{}).get('event_scales',{}).values():
        if scale.get('source')!=leader:continue
        try:
            value=float(scale.get('factor'))
            if math.isfinite(value) and value>0:return value
        except (TypeError,ValueError):pass
    return None


def multiplier_confirmed(bot, leader, record):
    """Whether a legacy automatically seeded scale has a copied position."""
    if not record:return False
    if record.get('manual_multiplier') or not record.get('seeded_from_first_market'):
        return True
    if record.get('seeded_trade_confirmed'):
        return True
    event_key=record.get('seed_event_key')
    if not event_key:return False
    store=bot.store if hasattr(bot,'store') else bot
    leader_key=str(leader).lower()
    for pos in list(store.state.get('positions',{}).values())+store.state.get('closed_positions',[]):
        if pos.get('event_key')!=event_key:continue
        source_names=[pos.get('event_source'),*pos.get('sources',[])]
        if any(str(name).lower()==leader_key for name in source_names if name):
            return True
    return False


def shared_scale(bot, leader):
    """Persist and return the exact coefficient assigned by remote settings."""
    wallet=dict(bot.traders).get(leader)
    if not wallet:raise ValueError('trader ratio: source wallet missing')
    ratio=configured_multiplier(bot,leader)
    if ratio is None:return None
    if not math.isfinite(ratio) or ratio<=0:
        raise ValueError('trader ratio: invalid server coefficient')
    wallet=wallet.lower()
    saved=bot.store.state.get('trader_scales',{}).get(wallet)
    if saved and saved.get('manual_multiplier') and abs(float(saved.get('factor',0))-ratio)<1e-12:
        return dict(saved)
    record=dict(id=uuid.uuid4().hex,wallet=wallet,source=leader,factor=ratio,
                created_at=time.time(),anchor_condition=None,fixed_multiplier=True,
                manual_multiplier=True)
    bot.store.commit('TRADER_SCALE',record)
    return record


def attach_scale(bot, leader, scale, shared=None, *, event_key=None, seed_budget=None):
    """Attach the remote source coefficient to the event's quantity targets."""
    if shared is None:
        shared=shared_scale(bot,leader)
    if shared is None:
        raise TraderScaleWaiting('trader ratio: the server has not assigned a copy coefficient')
    scale.update(trader_scale_id=shared['id'],trader_scale_record=dict(shared),
                 trader_scale_initial=True)
    return scale
