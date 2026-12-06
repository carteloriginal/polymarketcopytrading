"""Scenario analysis for explicitly verified, exhaustive, exclusive YES outcomes.

Not an executor. Prices must include conservative fees/slippage; callers must
validate event rules and all outcomes before using a plan for trading.
"""
import math


def coverage_plan(quantities, unit_costs, net_cost, cash, event_budget=None):
    """Find the cheapest common payout floor maximizing worst outcome PnL.

    net_cost is buys+fees minus realized proceeds for the WHOLE event.
    With no event budget, only currently available cash limits additions.
    Continuous quantities are diagnostic: exchange minimums/depth require a
    fresh feasibility check after rounding, never silent rounding upward.
    """
    if not quantities or len(quantities)!=len(unit_costs):
        raise ValueError('Complete outcome vectors required')
    values=[*quantities,*unit_costs,net_cost,cash]+([] if event_budget is None else [event_budget])
    if not all(math.isfinite(x) for x in values):raise ValueError('Non-finite inputs')
    if min(quantities)<0 or min(unit_costs)<=0 or max(unit_costs)>1 or cash<0 or (event_budget is not None and event_budget<0):
        raise ValueError('Invalid quantities, prices or budget')
    budget=cash if event_budget is None else max(0,min(cash,event_budget-net_cost))
    def spend(floor):return sum(max(0,floor-q)*p for q,p in zip(quantities,unit_costs))
    low=min(quantities);high=max(quantities)+budget/min(unit_costs)+1
    for _ in range(100):
        mid=(low+high)/2
        if spend(mid)<=budget:low=mid
        else:high=mid
    floors=[min(quantities),low]+[q for q in quantities if spend(q)<=budget]
    floor=max(floors,key=lambda x:(x-net_cost-spend(x),-spend(x)))
    buys=[max(0,floor-q) for q in quantities];cost=spend(floor)
    return dict(add_quantities=buys,additional_cost=cost,
                scenario_pnl=[q+b-net_cost-cost for q,b in zip(quantities,buys)],
                worst_pnl=floor-net_cost-cost,guaranteed_positive=floor-net_cost-cost>1e-8)
