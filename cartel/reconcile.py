"""Pure quantity reconciliation shared by planning, execution and display.

No API calls or mutations. Minimum-buy excess is an upper-band allowance,
not an extra target to buy and not permission to retain a fully exited leg.
"""
from dataclasses import dataclass
from decimal import Decimal, ROUND_DOWN
import math
import time


# A close-all may leave a fractional remainder too small to trade. This is a
# dust classification only; it is not a limit on inventory reconciliation.
INVENTORY_DUST_THRESHOLD = 0.10


class InventoryWait(RuntimeError):
    """Exchange inventory has not caught up with the bot's confirmed ledger."""
    def __init__(self, token, expected, actual, operation, condition=None):
        self.token=str(token)
        self.condition=condition
        self.expected=float(expected)
        self.actual=float(actual)
        self.operation=str(operation)
        super().__init__(f'{operation}: token balance pending reconciliation; expected={expected:.6f}, actual={actual:.6f}')


def record_inventory_wait(store, event_key, condition, wait):
    """Persist a visible retry task; routine balance lag is not an execution error."""
    state=store.state
    waits=state.setdefault('inventory_waits',{})
    previous=waits.get(condition,{})
    waits[condition]=dict(event_key=event_key,token=wait.token,expected=wait.expected,
        actual=wait.actual,operation=wait.operation,first_seen=previous.get('first_seen',time.time()),
        checked_at=time.time(),reason='inventory_wait')
    intent=state.get('event_intents',{}).get(condition)
    if intent:intent['reason']='inventory_wait'
    store.save()


def clear_inventory_wait(store, condition):
    changed=store.state.get('inventory_waits',{}).pop(condition,None) is not None
    intent=store.state.get('event_intents',{}).get(condition)
    if intent and intent.get('reason')=='inventory_wait':
        intent.pop('reason',None);intent.pop('required_quantity',None);changed=True
    if changed:
        store.save()


@dataclass(frozen=True)
class Delta:
    target: float
    held: float
    buy: float
    sell: float
    allowance: float


def quantity_delta(target, held, allowance=0.):
    values=tuple(float(x) for x in (target,held,allowance))
    if any(not math.isfinite(x) or x<0 for x in values):
        raise ValueError('Invalid reconciliation quantity')
    target,held,allowance=values
    allowance=min(held,allowance) if target>0 else 0.
    buy=max(0.,target-held)
    if buy<=max(.010001,target*.05):buy=0.
    sell=max(0.,float(Decimal(str(held))-Decimal(str(target))-Decimal(str(allowance))))
    if sell<.01-1e-8:sell=0.
    return Delta(target,held,buy,sell,allowance)


def sell_quantity(desired, held):
    """Never sell more than the excess; round down to signing precision."""
    desired=float(desired);held=float(held)
    if not all(math.isfinite(v) and v>=0 for v in (desired,held)):
        raise ValueError('Invalid sell quantity')
    return float(Decimal(str(min(desired,held))).quantize(Decimal('.01'),rounding=ROUND_DOWN))


def active_event_orders(state, key):
    if not key:return ()
    return tuple(o for o in state.get('live_orders',{}).values()
                 if not o.get('done') and
                 (o.get('row',{}).get('event_key') or
                  state.get('positions',{}).get(o.get('condition'),{}).get('event_key'))==key)


def verified_snapshot(state,key,stamp,now,max_age=60):
    scale=state.get('event_scales',{}).get(key,{})
    return bool(stamp is not None and 0<=now-stamp<=max_age
                and scale.get('budget_snapshot_at')==stamp
                and 'budget_source_sizes' in scale
                and key not in state.get('event_budget_waiting',{}))


def event_diagnostics(state):
    """Read-only, secret-free plan view for logs and offline incident analysis."""
    from .copy import accepted_buy_excess
    positions=state.get('positions',{})
    result={}
    for key,scale in state.get('event_scales',{}).items():
        held={cid:p for cid,p in positions.items() if p.get('event_key')==key and p.get('status')=='open'}
        orders=active_event_orders(state,key)
        if not held and not orders:continue
        targets=state.get('event_source_targets',{}).get(key)
        if targets is None:
            targets={cid:{'target_quantity':scale['factor']*size}
                     for cid,size in scale.get('budget_source_sizes',{}).items()}
        legs=[]
        for cid in sorted(set(held)|set(targets)):
            pos=held.get(cid,{})
            if cid not in held and positions.get(cid,{}).get('status') in ('settled','sold'):
                # Closed legs can still have explicit re-entry intents.
                if cid not in state.get('event_intents',{}):continue
            target=targets.get(cid,{}).get('target_quantity',0)
            delta=quantity_delta(target,pos.get('quantity',0),accepted_buy_excess(state,pos))
            order_rows=[{'side':o.get('side'),'quantity':o.get('quantity',0),
                         'accounted':o.get('accounted',0),'status':o.get('status','unknown')}
                        for o in orders if o.get('condition')==cid]
            intent=state.get('event_intents',{}).get(cid,{})
            legs.append(dict(condition=cid,held=round(delta.held,6),target=round(delta.target,6),
                buy=round(delta.buy,6),sell=round(delta.sell,6),minimum_excess=round(delta.allowance,6),
                reason=intent.get('reason') or ('order' if order_rows else 'sell' if delta.sell else 'buy' if delta.buy else 'aligned'),
                orders=order_rows))
        result[key]=dict(factor=scale.get('factor'),legs=legs,
                         source_wait=state.get('event_budget_waiting',{}).get(key))
    return result


def log_reconciliation(bot):
    """One diagnostic per changed event; never request extra exchange data."""
    import json
    diagnostics=event_diagnostics(bot.store.state)
    previous=getattr(bot,'_reconciliation_diagnostics',{})
    for key,plan in diagnostics.items():
        if previous.get(key)!=plan:
            getattr(bot,'error_logger',lambda _:None)('RECONCILE | '+key+' | '+json.dumps(plan,sort_keys=True))
    bot._reconciliation_diagnostics=diagnostics
