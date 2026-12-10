"""Portfolio copy settings, shared state and display helpers for live execution."""
from __future__ import annotations
import collections
import copy
from contextlib import contextmanager
from datetime import datetime, timezone
import fcntl
import json
import logging
from logging.handlers import RotatingFileHandler
import math
import os
from pathlib import Path
import re
import shutil
import sys
import threading
import time
import yaml
import requests
from .api import PublicAPI, StaleBook, MarketUnavailable, array, number, timestamp

VERSION = 1


def prune_runtime_log_archives(path):
    """Keep only runtime.log and its single .1 archive for this bot."""
    path=Path(path)
    for archive in path.parent.glob(path.name+'.*'):
        suffix=archive.name[len(path.name)+1:]
        if suffix.isdigit() and int(suffix)>1:
            try:archive.unlink()
            except OSError:pass


def material_rebalance(quantity, price=None):
    """Ignore differences of <=5 shares OR <=$1 (excluding fees)."""
    return quantity > 5 + 1e-8 and (price is None or quantity * price > 1 + 1e-8)


def addition_needed(target, own):
    from .reconcile import quantity_delta
    return quantity_delta(target,own).buy>0


def buy_minimum_met(quantity, book, price):
    """Market BUY amounts are USD; do not impose the resting share minimum."""
    return quantity>0 and quantity*price+1e-8>=1


def minimum_add_quantity(deficit, book, price):
    # Respect both the marketable BUY dollar floor and the exchange's share
    # minimum. Keep this uplift separate from source_target_quantity so later
    # additions continue to follow the trader's actual position size.
    minimum_cash=1/price if price>0 else float('inf')
    minimum_cash=math.ceil(minimum_cash*100-1e-8)/100
    minimum_shares=max(0.,number(book.get('min_order_size',5)))
    return max(deficit,minimum_cash,minimum_shares)


def minimum_sale_quantity(desired, held, book):
    # SELL has a share minimum, not the marketable BUY dollar minimum.
    if desired<=.010001:return 0.
    return min(held,max(desired,number(book.get('min_order_size',5))))


def accepted_buy_excess(state, pos):
    """Recover minimum-order and price-improvement excess from confirmed fills."""
    # The persisted position amount is cumulative across all confirmed fills.
    # An individual order's allowance must not replace that cumulative value.
    if pos.get('minimum_buy_excess') is not None:
        return max(0.,number(pos.get('minimum_buy_excess',0)))
    target=pos.get('source_target_quantity')
    for fill in pos.get('fills',[]):
        order=state.get('live_orders',{}).get(fill.get('order_id'),{})
        if order.get('side')!='BUY':continue
        order_target=order.get('row',{}).get('source_target_quantity')
        if order_target is not None:target=max(float(target or 0),float(order_target))
    return max(0.,number(pos.get('quantity',0))-number(target)) if target is not None else 0.


def logical_position_quantity(state, pos):
    """Shares attributable to source ratio, excluding exchange-minimum uplift."""
    return max(0.,number(pos.get('quantity',0))-accepted_buy_excess(state,pos))


def wallet_text(value):
    # Older YAML could decode an unquoted 0x address as an integer;
    # JSON then serializes that dictionary key as a decimal string.
    if isinstance(value, int) or (isinstance(value,str) and value.isdecimal()):
        return '0x'+format(int(value),'040x')
    return str(value).lower()


def display_trader_name(value, hidden=False):
    """Return a display-only label without exposing names or wallet addresses."""
    name=' '.join(str(value or '').split())
    if not hidden or not name:return name
    return 'Anon'


def normalize_excluded(state):
    state['excluded_sources']={wallet_text(w):dict(x,wallet=wallet_text(w))
        for w,x in state.get('excluded_sources',{}).items()}


def load_settings(path, license_config=None, *, standalone=False):
    path = Path(path).resolve()
    raw = yaml.safe_load(path.read_text()) or {}
    if not isinstance(raw,dict):raise ValueError('Config must be a YAML mapping')
    local_entry_settings={'limit_entry_enabled','limit_entry_timeout_seconds',
                          'limit_entry_price_offset_cents','limit_entry_market_move_cents',
                          'stale_entry_max_price_drop_cents'}
    local_language_setting={'interface_language'}
    local_display_settings={'hide_traders'}
    mode=str(raw.get('mode','service')).strip().lower()
    if mode not in ('service','standalone') or standalone!=(mode=='standalone'):
        raise ValueError('Set mode to service or standalone and use the matching startup path')
    if standalone:
        allowed={'mode','instance','trader_wallet','trader_name','ratio',
                 }|local_entry_settings|local_language_setting|local_display_settings
        unknown=set(raw)-allowed
        if unknown:raise ValueError('Unsupported standalone settings: '+', '.join(sorted(map(str,unknown))))
        instance_no=raw.get('instance',1)
        if isinstance(instance_no,bool) or not isinstance(instance_no,int) or instance_no<1:
            raise ValueError('instance must be a positive integer')
        wallet=str(raw.get('trader_wallet','')).strip().lower()
        name=str(raw.get('trader_name','')).strip() or wallet
        try:ratio=float(raw.get('ratio'))
        except (TypeError,ValueError):raise ValueError('standalone mode requires a numeric ratio') from None
        if not re.fullmatch(r'0x[0-9a-f]{40}',wallet):raise ValueError('standalone mode requires trader_wallet as a 0x address')
        if not math.isfinite(ratio) or not .001<=ratio<=100:raise ValueError('ratio must be between 0.001 and 100')
        remote={
            'trader':{'wallet':wallet,'name':name},'ratio':ratio,
            'marketCategories':[{'code':'other','enabled':True,'keywords':[],'tagTerms':[]}],
            'marketFilters':{'other':True},'copyCombos':True,
        }
        license_config=remote
    else:
        unknown=set(raw)-({'mode','instance'}|local_entry_settings|local_language_setting|local_display_settings)
        if unknown:
            raise ValueError('Service mode YAML supports only mode and instance; remove: '+', '.join(sorted(map(str,unknown))))
        instance_no=raw.get('instance')
        if isinstance(instance_no,bool) or not isinstance(instance_no,int) or instance_no<1:
            raise ValueError('service mode requires a positive instance number')
    # Trading policy is server-owned in service mode. Standalone keeps only
    # the source wallet and copy ratio needed to operate without that service.
    c={
        'instance_no':instance_no,
        'interface_language':raw.get('interface_language','ru'),
        'hide_traders':raw.get('hide_traders',False),
        'preserve_source_coverage':True,'hold_until_resolution_events':[],
        'max_spread':.05,'buy_spread_filter':False,'poll_seconds':5,
        'limit_entry_seconds':0,'limit_entry_enabled':False,
        'limit_entry_timeout_seconds':120,'limit_entry_price_offset_cents':2,
        'limit_entry_market_move_cents':2,'stale_entry_max_price_drop_cents':20,
        'live_max_slippage':.02,
        'follow_source_changes':True,'follow_source_additions':True,
        'copy_event_combinations':True,'copy_both_outcomes':True,
        'source_watch_seconds':5,
        'activity_poll_seconds':5,
        'event_copy_window_seconds':0,
        'auto_merge':True,'auto_redeem':False,
    }
    if license_config is not None:
        from .license import apply_instance_config
        apply_instance_config(c, license_config)
    enabled=raw.get('limit_entry_enabled',False)
    if not isinstance(enabled,bool):raise ValueError('limit_entry_enabled must be boolean')
    c['limit_entry_enabled']=enabled
    if not isinstance(c['hide_traders'],bool):raise ValueError('hide_traders must be boolean')
    for key,default,minimum,maximum in (
        ('limit_entry_timeout_seconds',120,1,3600),
        ('limit_entry_price_offset_cents',2,1,100),
        ('limit_entry_market_move_cents',2,1,100),
        ('stale_entry_max_price_drop_cents',20,0,100),
    ):
        value=number(raw.get(key,default))
        if not value.is_integer() or not minimum<=value<=maximum:
            raise ValueError(f'{key} must be an integer from {minimum} to {maximum}')
        c[key]=int(value)
    c['limit_entry_seconds']=c['limit_entry_timeout_seconds'] if enabled else 0
    from .i18n import LANGUAGES, set_locale
    interface_language=str(c.get('interface_language','ru')).split('-',1)[0].lower()
    if interface_language not in LANGUAGES:raise ValueError('Unsupported interface_language')
    c['interface_language']=set_locale(interface_language)
    c['event_copy_window_seconds']=number(c['event_copy_window_seconds'])
    if not 0<=c['event_copy_window_seconds']<=3600:raise ValueError('Invalid event_copy_window_seconds')
    for k in ('max_spread', 'poll_seconds'):
        c[k] = number(c[k])
        if c[k] <= 0:
            raise ValueError(k + ' must be positive')
    c.pop('min_gain',None) # Obsolete source-profit gate; ignore legacy configurations.
    c.pop('stake_by_price',None) # Obsolete price tiers never affect sizing.
    c.setdefault('preserve_source_coverage',True)
    c['source_watch_seconds']=number(c.get('source_watch_seconds',5))
    if c['source_watch_seconds']<=0:raise ValueError('source_watch_seconds must be positive')
    if c['max_spread'] >= 1:
        raise ValueError('Invalid price limits')
    if c['poll_seconds'] < 5:
        raise ValueError('Invalid polling interval')
    c['live_max_slippage']=number(c.get('live_max_slippage',.02))
    if not 0<=c['live_max_slippage']<=.1:raise ValueError('live_max_slippage must be between 0 and 0.10')
    # Redemption remains disabled in this build and is never controlled by YAML.
    for key,default in dict(redeem_interval_seconds=30,redeem_confirmations=12,
                            redeem_max_gas_pol=.1,redeem_max_failures=3).items():
        c[key]=number(c.get(key,default))
        if c[key]<=0:raise ValueError(key+' must be positive')
    for key in ('redeem_confirmations','redeem_max_failures'):
        if c[key]!=int(c[key]):raise ValueError(key+' must be an integer')
        c[key]=int(c[key])
    c.setdefault('follow_source_changes', False)
    if not isinstance(c['follow_source_changes'], bool):
        raise ValueError('follow_source_changes must be boolean')
    c['limit_entry_seconds'] = number(c.get('limit_entry_seconds',0))
    if c['limit_entry_seconds'] < 0:
        raise ValueError('limit_entry_seconds must be nonnegative')
    assigned=c.get('assigned_trader',{})
    if license_config is not None:
        assigned_traders=c.get('assigned_traders') or ([assigned] if assigned else [])
        if not assigned_traders or any(not item.get('wallet') or not item.get('name')
                                       for item in assigned_traders):
            raise ValueError('License did not assign a trader to this instance')
        c['traders']=[dict(name=item['name'],wallet=item['wallet'],
                           multiplier=item.get('multiplier',assigned.get('multiplier')))
                      for item in assigned_traders]
    else:
        c['traders']=[] # Offline maintenance utilities never select a trader.
    c.pop('entry_price_tolerance',None)
    c.pop('continuing_entry_price_tolerance',None)
    return c


def market_end(m):
    # Optional metadata only. Trading eligibility never depends on it.
    value = m.get('endDate') or m.get('end_date')
    if not value:return None
    try:return timestamp(value)
    except (ValueError, TypeError, OverflowError):return None


def polymarket_market_url(event_key=None, market_slug=None):
    """Build a public Polymarket URL from a real slug, never an internal basket key."""
    from .market_event import split_basket_key
    def valid_slug(value):
        return isinstance(value,str) and bool(re.fullmatch(r'[a-z0-9]+(?:-[a-z0-9]+)*',value.strip().lower()))
    parent,group_slug=split_basket_key(event_key)
    parent=str(parent or '').strip().lower()
    slug=str(market_slug or group_slug or '').strip().lower()
    if parent.startswith(('market:','combo:')):parent=''
    if valid_slug(parent):
        url='https://polymarket.com/event/'+parent
        if valid_slug(slug):url+='/'+slug
        return url
    if valid_slug(slug):return 'https://polymarket.com/market/'+slug
    return None


def eligible_market(m, now, c):
    from .market_filters import market_filter_enabled, market_filter_key
    categories=c.get('market_categories') if isinstance(c,dict) else None
    if not isinstance(categories,list) or not categories:return 'market_category_catalog_unavailable'
    filter_key=market_filter_key(m,categories)
    allowed={item.get('code') for item in categories if isinstance(item,dict) and item.get('enabled') is True}
    if filter_key not in allowed:return 'market_category_unknown'
    if not market_filter_enabled(m, c):return 'market_filter_disabled'
    if m.get('closed') or not m.get('active') or not m.get('acceptingOrders'):
        return 'not_open'
    return None


def preliminary_filter(ps, now, c):
    # Only cheap, unambiguous exclusions. Opposite-side detection already ran.
    if all(p.get('redeemable') is True for p in ps):
        return 'already_resolved'
    return None


def fee_schedule(m):
    if m.get('feesEnabled') is False:
        return 0., 1.
    s = m.get('feeSchedule') or {}
    rate, exponent = number(s['rate']), number(s['exponent'])
    if not 0 <= rate <= 1 or not 0 <= exponent <= 5:
        raise ValueError('Unsupported fee schedule')
    return rate, exponent


def fee_per_share(price, rate, exponent):
    return rate * (price * (1-price)) ** exponent


def levels(book, side):
    rows = [(number(r['price']), number(r['size'])) for r in book.get(side, [])]
    if any(not 0 < p < 1 or q < 0 for p, q in rows):
        raise ValueError('Invalid book levels')
    return sorted([(p, q) for p, q in rows if q > 0], reverse=side == 'bids')


def buy_plan(book, budget, cap, rate, exponent):
    """All-or-nothing cash-budget quote using visible ask depth and fees."""
    remaining = budget; qty = cost = fees = 0.; fills = []
    for p, available in levels(book, 'asks'):
        if p > cap + 1e-9:
            break
        unit_fee = fee_per_share(p, rate, exponent)
        q = min(available, remaining / (p+unit_fee))
        cost += q*p; fees += q*unit_fee; qty += q
        fills.append(dict(price=p, quantity=q))
        remaining -= q*(p+unit_fee)
        if remaining <= 1e-8:
            return dict(quantity=qty, cost=cost, fees=fees, debit=cost+fees,
                        avg_price=cost/qty, fills=fills)
    return None  # Never turn a $1 allocation into an unreported partial bet.


def quantity_buy_plan(book, qty, cap, rate, exponent):
    remaining=qty;cost=fees=0.;fills=[]
    if qty<=0:return None
    for price,size in levels(book,'asks'):
        if price>cap+1e-9:break
        take=min(size,remaining);cost+=take*price
        fees+=take*fee_per_share(price,rate,exponent)
        fills.append(dict(price=price,quantity=take));remaining-=take
        if remaining<=1e-8:
            return dict(quantity=qty,cost=cost,fees=fees,debit=cost+fees,avg_price=cost/qty,fills=fills)
    return None


def liquidation(book, qty, rate, exponent):
    value = 0.; remaining = qty
    for p, size in levels(book, 'bids'):
        q = min(size, remaining)
        value += q * (p-fee_per_share(p, rate, exponent)); remaining -= q
        if remaining <= 1e-8:
            return value
    return None


def sellable_bid_quantity(book, desired, floor):
    """Return the quantity currently executable above the configured sell floor."""
    remaining=max(0.,float(desired));available=0.
    for price,size in levels(book,'bids'):
        if price+1e-9<float(floor):break
        take=min(remaining,float(size))
        available+=take;remaining-=take
        if remaining<=1e-8:break
    return available


def hedged_markets(positions):
    """Ignore residual dust <=0.05 tokens, then check simultaneous sides."""
    sides = collections.defaultdict(set)
    for p in positions:
        if number(p.get('size', 0)) <= 0.05:
            continue
        if not p.get('conditionId') or not p.get('asset'):
            raise ValueError('Incomplete source portfolio; cannot assess hedging')
        sides[p['conditionId']].add(str(p['asset']))
    return sorted(cid for cid, assets in sides.items() if len(assets) > 1)


def one_sided(holdings, *, allow_event_combinations=False):
    """Block conflicting holdings globally, including hedges below price filters."""
    groups = collections.defaultdict(list)
    for trader, positions in holdings:
        for p in positions:
            raw_size=p.get('size')
            if raw_size is None:
                raise ValueError('Source position has null size; refusing basket selection '
                    f"(condition={p.get('conditionId') or p.get('condition_id') or 'unknown'}, "
                    f"token={p.get('asset') or p.get('token_id') or 'unknown'}, source={trader})")
            if number(raw_size) <= 0.05:
                continue
            if not p.get('conditionId') or not p.get('asset'):
                raise ValueError('Incomplete source portfolio; refusing selection')
            groups[p['conditionId']].append(dict(p, source=trader))
    good, blocked = {}, set()
    for cid, ps in groups.items():
        if len({str(p['asset']) for p in ps}) != 1 or any(p.get('_event_unverified') or (p.get('_event_hedged') and not allow_event_combinations) for p in ps):
            blocked.add(cid)
        else:
            good[cid] = ps
    return good, blocked


def source_price_ceiling(positions,c):
    """Legacy source prices do not cap execution."""
    return 1.0


def buy_spread_ceiling(book,c):
    """Maximum executable buy price consistent with the current best bid."""
    asks,bids=levels(book,'asks'),levels(book,'bids')
    if not asks:return None
    if not c.get('buy_spread_filter',True):return 1.0
    if not bids:return None
    ask,bid=asks[0][0],bids[0][0]
    if bid>ask or ask-bid>c['max_spread']+1e-9:return None
    return bid+c['max_spread']


def candidate(m, ps, book, c, now, *, maker=False):
    reason = eligible_market(m, now, c)
    if reason:
        return None, reason
    from .source_data import category
    market_category=category(m)
    gate=c.get('_fresh_entries')
    if gate and not c.get('_continuing_event'):
        wallets=c.get('_source_wallets',{})
        ps=[p for p in ps if gate.allowed(wallets.get(p['source']),p.get('_event_key'),now)]
        if not ps:return None,'old_entry_filtered'
    token = str(ps[0]['asset'])
    ids = array(m.get('clobTokenIds', [])); outcomes = array(m.get('outcomes', []))
    if token not in ids or len(ids) != len(outcomes):
        return None, 'token_mismatch'
    asks, bids = levels(book, 'asks'), levels(book, 'bids')
    if not asks or (c.get('buy_spread_filter',True) and not bids):
        return None, 'empty_book'
    ask, bid = asks[0][0], bids[0][0] if bids else 0.
    target=c.get('_entry_quantity')
    assigned=c.get('assigned_trader',{})
    ratio=c.get('_entry_ratio',assigned.get('multiplier'))
    if ratio is None and ps:
        ratio=next((p.get('copy_ratio') for p in ps if p.get('copy_ratio') is not None),None)
    if ratio is not None:
        ratio=number(ratio)
    if target is None:
        leader=assigned.get('name')
        if assigned.get('multiplier') is None:
            return None,'trader_ratio_waiting'
        # Each assigned trader is copied at the same instance ratio. A market
        # row may contain matching positions from several traders; size against
        # their combined source holdings while retaining per-source attribution.
        source_positions=ps
        source_quantity=sum(number(p.get('size',0)) for p in source_positions)
        ratio=number(assigned.get('multiplier',1.))
        target=source_quantity*ratio
    if target is None or ratio is None:return None,'trader_ratio_waiting'
    if c.get('buy_spread_filter',True) and bid > ask:
        return None, 'crossed_book'
    if c.get('buy_spread_filter',True) and ask-bid > c['max_spread'] + 1e-9:
        return None, 'spread'
    supporters = ps
    price_ceiling=buy_spread_ceiling(book,c)
    source_target=target
    ratio_target=target
    if target is not None:
        target=minimum_add_quantity(target,book,ask)
    minimum_order_applied=bool(ratio_target is not None and target>ratio_target+1e-8)
    rate, exp = fee_schedule(m)
    budget = 0.
    plan = quantity_buy_plan(book,target,price_ceiling,0 if maker else rate,exp)
    if plan is None and c.get('_continuing_event'):
        available=sum(q for price,q in asks if price<=price_ceiling)
        if buy_minimum_met(min(target,available),book,ask):
            plan=quantity_buy_plan(book,min(target,available),price_ceiling,0 if maker else rate,exp)
    if plan is None:
        return None, 'insufficient_ask_depth'
    if target is not None:budget=math.ceil(plan['debit']*100-1e-8)/100
    sources = sorted({p['source'] for p in supporters})
    source_size=sum(number(p.get('size',0)) for p in supporters)
    # Entry price is informational only; quantity and copy ratio come from
    # source size. Some fresh Polymarket positions have avg_price=null, so do
    # not fail an otherwise valid copy or fabricate a price for those rows.
    known_prices=[]
    for p in supporters:
        price=p.get('avgPrice',p.get('avg_price'))
        if price is not None:
            known_prices.append((p['source'],number(p.get('size',0)),number(price)))
    gain=min((bid-price for _,_,price in known_prices),default=0.)
    known_size=sum(size for _,size,_ in known_prices if size>0)
    source_entry_price=(sum(size*price for _,size,price in known_prices if size>0)/known_size
                        if known_size>0 else None)
    source_avg={}
    for name in sources:
        rows=[(size,price) for source,size,price in known_prices if source==name and size>0]
        total=sum(size for size,_ in rows)
        if total>0:source_avg[name]=sum(size*price for size,price in rows)/total
    from .market_filters import market_filter_key
    row = dict(checked_at=now,condition=m['conditionId'], token=token, title=m['question'], category=market_category,
               market_filter_key=market_filter_key(m,c.get('market_categories')),
               slug=m['slug'], outcome=outcomes[ids.index(token)], end=market_end(m),
               sources=sources, source_sizes={name:sum(number(p.get('size',0)) for p in supporters if p['source']==name) for name in sources}, current_source_count=len({p['source'] for p in ps}), source_avg=source_avg,
               source_entry_price=source_entry_price,
               source_price_ceiling=source_price_ceiling(supporters,c),
               entry_budget=budget, copy_ratio=ratio, gain=gain, spread=ask-bid, bid=bid, rate=rate, exponent=exp,
               scheduled_end=m.get('endDate') or m.get('end_date'), **plan)
    # Persist source identity with each candidate. Display names can be
    # shortened or differ between a configured profile and activity feed;
    # cross-bot ownership is keyed by wallet, never by display name.
    wallets=c.get('_source_wallets') or {t['name']:t.get('wallet','') for t in c.get('traders',[])}
    row['source_wallets']={name:str(wallets.get(name) or next(
        (p.get('proxyWallet') or p.get('proxy_wallet') for p in supporters
         if p.get('source')==name and (p.get('proxyWallet') or p.get('proxy_wallet'))),''
    )).lower() for name in sources
        if wallets.get(name) or any(p.get('source')==name and
            (p.get('proxyWallet') or p.get('proxy_wallet')) for p in supporters)}
    row['market_condition']=m.get('market_condition',m['conditionId'])
    if target is not None:row['target_quantity']=target
    if source_target is not None:
        row['source_target_quantity']=source_target
        row['minimum_buy_excess']=max(0,target-source_target)
        row['ratio_target_quantity']=ratio_target
        row['minimum_order_applied']=minimum_order_applied
    if c.get('copy_event_combinations'):
        event_sources=[p for p in supporters if p.get('_event_key')]
        if event_sources:
            row['event_key']=event_sources[0]['_event_key']
            row['event_requirements']=[dict(leg,source=p['source']) for p in event_sources
                                       for leg in p.get('_event_legs',[])]
    # Market duration is optional metadata and does not affect copy priority.
    row['rank'] = (-len(sources), not (0.20 <= ask <= 0.75),
                   ask-bid, -gain, row['condition'])
    return row, None


def pending_limit_entry(c,row,book,*,rotation=False):
    """Create a fixed-price maker entry with source-price and timeout triggers."""
    asks=levels(book,'asks')
    if not asks:return None
    from decimal import Decimal,ROUND_FLOOR
    ask=asks[0][0]
    tick=Decimal(str(book.get('tick_size','.01')))
    raw_limit=ask-c['limit_entry_price_offset_cents']/100
    limit=float((Decimal(str(raw_limit))/tick).to_integral_value(rounding=ROUND_FLOOR)*tick)
    if limit<=0:return None
    now=time.time()
    return dict(condition=row['condition'],token=row['token'],rotation=rotation,
        budget=row['entry_budget'],sources=row['sources'],row=row,limit=limit,
        initial_ask=ask,
        market_trigger_price=ask+c['limit_entry_market_move_cents']/100,
        created_at=now,deadline=now+c['limit_entry_timeout_seconds'])


def annotate_buy_progress(state,condition):
    """Snapshot the whole position deficit, not the size of this order."""
    pos=state['positions'][condition]
    actions=state.get('recent_actions',[])
    if not actions or actions[-1].get('condition')!=condition:return
    action=actions[-1]
    if action['kind'] not in ('BUY','BUY_ADD','BUY_FILL'):return
    intent=state.get('event_intents',{}).get(condition,{})
    target=None
    if intent.get('token')==pos['token']:
        target=intent.get('target_quantity')
    if target is None:
        scale=state.get('event_scales',{}).get(pos.get('event_key'),{})
        size=pos.get('source_sizes',{}).get(scale.get('source'))
        if size is not None and scale.get('factor') is not None:target=scale['factor']*size
    if target is not None:
        remaining=max(0.,target-pos['quantity'])
        action['remaining_to_buy']=0. if remaining<=max(.010001,target*.05) else remaining


class Store:
    """Fsynced event journal + atomic snapshot; replay events after crash/restart."""
    JOURNAL_MAX_BYTES = 10 * 1024 * 1024

    def __init__(self, root, balance):
        self.root = Path(root); self.root.mkdir(parents=True, exist_ok=True)
        # Activity polling, the UI loop and order reconciliation can all append
        # to this journal. Serialize sequence allocation, reduction and fsync.
        self._commit_lock = threading.RLock()
        self.state_path = self.root/'state.json'; self.journal = self.root/'trades.jsonl'
        self.state = dict(version=VERSION, seq=0, initial=balance, cash=balance,
                          realized=0., positions={})
        if self.state_path.exists():
            self.state = json.loads(self.state_path.read_text())
            if self.state.get('version') != VERSION:
                raise ValueError('Unsupported state version')
        self.state.setdefault('combo_tracking',{})
        self.state.setdefault('combo_positions',{})
        self.state.setdefault('combo_orders',{})
        self.state.setdefault('combo_decisions',{})
        for journal in (self.journal.with_name('trades.jsonl.1'), self.journal):
            if not journal.exists():continue
            # Only a final torn write is repairable; never silently reset trades.
            with journal.open('rb+') as f:
                offset = 0
                for line in f:
                    if not line.endswith(b'\n'):
                        f.truncate(offset); break
                    e = json.loads(line)
                    if e['seq'] > self.state['seq']:
                        self.apply_record(e)
                    offset += len(line)
        normalize_excluded(self.state)
        if self.state['seq'] == 0:
            self.commit('INIT', dict(balance=balance))
        else:
            self.save()

    def remember_event_scale(self,key,record):
        saved=self.state.setdefault('event_scales',{}).setdefault(key,dict(record))
        if saved['source']!=record['source'] or ('base_factor' not in saved and abs(saved['factor']-record['factor'])>1e-10):
            raise ValueError('Event scale cannot change after the first purchase')
        saved.setdefault('members',{}).update(record.get('members',{}))
        for cid,token in saved['members'].items():
            pos=self.state['positions'].get(cid)
            if pos and pos['token']==token:
                pos['event_key']=key;pos['event_source']=saved['source']

    def apply(self, e):
        s = self.state
        if e['seq'] != s['seq']+1:
            raise ValueError('Journal sequence gap; refusing to invent state')
        p = e['data']
        display_order=position_layout(self.opened(),getattr(self,'display_config',{}),time.time())
        old_number=next((i+1 for i,x in enumerate(display_order) if x is not None and x['condition']==p.get('condition')),None)
        if e['type'] == 'INIT':
            s.update(initial=p['balance'], cash=p['balance'])
        elif e['type'] == 'ENTRY_WAIT':
            notices=s.setdefault('entry_wait_notices',{})
            changed=notices.get(p['event_key'])!=p['reason']
            if changed:notices[p['event_key']]=p['reason']
            recent=s.setdefault('recent_actions',[])
            duplicate=next((item for item in reversed(recent)
                if item.get('kind')=='ENTRY_WAIT' and
                item.get('event_key')==p.get('event_key') and
                0<=e['at']-item.get('at',0)<=5),None)
            existing=next((item for item in reversed(recent)
                if item.get('kind')=='ENTRY_WAIT' and
                item.get('event_key')==p.get('event_key') and
                item.get('skip_reason')==p.get('skip_reason')),None)
            if duplicate:
                # Parallel entry paths can report the same cash refusal: the
                # basket preflight has the useful cash/ratio detail, while a
                # legacy path may append a generic message milliseconds later.
                # Keep one visible skip and prefer the more informative form.
                if p.get('skip_reason') and not duplicate.get('skip_reason'):
                    duplicate.update(at=e['at'],text=p['text'])
                    for key in ('market_title','source_entry_price','skip_reason','condition','token','sources','market_slug'):
                        if p.get(key) is not None:duplicate[key]=p[key]
            elif existing:
                new_title=str(p.get('market_title') or '')
                old_title=str(existing.get('market_title') or '')
                readable=lambda value: bool(value) and not value.lower().startswith(('basket:','market:')) and not re.fullmatch(r'(?:0x)?[0-9a-f]{24,}|[0-9]{24,}',value,re.I)
                if readable(new_title) and not readable(old_title):
                    existing.update(text=p['text'],market_title=new_title)
                    for key in ('source_entry_price','condition','token','sources','market_slug'):
                        if p.get(key) is not None:existing[key]=p[key]
            elif changed or not any(item.get('kind')=='ENTRY_WAIT' and
                                    item.get('event_key')==p.get('event_key') and
                                    item.get('skip_reason')==p.get('skip_reason')
                                    for item in recent):
                action=dict(at=e['at'],kind='ENTRY_WAIT',text=p['text'])
                for key in ('market_title','event_key','source_entry_price','skip_reason','condition','token','sources','market_slug'):
                    if p.get(key) is not None:action[key]=p[key]
                recent.append(action)
                s['recent_actions']=s['recent_actions'][-100:]
        elif e['type'] == 'ENTRY_SKIP_TERMINAL':
            skipped=s.setdefault('skipped_source_events',{})
            skipped[p['key']]=dict(at=e['at'],event_key=p.get('event_key'),
                                   wallet=p.get('wallet'),reason=p.get('reason'))
            if len(skipped)>10000:
                for old in sorted(skipped,key=lambda key:skipped[key].get('at',0))[:len(skipped)-10000]:
                    skipped.pop(old,None)
        elif e['type'] == 'ENTRY_SKIP_REOPEN':
            s.setdefault('skipped_source_events',{}).pop(p['key'],None)
            if p.get('clear_activity_proof'):
                s.setdefault('activity_proofs',{}).pop(p['clear_activity_proof'],None)
            s['recent_actions']=[action for action in s.get('recent_actions',[])
                if not (action.get('kind')=='ENTRY_WAIT'
                    and action.get('event_key')==p.get('event_key')
                    and action.get('skip_reason')==p.get('skip_reason'))]
            if p.get('event_key'):
                s.setdefault('entry_wait_notices',{}).pop(p['event_key'],None)
        elif e['type'] == 'RESUME_EVENT':
            s.setdefault('manual_event_exits',{}).pop(p['event_key'],None)
            s.setdefault('manual_resume_events',{})[p['event_key']]=e['at']+900
        elif e['type'] == 'SINGLE_LAST_MARKET':
            s['single_last_market']=p
        elif e['type'] == 'SOURCE_LAST_MARKET':
            s.setdefault('source_last_markets',{})[p['wallet']]=p
        elif e['type'] == 'ACTIVITY_CURSOR':
            s.setdefault('activity_cursors',{})[p['wallet']]=p['record']
        elif e['type'] == 'COMBO_TRACK':
            s.setdefault('combo_tracking',{})[p['key']]=dict(p,updated_at=e['at'])
        elif e['type'] == 'COMBO_DECISION':
            s.setdefault('combo_decisions',{})[p['dedupe_key']]=dict(p,at=e['at'])
            # A source SELL with no locally copied combo is normal: there is
            # nothing in our inventory to close. Keep the durable dedupe
            # decision, but don't render it as an error or a phantom position.
            if p.get('status') != 'IGNORED_UNTRACKED_SELL':
                s.setdefault('recent_actions',[]).append(dict(at=e['at'],kind='COMBO',
                    combo=True,condition=p.get('condition_id'),text=p['text'],status=p.get('status')))
                s['recent_actions']=s['recent_actions'][-100:]
        elif e['type'] == 'SOURCE_PURCHASE_OBSERVED':
            # This records a source activity notification, not a confirmed fill
            # on the bot's account. Keep it separate from BUY/position state.
            observations=s.setdefault('source_purchase_observations',{})
            key=str(p.get('key') or '')
            if not key:
                raise ValueError('Observed source purchase is missing its id')
            observations.setdefault(key,dict(p,observed_at=e['at']))
            if len(observations)>10000:
                for old in sorted(observations,key=lambda item:
                                  observations[item].get('observed_at',0))[:len(observations)-10000]:
                    observations.pop(old,None)
        elif e['type'] == 'ACTIVITY_PROOF':
            s.setdefault('activity_proofs',{})[p['key']]=p['first']
            s['activity_proofs']={k:v for k,v in s['activity_proofs'].items() if v>=e['at']-86400}
        elif e['type'] == 'MARKET_FOUND':
            s.setdefault('announced_entry_events',{})[p['announcement_key']]=e['at']
            action_kind='POSITION_ADD_FOUND' if p.get('position_add') else 'MARKET_FOUND'
            action=dict(at=e['at'],kind=action_kind,text=p['text'],sources=p['sources'],
                        announcement_key=p['announcement_key'])
            for key in ('market_title','event_key','source_entry_price','source_target_quantity',
                        'condition','market_slug','token','outcome'):
                if p.get(key) is not None:action[key]=p[key]
            recent=s.setdefault('recent_actions',[])
            old=next((item for item in reversed(recent) if item.get('kind')==action_kind and
                (item.get('announcement_key')==p['announcement_key'] or
                 (not p.get('position_add') and item.get('event_key')==p.get('event_key')) or
                 (not p.get('position_add') and p.get('event_key') and p.get('market_title') and
                  item.get('text','').startswith(str(p['market_title'])+' | '+str(p['event_key'])+' |')))),None)
            if old:
                old.update({key:value for key,value in action.items() if key!='at'})
            else:
                recent.append(action)
            s['recent_actions']=recent[-100:]
        elif e['type'] == 'UNBLOCK_SOURCE':
            s.setdefault('excluded_sources',{}).pop(wallet_text(p['wallet']),None)
        elif e['type'] == 'BLOCK_SOURCE':
            s.setdefault('excluded_sources', {})[wallet_text(p['wallet'])] = dict(p, wallet=wallet_text(p['wallet']), detected_at=e['at'])
        elif e['type'] == 'PENDING':
            s.setdefault('pending', {})[p['condition']] = p
            # A fresh durable intent supersedes a prior retry cooldown. This
            # is essential for the one-time limit -> market fallback path.
            s.setdefault('entry_retry_after',{}).pop(p['condition'],None)
        elif e['type'] in ('EVENT_REBALANCE_PAUSE','EVENT_REBALANCE_RESUME'):
            # Compatibility only: old journal records no longer affect trading.
            s.pop('event_rebalance_pauses',None)
        elif e['type'] == 'TRADER_SCALE':
            s.setdefault('trader_scales',{})[p['wallet']]=dict(p)
        elif e['type'] in ('EVENT_BUDGET_SCALE','EVENT_SCALE_RESTORE'):
            record=p['event_scale_record'];old=s['event_scales'][p['event_key']]
            if old['source']!=record['source']:
                raise ValueError('Event scale cannot change source trader')
            s['event_scales'][p['event_key']]=dict(record)
            # Scale and its outstanding targets are one journal transaction.
            # Execution rechecks must not leave targets from the previous scan.
            sizes=record.get('budget_source_sizes')
            if sizes is not None:
                for cid,intent in list(s.get('event_intents',{}).items()):
                    if intent['event_key']!=p['event_key']:continue
                    target=record['factor']*sizes.get(cid,0)
                    pos=s['positions'].get(cid,{})
                    own=(logical_position_quantity(s,pos) if pos.get('status')=='open' else 0.)
                    if target-own<=1e-8:
                        del s['event_intents'][cid];continue
                    changed=abs(target-intent['target_quantity'])>1e-8
                    intent.update(target_quantity=target,checked_at=record.get('budget_snapshot_at',e['at']))
                    if changed:intent['reason']='target_changed'
                s.setdefault('event_source_targets',{})[p['event_key']]={
                    cid:dict(token=record.get('members',{}).get(cid),target_quantity=record['factor']*size)
                    for cid,size in sizes.items()}
        elif e['type'] == 'EVENT_SCALE_RESTART':
            key=p['event_key']
            if any(pos.get('event_key')==key and pos.get('status')=='open' for pos in s['positions'].values()):
                raise ValueError('Cannot restart event scale with open positions')
            s.setdefault('event_scales',{})[key]=dict(p['event_scale_record'])
        elif e['type'] == 'EVENT_SCALE':
            self.remember_event_scale(p['event_key'],p['event_scale_record'])
        elif e['type'] == 'EVENT_OWNER':
            for cid in p['conditions']:
                pos=s['positions'].get(cid)
                if pos:
                    pos['event_key']=p['event_key'];pos['event_source']=p['source']
                    pos['event_foreign_source']=p['source'] not in pos.get('sources',[])
        elif e['type'] == 'EVENT_INTENTS':
            s['event_intents']=p['intents']
            if 'event_source_targets' in p:s['event_source_targets']=p['event_source_targets']
            if 'event_coverage_models' in p:s['event_coverage_models']=p['event_coverage_models']
        elif e['type'] == 'EVENT_STATE':
            old=s.get('event_orders',{}).get(p['id'],{})
            s.setdefault('event_orders',{})[p['id']]=p
            if p['status']=='aborted':
                for cid,sizes in p.get('source_sizes',{}).items():
                    pos=s['positions'].get(cid)
                    if pos and pos['status']=='open':
                        pos['initial_quantity']=pos['quantity']
                        pos['source_sizes']=dict(sizes)
            if old.get('status')!=p['status'] and p['status']!='complete' and not p.get('no_fill'):
                order_rows=[]
                for order in p.get('orders',[]):
                    row=order.get('row') if isinstance(order.get('row'),dict) else order
                    title=str(row.get('title') or row.get('market_title') or row.get('market') or '').strip()
                    slug=str(row.get('slug') or row.get('market_slug') or '').strip()
                    if title and title not in [item[0] for item in order_rows]:order_rows.append((title,slug))
                _,group_slug=__import__('cartel.market_event',fromlist=['split_basket_key']).split_basket_key(p['event_key'])
                group_slug=str(group_slug or '').removeprefix('market:').lower()
                selected=next((item for item in order_rows if item[1].lower()==group_slug),
                              order_rows[0] if order_rows else ('',''))
                s.setdefault('recent_actions',[]).append(dict(at=e['at'],kind='EVENT',
                    event_key=p['event_key'],market_title=selected[0],market_slug=selected[1],
                    market_url=polymarket_market_url(p['event_key'],selected[1]),
                    text=p['status']+' | '+p['event_key']))
                s['recent_actions']=s['recent_actions'][-100:]
        elif e['type']=='MERGE_JOB':
            s.setdefault('merge_jobs',{})[p['id']]=p
        elif e['type']=='MERGE_DONE':
            if s.get('merge_jobs',{}).get(p['id'],{}).get('status')!='done':
                positions=[s['positions'][cid] for cid in p['conditions']]
                qty=p['quantity']
                if len(positions)!=2 or any(x['status']!='open' or qty>x['quantity']+1e-8 for x in positions):raise ValueError('Invalid merge accounting')
                gain=sum(qty/2-x['debit']*qty/x['quantity'] for x in positions)
                for pos in positions:
                    data=dict(condition=pos['condition'],quantity=qty,proceeds=qty/2,sale_fees=0.,sale_price=.5,reason='source merge',merge_internal=True)
                    self.apply(dict(e,seq=s['seq']+1,type='SELL' if qty>=pos['quantity']-1e-8 else 'PARTIAL_SELL',data=data))
                s.setdefault('merge_jobs',{})[p['id']]=dict(p,status='done')
                s.setdefault('recent_actions',[]).append(dict(at=e['at'],kind='MERGE',text=f"{qty:.6f} pairs; PnL {gain:+.2f} | {p['event_key']}"))
                s['recent_actions']=s['recent_actions'][-100:]
        elif e['type'] == 'EVENT_BUY':
            # Multi-leg events are one durable journal record, including replay.
            for row in p['rows']:
                self.apply(dict(e,seq=self.state['seq']+1,type='ADD_BUY' if row.get('source_add_sizes') else p.get('action','BUY'),data=row))
        elif e['type'] == 'CANCEL_PENDING':
            s.setdefault('pending', {}).pop(p['condition'], None)
            if p.get('retry_after'):
                s.setdefault('entry_retry_after',{})[p['condition']]=p['retry_after']
        elif e['type'] == 'ROTATION':
            pos=s['positions'][p['condition']]
            if pos['status']!='sold' or pos.get('sale_reason') not in ('source exit','source partial exit','event budget rebalance','event combination incomplete; unwind'):
                raise ValueError('Rotation requires a completed source-exit sale')
            pos['rotation_token']=p['token']
        elif e['type'] == 'BUY':
            s.setdefault('pending', {}).pop(p['condition'], None)
            if p['condition'] in s['positions']:
                old=s['positions'][p['condition']]
                event_unwind_rotation=(old.get('status')=='sold'
                    and old.get('sale_reason')=='event combination incomplete; unwind'
                    and old.get('token')==p.get('token')
                    and bool(p.get('rotation'))
                    and old.get('event_key')==p.get('event_key'))
                if not (old['status']=='sold' and old.get('rotation_token')==p['token']) and not event_unwind_rotation:
                    raise ValueError('Duplicate market in journal')
                s.setdefault('closed_positions',[]).append(dict(old))
            s['positions'][p['condition']] = dict(p, status='open',rounding_source_baseline=dict(p.get('source_sizes',{})))
            if p.get('event_scale_record'):
                self.remember_event_scale(p['event_key'],p['event_scale_record'])
            s['cash'] -= p['debit']
        elif e['type'] == 'ROUNDING_BASELINE':
            s['positions'][p['condition']]['rounding_source_baseline']=p['sizes']
        elif e['type'] == 'SOURCE_BASELINE':
            pos=s['positions'][p['condition']]
            pos['source_sizes']=p['sizes']
        elif e['type'] == 'SOURCE_SELL_ACTIVITY':
            seen=s.setdefault('source_sell_activity_ids',{})
            key=str(p.get('key') or '')
            if key:seen[key]=e['at']
            if len(seen)>20000:
                for old in sorted(seen,key=seen.get)[:len(seen)-16000]:seen.pop(old,None)
        elif e['type'] == 'SOURCE_ADD_BASELINE':
            s['positions'][p['condition']]['source_add_sizes']=p['sizes']
        elif e['type'] == 'ADD_BUY':
            pos=s['positions'][p['condition']]
            if pos['status']!='open' or pos['token']!=p['token']:
                raise ValueError('Add buy requires the existing open token')
            for key in ('quantity','cost','fees','debit'):pos[key]+=p[key]
            pos['avg_price']=pos['cost']/pos['quantity']
            pos['minimum_buy_excess']=pos.get('minimum_buy_excess',0)+p.get('minimum_buy_excess',0)
            cumulative=dict(pos.get('source_sizes',{}))
            for name,size in p['source_add_sizes'].items():
                cumulative[name]=number(cumulative.get(name,0))+number(size)
            pos['source_sizes']=cumulative
            pos['source_add_sizes']=dict(p['source_add_sizes'])
            pos['initial_quantity']=pos['quantity']
            if 'entry_fees_total' in pos:pos['entry_fees_total']+=p['fees']
            pos['mark_value']=None;pos['mark_gross']=None;pos['last_quote_value']=None
            pos['mark_refresh_pending']=True;pos['live_refresh_attempt']=0
            s['cash']-=p['debit']
            s.setdefault('recent_actions',[]).append(dict(at=e['at'],kind='BUY_ADD',
                number=old_number,condition=p['condition'],token=p['token'],quantity=p['quantity'],copy_source=pos.get('event_source'),
                fees=p.get('fees'),
                text=f"{pos.get('outcome','')} ${p['debit']:.2f} @ {p['avg_price']:.3f}; {p['quantity']:.2f} ток. | {pos['title']} | "+', '.join(pos.get('sources',[]))))
            s['recent_actions']=s['recent_actions'][-100:]
        elif e['type'] == 'PARTIAL_SELL':
            if p.get('source_target') is not None:
                s['positions'][p['condition']]['minimum_sale_target']=p['source_target']
            pos=s['positions'][p['condition']]
            qty=p['quantity']
            if pos['status']!='open' or not 0<qty<pos['quantity']:
                raise ValueError('Invalid partial sale')
            fraction=qty/pos['quantity']
            pos.setdefault('initial_quantity',pos['quantity'])
            pos.setdefault('entry_fees_total',pos.get('fees',0))
            debit=pos['debit']*fraction
            gain=p['proceeds']-debit
            pos.setdefault('partial_sales',[]).append(dict(p,at=e['at'],pnl=gain,debit=debit))
            pos['partial_pnl']=pos.get('partial_pnl',0)+gain
            pos['partial_sale_fees']=pos.get('partial_sale_fees',0)+p['sale_fees']
            for key in ('quantity','cost','fees','debit'):
                pos[key]*=1-fraction
            # Quantity changed, not the observed token price. Keep the quote
            # for display; execution values require a fresh depth calculation.
            pos['mark_value']=None;pos['mark_gross']=None
            pos['last_quote_value']=None
            pos['mark_refresh_pending']=True;pos['live_refresh_attempt']=0
            s['cash']+=p['proceeds'];s['realized']+=gain
        elif e['type'] == 'SELL':
            pos = s['positions'][p['condition']]
            if pos['status'] != 'open':
                raise ValueError('Duplicate sale')
            gain=p['proceeds']-pos['debit']
            pos.update(status='sold', sold_at=e['at'], proceeds=p['proceeds'],
                       pnl=gain+pos.get('partial_pnl',0), sale_reason=p['reason'],
                       rotation_token=p.get('rotation_token'), rotation_sources=p.get('rotation_sources',[]),
                       sale_fees=p.get('sale_fees'))
            s['cash'] += p['proceeds']; s['realized'] += gain
        elif e['type'] == 'SETTLE':
            pos = s['positions'][p['condition']]
            if pos['status'] != 'open':
                raise ValueError('Duplicate settlement')
            proceeds = pos['quantity']*p['payout']
            gain=proceeds-pos['debit']
            pos.update(status='settled', payout=p['payout'], settled_at=e['at'],
                       pnl=gain+pos.get('partial_pnl',0))
            s['cash'] += proceeds; s['realized'] += gain
        else:
            raise ValueError('Unknown journal event: '+str(e.get('type')))
        if e['type'] in ('BUY','SELL','SETTLE','PARTIAL_SELL') and not p.get('merge_internal'):
            pos=s['positions'][p['condition']]
            detail=(f"${pos['debit']:.2f} @ {pos['avg_price']:.3f}; {pos['quantity']:.2f} ток." if e['type']=='BUY' and 'avg_price' in pos
                    else f"${pos['debit']:.2f}" if e['type']=='BUY' else f"PnL {gain:+.2f}")
            if e['type']=='PARTIAL_SELL':
                detail=f"{p['quantity']:.2f} tokens; sold {100*(1-pos['quantity']/pos['initial_quantity']):.0f}% total; PnL {gain:+.2f}"
            if e['type'] in ('SELL','PARTIAL_SELL','SETTLE'):
                if e['type']=='SETTLE':exit_price=p['payout']
                else:
                    sold_qty=p['quantity'] if e['type']=='PARTIAL_SELL' else pos['quantity']
                    exit_price=p.get('sale_price')
                    if exit_price is None and sold_qty>0:
                        exit_price=(p['proceeds']+(p.get('sale_fees') or 0))/sold_qty
                if exit_price is not None:detail=f"@ {exit_price:.3f} {detail}"
            number=old_number
            if e['type']=='BUY':
                number=next(i+1 for i,x in enumerate(position_layout(self.opened(),getattr(self,'display_config',{}),e['at'])) if x is not None and x['condition']==p['condition'])
            action_sources=[pos['event_source']] if pos.get('event_source') else pos.get('sources',[])
            action_sources=list(dict.fromkeys(action_sources))
            source_suffix=(' | '+', '.join(action_sources)) if action_sources else ''
            s.setdefault('recent_actions',[]).append(dict(at=e['at'],kind=e['type'],number=number,condition=p['condition'],token=pos.get('token'),sources=action_sources,reason=p.get('reason'),
                quantity=p.get('quantity',pos['quantity']) if e['type'] in ('SELL','PARTIAL_SELL') else pos['quantity'],
                fees=p.get('fees') if e['type']=='BUY' else None,
                buy_avg_price=pos.get('avg_price') if e['type'] in ('SELL','PARTIAL_SELL') else None,
                realized_pnl=gain if e['type']!='BUY' else None,
                text=f"{pos.get('outcome','')} {detail} | {pos.get('title',p['condition'])}{source_suffix}"))
            s['recent_actions']=s['recent_actions'][-100:]
        if e['type'] in ('BUY','ADD_BUY'):annotate_buy_progress(s,p['condition'])
        s['seq'] = e['seq']

    def apply_record(self, e):
        before={r['event_key'] for r in completed_event_results(self.state)}
        self.apply(e)
        for result in completed_event_results(self.state):
            key=result['event_key']
            if key in before:continue
            signature=[result['closed_at'],result['pnl']]
            announced=self.state.setdefault('closed_event_announcements',{})
            if announced.get(key)==signature:continue
            announced[key]=signature
            pnl=result['pnl']
            lots=list(self.state['positions'].values())+self.state.get('closed_positions',[])
            totals=collections.defaultdict(float)
            closed_titles=[]
            closed_slugs=[]
            identities={p['condition'].split('|',1)[0]:p['event_key'] for p in lots if p.get('event_key')}
            for event,scale in self.state.get('event_scales',{}).items():
                for cid in scale.get('members',{}):identities.setdefault(cid.split('|',1)[0],event)
            for p in lots:
                identity=p.get('event_key') or identities.get(p['condition'].split('|',1)[0]) or event_identity(p)
                if identity==key and p['status'] in ('sold','settled'):
                    totals[(p['condition'],p.get('token'))]+=p.get('pnl',0)
                    title=p.get('title')
                    if title and title not in closed_titles:closed_titles.append(title)
                    slug=p.get('slug') or p.get('market_slug')
                    if slug and slug not in closed_slugs:closed_slugs.append(slug)
            found=next((a for a in reversed(self.state.get('recent_actions',[]))
                        if a.get('kind')=='MARKET_FOUND' and a.get('event_key')==key and a.get('market_title')),None)
            market_title=(found.get('market_title') if found else None) or (' / '.join(closed_titles) if closed_titles else None)
            market_slug=(found.get('market_slug') if found else None) or (closed_slugs[0] if closed_slugs else None)
            result.update(positions=len(totals),wins=sum(v>0 for v in totals.values()),losses=sum(v<0 for v in totals.values()))
            self.state.setdefault('recent_actions',[]).append(dict(
                at=e['at'],kind='MARKET_CLOSED',event_key=key,realized_pnl=pnl,
                market_title=market_title,market_slug=market_slug,
                text=f"PnL {pnl:+.2f} | positions {result['positions']} | wins {result['wins']} | losses {result['losses']} | {key}"))
            self.state['recent_actions']=self.state['recent_actions'][-100:]

    def commit(self, kind, data):
        with self._commit_lock:
            e = dict(seq=self.state['seq']+1, type=kind, at=time.time(), data=data)
            encoded=(json.dumps(e, separators=(',', ':'), allow_nan=False)+'\n').encode()
            previous_size=self.journal.stat().st_size if self.journal.exists() else 0
            try:
                with self.journal.open('ab') as f:
                    f.write(encoded)
                    f.flush(); os.fsync(f.fileno())
                self.apply_record(e); self.save()
            except Exception:
                # A rejected reducer event must not poison the next replay with
                # a journal sequence that was never applied.
                with self.journal.open('rb+') as f:
                    f.truncate(previous_size)
                    f.flush(); os.fsync(f.fileno())
                raise

    def save(self):
        temp = self.state_path.with_suffix('.tmp')
        with temp.open('w') as f:
            json.dump(self.state, f, separators=(',', ':'), allow_nan=False)
            f.flush(); os.fsync(f.fileno())
        os.replace(temp, self.state_path)
        # Make the checkpoint durable before discarding any journal generation.
        self.sync_directory()
        if self.journal.exists() and self.journal.stat().st_size >= self.JOURNAL_MAX_BYTES:
            os.replace(self.journal, self.journal.with_name('trades.jsonl.1'))
            self.sync_directory()
            with self.journal.open('a') as f:
                f.flush(); os.fsync(f.fileno())
            self.sync_directory()

    def sync_directory(self):
        fd = os.open(self.root, os.O_RDONLY)
        try:os.fsync(fd)
        finally:os.close(fd)

    def opened(self):
        return [p for p in self.state['positions'].values() if p['status'] == 'open']


@contextmanager
def instance_lock(root):
    root=Path(root).resolve()
    root.mkdir(parents=True, exist_ok=True)
    # Keep the process lock outside logs so a server RESET can safely replace
    # that directory without unlinking a lock held by this live process.
    lock_path=root.parent/f'.{root.name}.lock'
    with lock_path.open('a') as f:
        try:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise ValueError('Another copier already uses this state directory') from exc
        yield


RATE_LIMIT_MARKERS=('too many 429','status_code=429','error 1015','you are being rate limited','too many requests')
RATE_LIMIT_COOLDOWN=60  # seconds of reduced polling after a 429 / Cloudflare 1015
RATE_LIMIT_STATE=dict(until=0.,hits=0)


def is_rate_limited(error):
    text=str(error).lower()
    return any(marker in text for marker in RATE_LIMIT_MARKERS)


def rate_limit_active():
    return time.time()<RATE_LIMIT_STATE['until']


def temporary_network_error(message):
    """Display classification only; never changes retry or trading decisions."""
    text=str(message).lower()
    import re
    if re.search(r'\bstatus(?:_code)?\s*=\s*(?:500|502|503|504)\b',text):
        return True
    if any(marker in text for marker in ('certificate_verify_failed','certificate verify failed',
                                          'invalid signature','unauthorized','forbidden')):
        return False
    if 'temporary connection error' in text:
        return True
    # py_clob_client_v2 wraps transport failures without an HTTP status in a
    # generic PolyApiException. These are retryable network incidents, not bot
    # logic failures; keep them in the yellow network counter.
    if ('request exception!' in text or 'outcome must be reconciled by the caller' in text
        or 'unable to connect to proxy' in text or 'proxyerror' in text
        or 'remotedisconnected' in text):
        return True
    return any(marker in text for marker in (
        'unexpected_eof_while_reading','ssl eof','ssleoferror',
        'read timed out','read operation timed out','connecttimeout','readtimeout',
        'connection timed out','connection reset','connection aborted',
        'connection refused',
        'remote end closed connection','remotedisconnected',
        'temporary failure in name resolution','failed to resolve',
        'name or service not known','nodename nor servname provided',
        'network is unreachable','server disconnected'))


class RuntimeErrors(list):
    """Persist an error when observed, even during a long scan."""
    def __init__(self,report):
        super().__init__();self.report=report
    def append(self,error):
        if 'Local public API request budget busy' in str(error):
            self.report('REQUEST BUDGET WAIT: '+str(error))
            return
        if is_rate_limited(error):
            # A 429 is transient: every caller already retries on the next cycle.
            # Do not count it as a bot error and never log the Cloudflare HTML page.
            RATE_LIMIT_STATE['hits']+=1
            RATE_LIMIT_STATE['until']=time.time()+RATE_LIMIT_COOLDOWN
            head=' '.join(str(error).split())[:110]
            self.report('RATE LIMIT (429), retrying next cycle: '+head)
            return
        super().append(error);self.report(error)
    def extend(self,errors):
        for error in errors:self.append(error)


class Copier:
    def __init__(self, c, api, store):
        # Market metadata and settlement status change rarely; books stay uncached.
        from .cache import CachedAPI
        api=CachedAPI(api,market_ttl=c.get('market_cache_seconds',90),
                      settlement_ttl=c.get('settlement_cache_seconds',45))
        self.c, self.api, self.store = c, api, store
        # Upgrade state written by versions that permanently blocked entries
        # below min_copy_buy_price. Low prices are now valid; clear only those
        # legacy latches while preserving other non-retryable entry decisions.
        for cid, intent in list(store.state.get('event_intents', {}).items()):
            if intent.get('reason') == 'price_floor':
                intent.pop('reason', None)
        old_floors=store.state.pop('entry_price_floor', {})
        no_retry=store.state.setdefault('entry_no_retry', {})
        no_retry_meta=store.state.setdefault('entry_no_retry_meta', {})
        for cid, floor in old_floors.items():
            token=str((floor or {}).get('token') or '')
            if token and str(no_retry.get(cid) or '') == token:
                no_retry.pop(cid, None)
                no_retry_meta.pop(cid, None)
        for cid, meta in list(no_retry_meta.items()):
            if meta.get('reason') == 'price_floor':
                no_retry.pop(cid, None)
                no_retry_meta.pop(cid, None)
        store.state['recent_actions']=[action for action in store.state.get('recent_actions',[])
            if not (action.get('kind')=='ENTRY_WAIT' and
                    (action.get('reason')=='price_floor' or
                     'price is below the minimum buy price' in str(action.get('skip_reason') or '').lower()))]
        # Remove obsolete config holds, retaining actual manual-sale stops.
        holds=set(c.get('hold_until_resolution_events',[]))
        for key,record in list(store.state.get('manual_event_exits',{}).items()):
            if record.get('reason')=='hold until resolution' and key not in holds:
                store.state['manual_event_exits'].pop(key)
        for key in c.get('hold_until_resolution_events',[]):
            store.state.setdefault('manual_event_exits',{}).setdefault(key,dict(reason='hold until resolution',at=time.time()))
            store.state.get('manual_resume_events',{}).pop(key,None)
            store.state['event_intents']={cid:i for cid,i in store.state.get('event_intents',{}).items() if i.get('event_key')!=key}
            store.state['entry_candidates']=[r for r in store.state.get('entry_candidates',[]) if r.get('event_key')!=key]
        if c.get('copy_both_outcomes'):
            from .identity import TokenPortfolioAPI
            self.api=TokenPortfolioAPI(api,store)
        store.display_config=c
        normalize_excluded(store.state)
        if not c.get('traders') or len(c['traders'])>10:
            raise ValueError('This live robot supports between one and ten server-assigned traders per instance')
        self.assigned_traders=[dict(item) for item in c.get('assigned_traders',[])] or [
            dict(name=item['name'],wallet=item['wallet'],multiplier=item.get('multiplier'))
            for item in c['traders']]
        self.traders = [(trader['name'], api.resolve(trader)) for trader in c['traders']]
        if c.get('assigned_trader'):
            # Keep managing saved positions, but never open new events for
            # their former owners.
            for p in store.opened():
                name=p.get('event_source')
                wallet=p.get('source_wallets',{}).get(name)
                if name and wallet and name not in dict(self.traders) and wallet not in dict(self.traders).values():
                    self.traders.append((name,wallet))
        if len({w for _,w in self.traders}) != len(self.traders):
            raise ValueError('Duplicate source wallet')
        if len({n for n,_ in self.traders}) != len(self.traders):
            raise ValueError('Duplicate source name')
        selected_wallets={str(item['wallet']).lower() for item in c.get('assigned_traders',[])} or {
            str(item['wallet']).lower() for item in c.get('traders',[])}
        self._exclusive_copy_sources=[(name,wallet) for name,wallet in self.traders
                                      if wallet.lower() in selected_wallets]
        self._source_registry_checked_at=0
        # Keep wallet -> owning instance, not just a set of wallets: entry
        # filtering needs the owner for a clear diagnostic and membership
        # checks continue to work with a dict.
        self._active_copy_source_wallets={}
        self._source_registry_available=True
        self.last = dict(counts={},scanned_at=0)
        # Explicit re-admission in config overrides a legacy automatic two-sided ban.
        if c.get('follow_source_changes'):
            for name,wallet in self.traders:
                if wallet in store.state.get('excluded_sources',{}):
                    store.commit('UNBLOCK_SOURCE',dict(wallet=wallet,name=name))
        self.prune_excluded_positions()
        c['_source_wallets']=dict(self.traders)
        self._assigned_source_signature=self._source_signature(self.assigned_traders)
        from .fresh_entries import FreshEntries
        # Once a BUY is observed, do not expire it solely because an endpoint,
        # balance refresh, or basket preflight was delayed. Entry audit still
        # requires a post-start BUY and a current source position.
        c['_fresh_entries']=FreshEntries(max_age=0)

    def source_entry_allowed(self,name):
        return any(item.get('name')==name and
                   str(dict(self.traders).get(name,'')).lower()==str(item.get('wallet','')).lower()
                   for item in self.assigned_traders)

    @staticmethod
    def _source_signature(items):
        return tuple((str(item.get('wallet','')).lower(),str(item.get('name','')),
                      float(item.get('multiplier',1) or 1),
                      tuple(sorted((str(key),bool(value)) for key,value in
                                   (item.get('marketFilters') or {}).items())))
                     for item in items)

    def refresh_assigned_traders(self):
        """Apply a license config source-list change without disturbing open lots."""
        guard=self.c.get('_license_guard')
        if guard is None:return False
        remote=guard.config
        from .license import apply_instance_config
        normalized=apply_instance_config({},remote)
        assigned=[dict(item) for item in normalized['assigned_traders']]
        signature=self._source_signature(assigned)
        if signature==self._assigned_source_signature:return False

        active=[(item['name'],str(item['wallet']).lower()) for item in assigned]
        active_wallets={wallet for _,wallet in active}
        management=[]
        for pos in self.store.opened():
            names=list(dict.fromkeys(([pos['event_source']] if pos.get('event_source') else [])+
                                     list(pos.get('sources') or [])))
            for name in names:
                wallet=str((pos.get('source_wallets') or {}).get(name) or '').lower()
                if wallet and wallet not in active_wallets and all(wallet!=w for _,w in management):
                    management.append((name,wallet))

        self.assigned_traders=assigned
        self._assigned_source_signature=signature
        self.traders=active+management
        self.c['assigned_traders']=assigned
        self.c['assigned_trader']=assigned[0]
        # The instance has one shared server ratio, regardless of trader count.
        ratio=normalized['ratio']
        self.c['ratio']=ratio
        self.c['assigned_trader']['multiplier']=ratio
        self.c['traders']=[dict(name=name,wallet=wallet,multiplier=ratio)
                           for name,wallet in self.traders]
        self.c['_source_wallets']=dict(self.traders)
        self._exclusive_copy_sources=list(active)
        self._source_registry_checked_at=0
        self._active_copy_source_wallets={}
        self._source_registry_available=True
        self.c['_active_copy_source_wallets']={}
        self.c['_copy_source_registry_available']=True
        self.store.display_config=self.c
        getattr(self,'error_logger',lambda _:None)(
            'LICENSE sources updated | '+', '.join(name for name,_ in active))
        return True

    def refresh_copy_source_registry(self):
        now=time.time()
        if now-self._source_registry_checked_at<15:return self._active_copy_source_wallets
        from .balance import update_active_copy_sources,active_copy_source_wallets
        try:
            update_active_copy_sources(self.c,self._exclusive_copy_sources)
            claims=active_copy_source_wallets(self.c,now)
            self._source_registry_available=claims is not None
            self._active_copy_source_wallets=dict(claims or {})
        except (OSError,TypeError,ValueError):
            self._source_registry_available=False
            self._active_copy_source_wallets={}
        self._source_registry_checked_at=now
        self.c['_active_copy_source_wallets']=self._active_copy_source_wallets
        self.c['_copy_source_registry_available']=self._source_registry_available
        return self._active_copy_source_wallets

    def copy_source_reserved(self,name,wallet=None):
        claims=self.refresh_copy_source_registry()
        wallet=self.source_wallet(name,{'source_wallets':{name:wallet}} if wallet else None)
        return not self._source_registry_available or bool(wallet and wallet in claims)

    def source_wallet(self,name,row=None):
        """Resolve source identity by wallet, tolerating UI/feed name variants."""
        wallets=(row or {}).get('source_wallets') or {}
        wallet=wallets.get(name)
        if wallet:return str(wallet).strip().lower()
        configured=dict(self.traders)
        wallet=configured.get(name)
        if wallet:return str(wallet).strip().lower()
        match=next((value for key,value in configured.items()
                    if str(key).casefold()==str(name).casefold()),'')
        return str(match).strip().lower()

    def source_owns_open_condition(self,name,condition):
        condition=str(condition or '').split('|',1)[0]
        for position in self.store.opened():
            if str(position.get('condition','')).split('|',1)[0]!=condition:continue
            owners=set(position.get('sources',[]))
            if position.get('event_source'):owners.add(position['event_source'])
            if name in owners:return True
        return False

    def announce_market(self,row):
        key=row.get('event_key') or row['condition']
        position_add=bool(row.get('position_add'))
        if self.active_event(row) and not position_add:return
        sources=sorted(row.get('sources',[]))
        ident=(json.dumps(['position_add',key,sources,row.get('announcement_signature')],ensure_ascii=False)
               if position_add else json.dumps([key,sources],ensure_ascii=False))
        source_price=row.get('source_entry_price')
        if source_price is None:source_price=row.get('avgPrice',row.get('avg_price'))
        if source_price is None and isinstance(row.get('source_avg'),dict):
            sizes=row.get('source_sizes') if isinstance(row.get('source_sizes'),dict) else {}
            total=sum(number(sizes.get(source,0)) for source in sources)
            if total>0:
                source_price=sum(number(sizes.get(source,0))*number(price)
                                 for source,price in row['source_avg'].items())/total
        title=str(row.get('title') or row.get('market') or key)
        if ident in self.store.state.get('announced_entry_events',{}):
            existing=next((action for action in reversed(self.store.state.get('recent_actions',[]))
                if action.get('kind')==('POSITION_ADD_FOUND' if position_add else 'MARKET_FOUND') and
                ((position_add and action.get('announcement_key')==ident) or
                 (not position_add and (action.get('event_key')==str(key) or
                  action.get('text','').startswith(f'{title} | {key} |'))))),None)
            if existing:
                same_title=existing.get('market_title')==title
                same_slug=(existing.get('market_slug') or None)==(row.get('slug') or row.get('market_slug') or None)
                has_price=existing.get('source_entry_price') is not None
                has_size=existing.get('source_target_quantity') is not None
                has_outcome=bool(existing.get('outcome'))
                if (same_title and same_slug and (source_price is None or has_price)
                        and has_size and (not row.get('outcome') or has_outcome)):return
        self.store.commit('MARKET_FOUND',dict(announcement_key=ident,sources=sources,
            market_title=title,event_key=str(key),condition=row.get('condition'),
            token=row.get('token'),outcome=row.get('outcome'),
            source_entry_price=source_price,market_slug=row.get('slug') or row.get('market_slug'),
            source_target_quantity=row.get('source_target_quantity',row.get('target_quantity')),
            position_add=position_add,
            text=f"{title} | {key} | {', '.join(sources)}"))

    def entry_row_rejection(self,row):
        from .market_filters import market_filter_enabled
        from .market_event import matches_parent_event
        categories=self.c.get('market_categories') if isinstance(self.c,dict) else None
        if not isinstance(categories,list) or not categories:return 'market_category_catalog_missing'
        allowed={item.get('code') for item in categories if isinstance(item,dict) and item.get('enabled') is True}
        from .market_filters import market_filter_keys
        keys=market_filter_keys(row,categories)
        disabled=sorted(set(keys)-allowed)
        if disabled:return 'market_filter_disabled:'+','.join(disabled)
        if not market_filter_enabled(row, self.c):return 'market_filter_disabled:instance_filter'
        from .budget import copy_window_open
        if not copy_window_open(self,row):return 'copy_window_closed'
        if matches_parent_event(row.get('event_key'),self.c.get('hold_until_resolution_events',[])):
            return 'hold_until_resolution'
        names=[row['event_source']] if row.get('event_source') else row.get('sources',[])
        if not names:return 'source_missing'
        condition=row.get('condition')
        for name in names:
            wallet=self.source_wallet(name,row)
            owns_open_condition=self.source_owns_open_condition(name,condition)
            if not owns_open_condition and (not wallet or self.copy_source_reserved(name,wallet)):
                owner=self._active_copy_source_wallets.get(wallet) if wallet else None
                logger=getattr(self,'runtime',None)
                if logger and hasattr(logger,'info'):
                    waits=self.store.state.setdefault('other_bot_copy_wait_log',{})
                    key=f"{wallet or name}:{condition}"
                    now=time.time()
                    if now-number(waits.get(key,0))>=60:
                        reason=(f"claimed by {owner}" if owner else
                                'source registry unavailable' if not self._source_registry_available else
                                'source wallet unresolved')
                        logger.info(f"ENTRY WAIT other_bot_copy | {name} | {reason}")
                        waits[key]=now
                return 'source_wallet_unresolved' if not wallet else 'source_claimed_by_other_instance'
        if self.active_event(row):return None
        missing=[name for name in names if not self.source_entry_allowed(name)]
        return 'source_not_assigned:'+','.join(missing) if missing else None

    def entry_row_allowed(self,row):
        return self.entry_row_rejection(row) is None

    def entry_rank(self,row):
        return row['rank']

    def entry_sources(self, groups):
        pass

    def new_errors(self):
        return RuntimeErrors(lambda error:getattr(self,'error_logger',lambda _:None)(error))

    def active_event(self,row):
        key=row.get('event_key')
        return bool(key and (any(p.get('event_key')==key for p in self.store.opened()) or
            any(self.store.state['positions'][cid].get('event_key')==key and self.store.state['positions'][cid].get('rotation_token')
                for cid in rotation_reservations(self.store.state,time.time()))))

    def event_config(self,key):
        # Only established, still-open events receive hedge-completion rules.
        continuing=self.active_event({'event_key':key})
        return dict(self.c,_continuing_event=continuing)

    def event_book(self,token,key=None):
        try:return self.api.book(token)
        except StaleBook as exc:
            # PublicAPI has just retried the HTTP request and checked asset_id.
            # Live FOK execution, not this snapshot, determines the actual fill.
            book=getattr(exc,'book',None)
            if isinstance(book,dict) and str(book.get('asset_id'))==str(token):
                return book
            raise

    def allocation_rank(self,row):
        return (0 if self.active_event(row) else 1,)+self.entry_rank(row)

    def entry_groups(self, holdings):
        holdings=self.token_holdings(holdings)
        return one_sided(holdings,allow_event_combinations=self.c.get('copy_event_combinations',False))

    def token_holdings(self,holdings):
        if self.c.get('copy_both_outcomes'):
            return [(name,self.api.normalize(rows)) for name,rows in holdings]
        return holdings

    def execute_event(self,rows,key,adding=False):
        if not all(self.entry_row_allowed(r) for r in rows):return
        gate=self.c.get('_fresh_entries')
        if gate and not self.active_event({'event_key':key}):
            names={n for r in rows for n in r.get('sources',[])}
            if not names or not all(gate.recheck(self.api,dict(self.traders).get(n),key) for n in names):return
        if self.available_cash()+1e-8<sum(r['entry_budget'] for r in rows):
            self.active_event_balance_wait=True
            return
        if self.c.get('preserve_source_coverage'):
            if sum(r['debit'] for r in rows)>self.available_cash()+1e-8:
                self.active_event_balance_wait=True
                return
            from .basket_guard import check
            if not check(self,key,rows,rows):return
        self.store.commit('EVENT_BUY',dict(rows=rows,event_key=key,action='ADD_BUY' if adding else 'BUY'))

    def event_busy(self,cid):
        if getattr(self,'merger',None) and self.merger.busy(cid):return True
        pos=self.store.state['positions'].get(cid,{})
        key=pos.get('event_key')
        if hasattr(self,'active') and any(o['condition']==cid or (key and o.get('row',{}).get('event_key')==key) for o in self.active()):return True
        from .market_event import event_is_stopped
        if event_is_stopped(pos.get('event_key'),self.store.state.get('manual_event_exits',{})):return True
        if pos.get('event_foreign_source'):return True
        if pos.get('event_key') and any(p.get('event_key')==pos['event_key'] and p.get('event_foreign_source') for p in self.store.opened()):return True
        return any(cid in b['conditions'] and b['status'] not in ('complete','aborted') for b in self.store.state.get('event_orders',{}).values())

    def execute(self, kind, data):
        guard=self.c.get('_license_guard')
        if guard:guard.assert_trade_allowed()
        if kind in ('BUY','ADD_BUY','SELL','PARTIAL_SELL','PENDING'):
            row=self.store.state['positions'].get(data.get('condition'),data.get('row',data))
            from .market_event import matches_parent_event
            if matches_parent_event(row.get('event_key'),self.c.get('hold_until_resolution_events',[])):return
        if kind=='ADD_BUY':
            if not self.entry_row_allowed(self.store.state['positions'].get(data.get('condition'),data)):return
        if kind=='BUY':
            if not self.entry_row_allowed(data):return
            data=dict(data,source_wallets={n:dict(self.traders)[n] for n in data.get('sources',[])})
        self.store.commit(kind,data)

    def source_positions(self, name, wallet):
        try:
            return self.api.positions(wallet)
        except (requests.RequestException, ValueError, KeyError, TypeError) as exc:
            raise ValueError(f"{name}: {exc}") from exc

    def filter_sources(self, holdings, counts):
        holdings=self.token_holdings(holdings)
        wallets=dict(self.traders)
        accepted=[]
        for name, positions in holdings:
            wallet=wallets[name]
            markets=hedged_markets(positions)
            excluded=self.store.state.get('excluded_sources', {})
            if markets and wallet not in excluded and not self.c.get('follow_source_changes'):
                self.store.commit('BLOCK_SOURCE', dict(wallet=wallet, name=name,
                    markets=markets, reason='both outcomes held on same market'))
            if wallet in self.store.state.get('excluded_sources', {}):
                continue
            accepted.append((name,positions))
        excluded=self.store.state.get('excluded_sources', {})
        self.prune_excluded_positions()
        counts['excluded_traders']=sum(wallet in excluded for _,wallet in self.traders)
        return accepted

    def continuing_source(self,p):
        key=p.get('_event_key')
        scale=self.store.state.get('event_scales',{}).get(key,{})
        return (bool(key) and scale.get('source')==p['source']
                and key not in self.store.state.get('manual_event_exits',{})
                and any(x.get('event_key')==key for x in self.store.opened()))

    def stable_entry_groups(self,groups,counts):
        """Admit rows from complete current snapshots immediately.
        Conflicts are removed before this gate; basket validation still rejects
        incomplete or ambiguous exposure before any live order is sent.
        """
        continuing_owner=self.continuing_source
        reserved=self.refresh_copy_source_registry()
        wallets=dict(self.traders)
        filtered={cid:[p for p in ps if
                       (str(p.get('proxyWallet') or p.get('proxy_wallet') or self.source_wallet(p['source'])).lower() in reserved and
                        self.source_owns_open_condition(p['source'],cid)) or
                       (str(p.get('proxyWallet') or p.get('proxy_wallet') or self.source_wallet(p['source'])).lower() not in reserved and
                        (continuing_owner(p) or
                         (self._source_registry_available and self.source_entry_allowed(p['source']))))]
                  for cid,ps in groups.items()}
        counts['other_bot_source_filtered']=sum(not ps for ps in filtered.values())
        groups={cid:ps for cid,ps in filtered.items() if ps}
        gate=self.c.get('_fresh_entries')
        if gate:
            wallets=dict(self.traders)
            filtered={cid:[p for p in ps if continuing_owner(p) or gate.allowed(wallets.get(p['source']),p.get('_event_key'))] for cid,ps in groups.items()}
            counts['old_entry_filtered']=sum(not ps for ps in filtered.values())
            groups={cid:ps for cid,ps in filtered.items() if ps}
        return groups

    def pending(self):
        return self.store.state.get('pending', {})

    def reservations(self):
        return rotation_reservations(self.store.state,time.time())

    def occupied_slots(self, exclude=None):
        return sum(not exited_dust(p) for p in self.store.opened())+len(self.pending())+len(self.reservations()-{exclude})

    def allocation_entries(self):
        entries={p['condition']:p for p in self.store.opened() if not exited_dust(p)}
        for cid,p in self.pending().items():
            entries.setdefault(cid,p.get('row',p))
        if hasattr(self,'active'):
            for order in self.active():entries.setdefault(order['condition'],order['row'])
        for cid in self.reservations():
            entries.setdefault(cid,self.store.state['positions'][cid])
        return entries

    def available_cash(self, exclude=None):
        # Rotation reserves capacity, not money: no order exists yet. Otherwise
        # closed legs can consume the cash needed to rebalance their own event.
        return self.store.state['cash']-sum(p['budget'] for p in self.pending().values())

    def expire_pending(self, counts, reason):
        for cid,order in list(self.pending().items()):
            if time.time()>=order['deadline']:
                self.execute('CANCEL_PENDING',dict(condition=cid,reason=reason,
                    retry_after=time.time()+300))
                counts['pending_cancelled']+=1

    def process_pending(self, groups, counts, errors):
        for cid, order in list(self.pending().items()):
            try:
                ps=groups.get(cid, [])
                if order.get('rotation'):
                    original=self.store.state['positions'][cid].get('rotation_sources',[])
                    if not any(x.get('source') in original for x in ps):
                        ps=[]
                if not ps or str(ps[0]['asset'])!=order['token']:
                    self.execute('CANCEL_PENDING',dict(condition=cid))
                    continue
                m=self.api.market(cid)
                pending_c=self.event_config(order.get('row',order).get('event_key'))
                reason=eligible_market(m,time.time(),pending_c)
                if reason:
                    self.execute('CANCEL_PENDING',dict(condition=cid,reason=reason))
                    counts['pending_cancelled']+=1
                    continue
                try:
                    book=self.api.book(order['token'])
                except requests.HTTPError as exc:
                    if exc.response is None or exc.response.status_code!=404:
                        raise
                    self.execute('CANCEL_PENDING',dict(condition=cid,reason='book unavailable: HTTP 404'))
                    counts['pending_cancelled']+=1
                    continue
                row,reason=candidate(m,ps,book,dict(pending_c,_entry_budget=order['budget']),time.time(),
                                     maker=True)
                if row is None:
                    # Keep the deadline through transient price/spread changes.
                    if reason in ('already_resolved','outside_horizon','token_mismatch'):
                        self.execute('CANCEL_PENDING',dict(condition=cid))
                    continue
                expired=time.time()>=order['deadline']
                # Check the already resting maker order before cancelling at timeout.
                plan=buy_plan(book,order['budget'],order['limit'],0,row['exponent'])
                execution='maker_limit'
                if plan is None and expired:
                    plan=buy_plan(book,order['budget'],1.0,row['rate'],row['exponent'])
                    execution='market_timeout'
                if plan is not None:
                    row.update(plan);row.pop('rank')
                    row.update(opened_at=time.time(),marked_at=time.time(),
                        execution=execution,
                        mark_value=liquidation(book,plan['quantity'],row['rate'],row['exponent']),
                        mark_gross=liquidation(book,plan['quantity'],0,row['exponent']))
                    self.execute('BUY',row);counts['bought']+=1
                    continue
                ask=levels(book,'asks')[0][0]
                target=round(ask-.01,8)
                if not expired and target-order['limit']>=.01-1e-9:
                    self.execute('PENDING',dict(order,limit=target))
            except MarketUnavailable as exc:
                self.execute('CANCEL_PENDING',dict(condition=cid,reason=str(exc),retry_after=time.time()+300))
                counts['pending_cancelled']+=1
            except StaleBook:
                pass
            except (requests.RequestException,ValueError,KeyError,TypeError) as exc:
                errors.append(f'pending {cid}: {exc}')
            finally:
                if cid in self.pending() and time.time()>=order['deadline']:
                    self.execute('CANCEL_PENDING',dict(condition=cid,
                        reason='5 minute deadline: market entry unavailable',retry_after=time.time()+300))
                    counts['pending_cancelled']+=1

    def follow_sources(self, holdings, groups, counts, errors, *, only_conditions=None, snapshot_at=None):
        holdings=self.token_holdings(holdings)
        if getattr(self,'_following_sources',False):return
        self._following_sources=True
        try:
            self._follow_sources(holdings,groups,counts,errors,only_conditions=only_conditions,snapshot_at=snapshot_at)
            self.follow_additions(holdings,groups,counts,errors,only_conditions=only_conditions,snapshot_at=snapshot_at)
        finally:self._following_sources=False

    def follow_additions(self,holdings,groups,counts,errors,*,only_conditions=None,snapshot_at=None):
        holdings=self.token_holdings(holdings)
        if not self.c.get('follow_source_additions',False):return
        # Both-outcome portfolios are reconciled by service_event_intents.
        # A second add planner used to generate competing targets/attempts.
        if self.c.get('copy_both_outcomes'):return
        by_name=dict(holdings);stamp=snapshot_at if snapshot_at is not None else time.time()
        if time.time()-stamp>180:return
        # A partial source scan can authorize exits, never additional exposure.
        if not self.c.get('copy_both_outcomes') and any(name not in by_name for name,_ in self.traders):return
        observations=self.store.state.setdefault('source_add_observations',{})
        event_plans=collections.defaultdict(list);event_required=collections.defaultdict(set)
        for pos in list(self.store.opened()):
            cid=pos['condition'];names=pos.get('sources',[])
            key=next((p.get('_event_key') for p in groups.get(cid,[]) if p.get('_event_key')),pos.get('event_key')) if self.c.get('copy_event_combinations') else None
            scale=self.store.state.get('event_scales',{}).get(key)
            if scale:names=[scale['source']]
            if scale and stamp<scale.get('budget_snapshot_at',0):continue
            if any(n not in by_name for n in names):continue
            if key and any(not any(q['condition']==leg['condition'] and q['token']==leg['token'] for q in self.store.opened())
                for p in groups.get(cid,[]) if p['source'] in names for leg in p.get('_event_legs',[])):
                continue # Missing legs and additions must share one basket budget.
            if self.event_busy(cid):continue
            if not self.entry_row_allowed(pos):continue
            if only_conditions is not None and cid not in only_conditions:continue
            if not names or cid in self.pending() or (hasattr(self,'active') and self.active(cid)):continue
            previous=observations.get(cid,{})
            if stamp<=previous.get('at',0):continue
            ps=groups.get(cid,[])
            conflict=any(x.get('conditionId')==cid and number(x.get('size',0))>.05 and str(x.get('asset'))!=pos['token']
                         for rows in by_name.values() for x in rows)
            if conflict or not ps or any(str(x['asset'])!=pos['token'] for x in ps):
                observations.pop(cid,None);continue
            sizes={n:sum(number(x.get('size',0)) for x in by_name[n] if x.get('conditionId')==cid and str(x.get('asset'))==pos['token']) for n in names}
            base=pos.get('source_add_sizes',pos.get('source_sizes',{}))
            if not all(base.get(n,0)>0 for n in names):
                observations.pop(cid,None);continue
            signature=tuple((n,round(sizes[n],6)) for n in names)
            old_signature=tuple(tuple(x) for x in previous.get('signature',[]))
            count=previous.get('count',0)+1 if old_signature==signature and stamp-previous.get('at',0)<=600 else 1
            observations[cid]=dict(signature=signature,count=count,at=stamp)
            leader=scale['source'] if scale else self.c.get('assigned_trader',{}).get('name')
            ratio=scale['factor'] if scale else pos.get('copy_ratio')
            if ratio is None and leader:
                from .trader_scale import configured_multiplier
                ratio=configured_multiplier(self,leader)
            source_quantity=(sizes.get(leader,0) if scale else
                             sum(sizes.get(name,0) for name in names))
            target=ratio*source_quantity if ratio is not None and leader else None
            if target is None or target<=0:
                counts['trader_scale_waiting']+=1;continue
            logical_held=logical_position_quantity(self.store.state,pos)
            deficit=target-logical_held
            increase=deficit/logical_held if logical_held else (1. if deficit>0 else 0.)
            if key and deficit>1e-8:event_required[key].add(cid)
            if deficit<=1e-8:continue
            if count<2 and pos['token'] not in getattr(self,'_confirmed_activity_tokens',set()):continue
            source_rows=[x for x in ps if x.get('source') in names]
            priced=[(number(x.get('size',0)),number(x.get('avgPrice',x.get('avg_price',0))))
                    for x in source_rows if number(x.get('size',0))>0 and
                    number(x.get('avgPrice',x.get('avg_price',0)))>0]
            source_entry_price=(sum(size*price for size,price in priced)/sum(size for size,_ in priced)
                                if priced else None)
            title=str(pos.get('title') or (source_rows[0].get('title') if source_rows else '') or key or cid)
            self.announce_market(dict(position_add=True,
                announcement_signature=[(name,round(sizes[name],6)) for name in names],
                event_key=key or pos.get('event_key') or cid,condition=cid,
                title=title,token=pos['token'],outcome=pos.get('outcome'),sources=names,
                source_entry_price=source_entry_price,source_target_quantity=deficit,
                slug=pos.get('slug')))
            try:
                event_c=self.event_config(key)
                if eligible_market(self.api.market(cid),time.time(),event_c):continue
                book=self.event_book(pos['token'],key)
                bids=levels(book,'bids');asks=levels(book,'asks')
                if not asks or (self.c.get('buy_spread_filter',True) and not bids):continue
                ceiling=buy_spread_ceiling(book,self.c)
                if ceiling is None:continue
                source_cap=source_price_ceiling([p for p in ps if p['source'] in names],event_c)
                ceiling=min(ceiling,source_cap)
                minimum_target=minimum_add_quantity(deficit,book,asks[0][0])
                plan=quantity_buy_plan(book,minimum_target,ceiling,pos['rate'],pos['exponent'])
                if not plan or not buy_minimum_met(plan['quantity'],book,plan['avg_price']):continue
                budget=math.ceil(plan['debit']*100-1e-8)/100
                data=dict(plan,condition=cid,token=pos['token'],budget=budget,source_add_sizes=sizes,source_price_ceiling=source_cap)
                data.update(target_quantity=plan['quantity'],source_target_quantity=target,
                            minimum_order_applied=minimum_target>deficit+1e-8,
                            minimum_buy_excess=max(0.,pos['quantity']+plan['quantity']-target-
                                accepted_buy_excess(self.store.state,pos)),
                            event_scale_record=scale,event_source=leader,sources=names,copy_ratio=ratio)
                if scale and self.c.get('preserve_source_coverage'):
                    data['basket_source']=[copy.deepcopy(p) for p in by_name.get(scale['source'],[]) if p.get('_event_key')==key]
                if key:
                    required=[leg for p in ps for leg in p.get('_event_legs',[])]
                    if any(not any(opened['condition']==r['condition'] and opened['token']==r['token'] for opened in self.store.opened()) for r in required):continue
                    event_plans[key].append(dict(pos,**dict(data,entry_budget=budget)))
                else:
                    self.execute('ADD_BUY',data);counts['source_added']+=1
            except (MarketUnavailable,StaleBook):pass
            except (requests.RequestException,TimeoutError,ValueError,KeyError,TypeError) as exc:
                errors.append(f'source add {cid}: {exc}')
        from .events import EventMinimum
        for key,rows in event_plans.items():
            if {r['condition'] for r in rows}!=event_required[key]:continue
            try:
                self.execute_event(rows,key,adding=True);counts['source_added']+=len(rows)
            except InventoryWait as exc:
                record_inventory_wait(self.store,key,exc.condition or rows[0]['condition'],exc)
            except EventMinimum:counts['event_minimum']+=1
            except (requests.RequestException,TimeoutError,ValueError,KeyError,TypeError) as exc:
                errors.append(f'source event add {key}: {exc}')

    def follow_confirmed_source_sell(self, source, trade):
        """Start copying one confirmed source SELL without waiting for a basket snapshot."""
        if not source or not isinstance(trade,dict):return False
        try:
            condition=str(trade.get('conditionId') or '')
            token=str(trade.get('asset') or '')
            sold=float(trade.get('size') or 0)
        except (TypeError,ValueError):return False
        if not condition or not token or not math.isfinite(sold) or sold<=0:return False
        dedupe=str(trade.get('dedupeId') or '')
        dedupe_key=(str(source).lower()+'|'+dedupe) if dedupe else ''
        if dedupe_key and dedupe_key in self.store.state.get('source_sell_activity_ids',{}):return False
        event=str(trade.get('event') or '')
        candidates=[p for p in self.store.opened()
            if str(p.get('condition','')).split('|',1)[0].lower()==condition.lower()
            and str(p.get('token') or '')==token
            and source in ([p['event_source']] if p.get('event_source') else p.get('sources',[]))]
        pos=next((p for p in candidates if p.get('event_key')==event),None)
        if pos is None and len(candidates)==1:pos=candidates[0]
        if not pos:return False
        if float(pos.get('opened_at') or 0)>float(trade.get('timestamp') or 0):
            return False # Do not apply source sales that predate our copied entry.
        condition=str(pos['condition']);event=str(pos.get('event_key') or event or '')
        scale=self.store.state.get('event_scales',{}).get(event,{})
        factor=scale.get('factor') if scale.get('source')==source else pos.get('copy_ratio')
        if factor is None:
            from .trader_scale import configured_multiplier
            factor=configured_multiplier(self,source)
        try:factor=float(factor)
        except (TypeError,ValueError):return False
        if not math.isfinite(factor) or factor<=0:return False
        if dedupe_key:self.store.commit('SOURCE_SELL_ACTIVITY',dict(key=dedupe_key))
        from .copy import logical_position_quantity
        source_sizes=scale.get('budget_source_sizes',{}) if scale.get('source')==source else {}
        source_key=next((key for key in (condition,condition.split('|',1)[0]) if key in source_sizes),condition)
        before=source_sizes.get(source_key)
        position_sizes=pos.get('source_sizes',{})
        if before is None:before=position_sizes.get(source)
        if before is None:before=logical_position_quantity(self.store.state,pos)/factor
        try:before=max(0.,float(before))
        except (TypeError,ValueError):before=logical_position_quantity(self.store.state,pos)/factor
        remaining=max(0.,before-sold)
        # The source trade itself establishes the new target. A synthetic
        # one-leg observation lets the established book, balance, slippage,
        # and order-confirmation checks execute it without asking for sibling
        # source positions or a complete event snapshot.
        row=None
        if remaining>.05:
            row=dict(conditionId=condition,asset=token,size=remaining,
                _event_key=event,_event_market_group=event,_event_legs=[dict(condition=condition,token=token)])
        holdings=[(source,[row] if row else [])]
        counts=collections.Counter();errors=[]
        self._confirmed_activity_tokens={token}
        try:
            self._follow_sources(holdings,{},counts,errors,only_conditions={condition},
                snapshot_at=time.time(),event_keys={event} if event else None,
                activity_targets={condition:dict(source=source,factor=factor,remaining=remaining)})
        finally:self._confirmed_activity_tokens=set()
        for error in errors:getattr(self,'error_logger',lambda _:None)(error)
        runtime=getattr(self,'runtime',None)
        if runtime and hasattr(runtime,'info'):
            runtime.info('ACTIVITY source SELL %s | %s | activity=%s | copied_target=%.4f',
                'submitted' if counts.get('sold') else 'target recorded',
                pos.get('title') or condition,str(trade.get('activityId') or 'unknown'),factor*remaining)
        return bool(counts.get('sold'))

    def _follow_sources(self, holdings, groups, counts, errors, *, only_conditions=None, snapshot_at=None,event_keys=None,activity_targets=None):
        """Follow source snapshots or a confirmed per-token SELL activity."""
        from .reconcile import sell_quantity
        if not self.c.get('follow_source_changes'):
            return
        from .reconcile import InventoryWait,record_inventory_wait
        if activity_targets is None and getattr(self,'merger',None):
            try:self.merger.follow(holdings,snapshot_at)
            except InventoryWait as exc:
                if exc.condition:record_inventory_wait(self.store,None,exc.condition,exc)
            except Exception as exc:errors.append('merge: '+str(exc)[:240])
        if activity_targets is None:
            from .budget import update_scales
            update_scales(self,holdings,time.time() if snapshot_at is None else snapshot_at,event_keys=event_keys)
        by_name=dict(holdings)
        observations=self.store.state.setdefault('source_exit_observations',{})
        wait_logs=getattr(self,'_source_exit_wait_logs',{})
        self._source_exit_wait_logs=wait_logs
        def exit_wait(pos,reason,**details):
            cid=pos['condition'];signature=(reason,tuple(sorted(details.items())))
            if wait_logs.get(cid)==signature:return
            wait_logs[cid]=signature
            payload=' '.join(f'{key}={value}' for key,value in sorted(details.items()))
            getattr(self,'error_logger',lambda _:None)(
                f'SOURCE EXIT WAIT | {pos.get("title") or cid} | reason: {reason}'
                +(f' | {payload}' if payload else ''))
        for pos in list(self.store.opened()):
            cid=pos['condition']; sources=pos.get('sources',[])
            if event_keys is not None and pos.get('event_key') not in event_keys:continue
            scale=self.store.state.get('event_scales',{}).get(pos.get('event_key'))
            direct=(activity_targets or {}).get(cid)
            if direct:
                scale=dict(source=direct['source'],factor=direct['factor'])
                sources=[direct['source']]
            if scale:sources=[scale['source']]
            if scale and snapshot_at is not None and snapshot_at<scale.get('budget_snapshot_at',0):continue
            if not direct and self.event_busy(cid):continue
            if only_conditions is not None and cid not in only_conditions:continue
            if snapshot_at is not None and snapshot_at<pos.get('source_check_at',0):continue
            if not sources or any(name not in by_name for name in sources):
                observations.pop(cid,None);continue
            if snapshot_at is not None:pos['source_check_at']=snapshot_at
            same_market=[x for name in sources for x in by_name[name]
                         if x.get('conditionId')==cid and number(x.get('size',0))>0.05]
            remaining={name:sum(number(x.get('size',0)) for x in by_name[name]
                       if x.get('conditionId')==cid and str(x.get('asset'))==pos['token']
                       and number(x.get('size',0))>0.05) for name in sources}
            if direct:remaining[direct['source']]=direct['remaining']
            if any(remaining.values()):
                if (scale and scale.get('budget_migration_baseline') and
                        remaining[scale['source']]==scale['budget_source_sizes'].get(cid)):
                    observations.pop(cid,None)
                    continue # An unchanged legacy leg must not be sold by migration.
                baseline=pos.get('source_sizes')
                if not direct and (not baseline or any(baseline.get(name,0)<=0 for name in sources)):
                    # Old positions have no reliable historical quantities: start observing now.
                    if all(remaining.values()):
                        self.store.commit('SOURCE_BASELINE',dict(condition=cid,sizes=remaining))
                    observations.pop(cid,None);continue
                if direct:
                    steps=0
                    qty=0.
                else:
                    baseline_total=sum(baseline[n] for n in sources)
                    held=(sum(min(1.,remaining[n]/baseline[n])*baseline[n] for n in sources)/baseline_total
                          if baseline_total>0 else 0.)
                    steps=min(4,math.floor((1-held+1e-9)/.2))
                    initial=pos.get('initial_quantity',pos['quantity'])
                    qty=pos['quantity']-initial*(1-steps*.2)
                if scale:
                    from .reconcile import quantity_delta
                    qty=quantity_delta(scale['factor']*remaining[scale['source']],pos['quantity'],accepted_buy_excess(self.store.state,pos)).sell
                if not scale and 0<qty<=5+.000001:
                    rounding_base=pos.get('rounding_source_baseline')
                    if rounding_base is None:
                        self.store.commit('ROUNDING_BASELINE',dict(condition=cid,sizes=remaining))
                        observations.pop(cid,None);continue
                    if remaining==rounding_base:
                        observations.pop(cid,None);continue
                if (scale and qty<.01-1e-8) or (not scale and (steps<=0 or qty<=.010001)):
                    observations.pop(cid,None);continue
                signature='scaled-reduction' if scale else f'partial:{steps}'
                old=observations.get(cid,{})
                count=old.get('count',0)+1 if old.get('signature')==signature else 1
                wanted=scale['factor']*remaining[scale['source']] if scale else None
                observations[cid]=dict(signature=signature,count=count,target=wanted)
                from .reconcile import verified_snapshot
                if (count<2 and pos['token'] not in getattr(self,'_confirmed_activity_tokens',set())
                        and not verified_snapshot(self.store.state,pos.get('event_key'),snapshot_at,time.time(),
                            max_age=180 if callable(getattr(self,'refresh_event_targets',None)) else 60)):continue
                if scale and not direct and count>=2 and old.get('target') is not None:
                    # Confirm the reduction common to both snapshots. Requiring
                    # the exact same floating-point target starves sales when a
                    # busy leader changes quantities on every poll.
                    wanted=max(wanted,old['target'])
                    qty=quantity_delta(wanted,pos['quantity'],accepted_buy_excess(self.store.state,pos)).sell
                    if qty<.01-1e-8:continue
                if rate_limit_active():
                    counts['rate_limited']+=1;counts['source_exit_waiting']+=1
                    exit_wait(pos,'temporary rate limit',requested=f'{qty:.2f}')
                    continue
                try:
                    payout=self.api.settlement(cid,pos['token'])
                    if payout is not None:
                        self.execute('SETTLE',dict(condition=cid,payout=payout));continue
                    book=self.api.book(pos['token'])
                    bids=levels(book,'bids')
                    if not bids:
                        counts['source_exit_waiting']+=1
                        exit_wait(pos,'no buy offers in the order book',requested=f'{qty:.2f}')
                        continue
                    tick=max(.000001,number(book.get('tick_size','.01')))
                    best=bids[0][0]
                    slippage=max(0.,number(self.c.get('live_max_slippage',.02)))
                    if scale:
                        slippage=min(slippage,best*.1)
                        floor=max(tick,math.ceil((best-slippage)/tick-1e-9)*tick)
                    else:floor=max(tick,best-slippage)
                    executable=sellable_bid_quantity(book,qty,floor)
                    if scale:
                        qty=sell_quantity(min(qty,executable),pos['quantity'])
                    else:qty=minimum_sale_quantity(qty,pos['quantity'],book)
                    if not scale:qty=sell_quantity(min(qty,executable),pos['quantity'])
                    minimum=.01 if scale else min(pos['quantity'],max(5.,number(book.get('min_order_size',5))))
                    if qty<minimum-1e-8:
                        counts['source_exit_waiting']+=1
                        exit_wait(pos,'not enough bid volume within sell slippage',
                            requested=f'{minimum:.2f}',available=f'{executable:.2f}',
                            best_bid=f'{best:.3f}',minimum_bid=f'{floor:.3f}')
                        continue
                    gross=liquidation(book,qty,0,pos['exponent'])
                    proceeds=liquidation(book,qty,pos['rate'],pos['exponent'])
                    # Fixed-scale reconciliation preserves the source target even
                    # when the sale or the remaining position is worth under $1.
                    rest=pos['quantity']-qty
                    blocked=(gross is None or proceeds is None or qty<minimum or rest<0)
                    if not scale:
                        blocked=blocked or rest<5-1e-8
                    if blocked:
                        counts['source_exit_waiting']+=1
                        exit_wait(pos,'sale would leave an untradeable remainder',
                            requested=f'{qty:.2f}',remaining=f'{rest:.2f}')
                        continue
                    prior_orders=set(self.store.state.get('live_orders',{}))
                    self.execute('PARTIAL_SELL',dict(condition=cid,quantity=qty,
                        proceeds=proceeds,sale_fees=max(0.,gross-proceeds),
                        reason=('event budget rebalance' if scale and scale.get('budget_policy') and
                                all(remaining[n]>=baseline[n] for n in sources) else 'source partial exit'),
                        rebalance=bool(scale),source_target=wanted if scale else None,
                        source_name=direct.get('source') if direct else None,
                        source_remaining=direct.get('remaining') if direct else None,
                        direct_source_sell=bool(direct)))
                    submitted=any(oid not in prior_orders and order.get('condition')==cid
                        and order.get('side')=='SELL' for oid,order in self.store.state.get('live_orders',{}).items())
                    if not submitted:
                        exit_wait(pos,'sell order was not submitted',requested=f'{qty:.2f}')
                        continue
                    counts['sold']+=1;observations.pop(cid,None);wait_logs.pop(cid,None)
                except InventoryWait as exc:
                    record_inventory_wait(self.store,pos.get('event_key'),cid,exc)
                    counts['source_exit_waiting']+=1
                    exit_wait(pos,'token balance has not caught up',expected=f'{exc.expected:.2f}',actual=f'{exc.actual:.2f}')
                except MarketUnavailable as exc:
                    counts['source_exit_waiting']+=1;exit_wait(pos,'market data unavailable',detail=str(exc)[:120])
                except StaleBook as exc:
                    counts['source_exit_waiting']+=1;exit_wait(pos,'order book is stale',detail=str(exc)[:120])
                except (requests.RequestException,ValueError,KeyError,TypeError) as exc:
                    exit_wait(pos,'sell submission failed',detail=f'{type(exc).__name__}: {str(exc)[:120]}')
                    errors.append(f'source partial exit {cid}: {exc}')
                continue
            opposite={str(x['asset']) for x in same_market}
            target=next(iter(opposite)) if len(opposite)==1 else None
            signature=target or 'exit'
            previous=observations.get(cid,{})
            n=previous.get('count',0)+1 if previous.get('signature')==signature else 1
            observations[cid]=dict(signature=signature,count=n)
            confirmed_activity=pos['token'] in getattr(self,'_confirmed_activity_tokens',set())
            verified_snapshot=bool(scale and snapshot_at is not None
                and 0<=time.time()-snapshot_at<=60
                and scale.get('budget_snapshot_at')==snapshot_at
                and cid not in scale.get('budget_source_sizes',{})
                and pos.get('event_key') not in self.store.state.get('event_budget_waiting',{}))
            # Activity reconciliation and an accepted complete event snapshot
            # already confirm the exit; do not require another polling cycle.
            if n<2 and not (confirmed_activity or verified_snapshot):
                continue
            try:
                payout=self.api.settlement(cid,pos['token'])
                if payout is not None:
                    self.execute('SETTLE',dict(condition=cid,payout=payout));continue
                book=self.api.book(pos['token'])
                bids=levels(book,'bids')
                if not bids:
                    counts['source_exit_waiting']+=1
                    exit_wait(pos,'no buy offers in the order book',requested=f'{pos["quantity"]:.2f}')
                    continue
                tick=max(.000001,number(book.get('tick_size','.01')))
                best=bids[0][0]
                floor=max(tick,best-max(0.,number(self.c.get('live_max_slippage',.02))))
                executable=sellable_bid_quantity(book,pos['quantity'],floor)
                qty=sell_quantity(min(pos['quantity'],executable),pos['quantity'])
                minimum=min(pos['quantity'],max(5.,number(book.get('min_order_size',5))))
                if qty<minimum-1e-8:
                    counts['source_exit_waiting']+=1
                    exit_wait(pos,'not enough bid volume within sell slippage',
                        requested=f'{minimum:.2f}',available=f'{executable:.2f}',
                        best_bid=f'{best:.3f}',minimum_bid=f'{floor:.3f}')
                    continue
                proceeds=liquidation(book,qty,pos['rate'],pos['exponent'])
                if proceeds is None or qty<.01-1e-8:
                    counts['source_exit_waiting']+=1
                    exit_wait(pos,'bid depth changed during sell check',requested=f'{qty:.2f}')
                    continue
                # Only binary, known complementary outcomes can authorize a reversal.
                if target:
                    ids=array(self.api.market(cid).get('clobTokenIds',[]))
                    if len(ids)!=2 or set(ids)!={pos['token'],target}:
                        target=None
                prior_orders=set(self.store.state.get('live_orders',{}))
                self.execute('SELL',dict(condition=cid,quantity=qty,proceeds=proceeds,
                    sale_fees=max(0.,liquidation(book,qty,0,pos['exponent'])-proceeds),reason='source exit',
                    rotation_token=target,rotation_sources=sources,
                    direct_source_sell=bool(direct)))
                submitted=any(oid not in prior_orders and order.get('condition')==cid
                    and order.get('side')=='SELL' for oid,order in self.store.state.get('live_orders',{}).items())
                if not submitted:
                    exit_wait(pos,'sell order was not submitted',requested=f'{qty:.2f}')
                    continue
                counts['sold']+=1;observations.pop(cid,None);wait_logs.pop(cid,None)
            except InventoryWait as exc:
                record_inventory_wait(self.store,pos.get('event_key'),cid,exc)
                counts['source_exit_waiting']+=1
                exit_wait(pos,'token balance has not caught up',expected=f'{exc.expected:.2f}',actual=f'{exc.actual:.2f}')
            except MarketUnavailable as exc:
                counts['source_exit_waiting']+=1;exit_wait(pos,'market data unavailable',detail=str(exc)[:120])
            except StaleBook as exc:
                counts['source_exit_waiting']+=1;exit_wait(pos,'order book is stale',detail=str(exc)[:120])
            except (requests.RequestException,ValueError,KeyError,TypeError) as exc:
                exit_wait(pos,'sell submission failed',detail=f'{type(exc).__name__}: {str(exc)[:120]}')
                errors.append(f'source exit {cid}: {exc}')
        # Persisted sale intent survives restart and a temporarily unavailable new book.
        for cid,pos in list(self.store.state['positions'].items()):
            if only_conditions is not None and cid not in only_conditions:continue
            if pos['status']!='sold' or pos.get('sale_reason')!='source exit' or cid in self.pending():
                continue
            if time.time()>=pos.get('sold_at',0)+900:
                continue
            if self.store.state.get('entry_retry_after',{}).get(cid,0)>time.time():
                continue
            ps=groups.get(cid,[])
            if not ps or str(ps[0]['asset'])==pos['token']:
                continue
            if not any(x['source'] in pos['rotation_sources'] for x in ps):
                continue
            try:
                m=self.api.market(cid)
                target=str(ps[0]['asset']);ids=array(m.get('clobTokenIds',[]))
                if len(ids)!=2 or set(ids)!={pos['token'],target}:continue
                if pos.get('rotation_token')!=target:
                    self.store.commit('ROTATION',dict(condition=cid,token=target))
                book=self.event_book(target)
                # A confirmed source reversal does not need a further 1-cent rise.
                row,reason=candidate(m,ps,book,self.c,time.time())
                if row is None:
                    continue
                if self.c.get('copy_event_combinations') and row.get('event_requirements'):
                    from .events import enter_event
                    if enter_event(self,row,[(dict(condition=k),None,None) for k in groups],groups,counts):continue
                wait=self.c.get('limit_entry_seconds',0)
                if wait>0:
                    pending=pending_limit_entry(self.c,row,book,rotation=True)
                    if pending is None:
                        row.pop('rank');row.update(opened_at=time.time(),marked_at=time.time(),
                            mark_value=liquidation(book,row['quantity'],row['rate'],row['exponent']),
                            mark_gross=liquidation(book,row['quantity'],0,row['exponent']))
                        self.execute('BUY',row);counts['bought']+=1
                        continue
                    self.execute('PENDING',pending)
                    counts['placed']+=1
                else:
                    row.pop('rank');row.update(opened_at=time.time(),marked_at=time.time(),
                        mark_value=liquidation(book,row['quantity'],row['rate'],row['exponent']),
                        mark_gross=liquidation(book,row['quantity'],0,row['exponent']))
                    self.execute('BUY',row);counts['bought']+=1
            except (requests.RequestException,ValueError,KeyError,TypeError) as exc:
                errors.append(f'source reversal {cid}: {exc}')
        self.store.save()

    def refresh_positions(self,positions,counts,errors):
        previous=getattr(self,'_source_watch_suspended',False);self._source_watch_suspended=True
        try:return self._refresh_positions(positions,counts,errors)
        finally:self._source_watch_suspended=previous

    def _refresh_positions(self,positions,counts,errors):
        mark_every=self.c.get('mark_refresh_seconds',30)
        for p in positions:
            if getattr(self,'merger',None) and self.merger.busy(p['condition']):continue
            # Refresh on stale quotes, pending marks, and approaching settlement.
            hot=bool(p.get('mark_refresh_pending',False) or
                     p.get('quote_status','ok') in ('error','stale','unavailable'))
            if not hot and time.time()-(p.get('marked_at') or 0)<mark_every:
                counts['mark_skipped']+=1;continue
            if p.get('bid') is not None and p.get('quote_status','ok')=='ok':
                p.update(last_quote_bid=p['bid'],last_quote_value=p.get('mark_value'),last_quote_at=p.get('marked_at'))
            if rate_limit_active():
                counts['rate_limited']+=1;continue  # keep the previous mark, retry next cycle
            try:
                payout=None
                settlement_ok=False
                if time.time()>=p.get('settlement_retry_at',0):
                    try:
                        payout=self.api.settlement(p['condition'],p['token'])
                        settlement_ok=True
                        p.pop('settlement_error',None);p.pop('settlement_retry_at',None)
                    except (requests.RequestException,ValueError,KeyError,TypeError) as exc:
                        # Metadata failure must not discard an independently fresh
                        # order book. Unknown settlement still blocks automatic exits.
                        p['settlement_error']=str(exc)[:500]
                        p['settlement_retry_at']=time.time()+60
                if not settlement_ok:
                    counts['settlement_unavailable']+=1
                    errors.append(f"settlement {p['slug']}: {p.get('settlement_error','retry pending')}")
                if payout is not None:
                    self.execute('SETTLE', dict(condition=p['condition'], payout=payout))
                    counts['settled'] += 1
                    continue
                book = self.api.book(p['token'])
                mark = liquidation(book, p['quantity'], p['rate'], p['exponent'])
                p.update(mark_value=mark, mark_gross=liquidation(book,p['quantity'],0,p['exponent']), marked_at=time.time(),
                         bid=levels(book, 'bids')[0][0] if levels(book, 'bids') else None,
                         ask=levels(book, 'asks')[0][0] if levels(book, 'asks') else None)
                p.pop('mark_refresh_pending',None)
                p['quote_status']='ok' if p['bid'] is not None else 'no_bid'
                if p['bid'] is not None:
                    p.update(last_quote_bid=p['bid'],last_quote_ask=p['ask'],last_quote_value=mark,last_quote_at=number(book.get('timestamp',time.time()*1000))/1000)
                if not settlement_ok:continue
                from .market_event import matches_parent_event
                if matches_parent_event(p.get('event_key'),self.c.get('hold_until_resolution_events',[])):continue

            except MarketUnavailable:
                p.update(mark_value=None,mark_gross=None,bid=None,quote_status='unavailable')
            except StaleBook as exc:
                p.update(mark_value=None,mark_gross=None,bid=None,quote_status='stale')
                old_book=getattr(exc,'book',None)
                if old_book is not None:
                    bids=levels(old_book,'bids')
                    quote_at=number(old_book['timestamp'])/1000
                    if bids and quote_at>=(p.get('last_quote_at') or 0):
                        p.update(last_quote_bid=bids[0][0],
                                 last_quote_ask=levels(old_book,'asks')[0][0] if levels(old_book,'asks') else None,
                                 last_quote_value=liquidation(old_book,p['quantity'],p['rate'],p['exponent']),
                                 last_quote_at=quote_at)
            except (requests.RequestException, ValueError, KeyError, TypeError) as exc:
                if not is_rate_limited(exc):
                    p.update(mark_value=None,mark_gross=None,bid=None,quote_status='error')
                errors.append(f"mark {p['slug']}: {exc}")
        self.store.save()

    def cycle(self):
        self.active_event_balance_wait=False
        now = time.time(); counts = collections.Counter(); errors = self.new_errors()
        self.refresh_copy_source_registry()
        if not self._source_registry_available:counts['copy_registry_unavailable']=1
        counts['other_bot_source_filtered']=sum(wallet.lower() in self._active_copy_source_wallets
                                                for _,wallet in self.traders)
        self.last=dict(counts=counts,errors=errors,scanned_at=now)
        self.refresh_positions(self.store.opened(),counts,errors)
        holdings = []
        try:
            for name, wallet in self.traders:
                if wallet in self.store.state.get('excluded_sources', {}):
                    continue
                holdings.append((name, self.source_positions(name, wallet)))
            eligible_holdings=self.filter_sources(holdings,counts)
            groups, blocked = self.entry_groups(eligible_holdings)
        except (requests.RequestException, ValueError, KeyError, TypeError) as exc:
            # Don't purchase from an incomplete watchlist: unseen trader may
            # hold the opposite side. Existing inventory is still monitored.
            if not getattr(self,'source_watch',None):
                self.store.state['source_exit_observations']={}
            self.store.save()
            self.expire_pending(counts,'5 minute deadline: source scan unavailable')
            errors.append('source scan incomplete: '+str(exc))
            self.last = dict(counts=counts, errors=errors, scanned_at=now)
            return
        if self.c.get('copy_event_combinations'):
            from .events import recover_event_scales
            recover_event_scales(self,holdings,counts)
            from .events import reconcile_event_owners
            reconcile_event_owners(self,holdings,counts,errors)
            from .events import refresh_event_intents
            refresh_event_intents(self,holdings)
        # Activity cursors skip old trades on restart to avoid replaying closed
        # markets. Recover only source positions that are open now; SignalWatch
        # rebuilds their current inventory from confirmed activity and applies
        # the stale-entry price guard before any order can be submitted.
        signal_watch=getattr(self,'signal_watch',None)
        if signal_watch:
            signal_watch.reconcile_active_positions(eligible_holdings)
        for pos in self.store.opened():
            pos['current_source_count']=len({name for name,rows in holdings for x in rows
                if x.get('conditionId')==pos['condition'] and str(x.get('asset'))==pos['token']
                and number(x.get('size',0))>0.05})
        groups=self.stable_entry_groups(groups,counts)
        self.follow_sources(holdings,groups,counts,errors,snapshot_at=now)
        if self.c.get('copy_event_combinations'):
            from .events import service_event_intents
            service_event_intents(self,holdings,groups,counts,errors,snapshot_at=now)
        self.process_pending(groups,counts,errors)
        candidates = []
        for cid, ps in groups.items():
            if cid in self.store.state.get('entry_no_retry',{}):
                counts['already_seen']+=1;continue
            if self.store.state.get('entry_retry_after',{}).get(cid,0)>time.time():
                counts['entry_cooldown']+=1;continue
            if cid in self.store.state['positions'] or cid in self.pending():
                counts['already_seen'] += 1; continue
            reason = preliminary_filter(ps, time.time(), self.c)
            if reason:
                if reason not in {'outside_horizon','spread','already_resolved'}:
                    counts[reason] += 1
                continue
            try:
                m = self.api.market(cid)
                reason = eligible_market(m, time.time(), self.c)
                if reason:
                    if reason not in {'outside_horizon','spread','already_resolved'}:
                        counts[reason] += 1
                    continue
                b = self.event_book(str(ps[0]['asset']),ps[0].get('_event_key'))
                row, reason = candidate(m, ps, b, self.c, time.time())
                if row:
                    candidates.append((row, m, ps))
                    counts['qualified']=len(candidates)
                elif reason not in {'outside_horizon','spread','already_resolved'}:
                    counts[reason] += 1
            except (MarketUnavailable,StaleBook):
                pass
            except (requests.RequestException, ValueError, KeyError, TypeError) as exc:
                counts['data_error'] += 1; errors.append(f'{cid}: {exc}')
        candidates.sort(key=lambda x:self.allocation_rank(x[0]))
        counts['qualified'] = len(candidates)
        fast=[r for r in self.store.state.get('entry_candidates',[]) if r.get('signal_feed') and time.time()-r.get('checked_at',0)<60 and not self.active_event(r)]
        merged={r['condition']:r for r in [dict(row) for row,_,_ in candidates if not self.active_event(row)]+fast}
        self.store.state['entry_candidates']=list(merged.values())
        if candidates:
            try:
                fresh = [(name, self.source_positions(name, w)) for name, w in self.traders
                         if w not in self.store.state.get('excluded_sources', {})]
                fresh_groups, _ = self.entry_groups(self.filter_sources(fresh, counts))
                fresh_groups=self.stable_entry_groups(fresh_groups,counts)
            except (requests.RequestException, ValueError, KeyError, TypeError) as exc:
                self.store.save()
                self.expire_pending(counts,'source recheck unavailable')
                errors.append('source recheck incomplete: '+str(exc))
                self.last = dict(counts=counts, errors=errors, scanned_at=now)
                return
        if candidates:self.entry_sources(fresh_groups)
        remaining=list(candidates)
        while remaining:
            old,m,ps=remaining.pop(0)
            if self.c.get('copy_event_combinations') and old.get('event_requirements'):
                from .events import enter_event
                try:
                    if enter_event(self,old,candidates,fresh_groups,counts):continue
                except (requests.RequestException,ValueError,KeyError,TypeError) as exc:
                    errors.append('event entry '+old.get('event_key','')+': '+str(exc));continue
            try:
                # A long scan must not execute against an old book.
                ps = fresh_groups.get(old['condition'], [])
                if not ps or str(ps[0]['asset']) != old['token']:
                    counts['source_changed'] += 1; continue
                m = self.api.market(old['condition'])
                book = self.event_book(old['token'],old.get('event_key'))
                row, reason = candidate(m, ps, book, self.c, time.time())
                if row is None:
                    if reason not in {'outside_horizon','spread','already_resolved'}:
                        counts['recheck_'+reason] += 1
                    continue
                if row['condition'] in self.pending() or any(p['condition']==row['condition'] for p in self.store.opened()):continue
                if self.c.get('limit_entry_seconds',0)>0:
                    pending=pending_limit_entry(self.c,row,book)
                    if pending is not None:
                        self.execute('PENDING',pending)
                        counts['placed']+=1
                        continue
                    counts['limit_not_created']+=1
                    runtime=getattr(self,'runtime',None)
                    if runtime:runtime.info('LIMIT ORDER NOT CREATED | no valid maker price | %s | ask %.3f offset %dc',
                        row.get('title') or row['condition'],
                        levels(book,'asks')[0][0] if levels(book,'asks') else 0.,
                        self.c.get('limit_entry_price_offset_cents',2))
                    continue
                row.pop('rank'); row['opened_at'] = time.time()
                row['mark_value'] = liquidation(book, row['quantity'], row['rate'], row['exponent'])
                row['mark_gross'] = liquidation(book,row['quantity'],0,row['exponent'])
                row['marked_at'] = time.time()
                self.execute('BUY', row); counts['bought'] += 1
            except (MarketUnavailable,StaleBook):
                pass
            except (requests.RequestException, ValueError, KeyError, TypeError) as exc:
                errors.append('live buy: '+str(exc))
        queued_rows=[row for row,_,_ in candidates if row['condition'] not in self.store.state['positions'] and row['condition'] not in self.pending()]
        counts['queued']=len(queued_rows)
        self.last = dict(counts=counts, errors=errors, scanned_at=now)
        self.store.state['last_completed_scan']=dict(counts=dict(counts),scanned_at=time.time())
        self.store.save()


# Match the existing bot's bright green, cyan and grey terminal palette.
RESET='\033[0m'
GREEN='\033[38;5;46m'
TRADER_GREEN='\033[38;5;108m'
RED='\033[38;5;196m'
CYAN='\033[38;5;51m'
GREY='\033[38;5;245m'
DARK_GREY='\033[38;5;240m'
WHITE='\033[97m'
YELLOW='\033[38;5;226m'
LIGHT_GREEN='\033[38;5;120m'
BLUE='\033[38;5;75m'
MUTED_BLUE='\033[38;5;109m'
PURPLE='\033[38;5;201m'
SOFT_PURPLE='\033[38;5;183m'


def event_side_colors(slots):
    """Assign distinct neighbouring group colours; singletons keep side colours."""
    counts=collections.Counter(p.get('event_key') for p in slots if p and p.get('event_key'))
    palette=('\033[38;5;75m','\033[38;5;183m','\033[38;5;215m',
             '\033[38;5;117m','\033[38;5;177m','\033[38;5;223m')
    colors={}
    for p in slots:
        key=p.get('event_key') if p else None
        if key and counts[key]>1 and key not in colors:
            colors[key]=palette[len(colors)%len(palette)]
    return colors


def rotation_reservations(state, now):
    return {cid for cid,p in state['positions'].items()
            if p['status']=='sold' and ((p.get('sale_reason')=='source exit' and now<p.get('sold_at',0)+900)
                or state.get('manual_resume_events',{}).get(p.get('event_key'),0)>now) and cid not in state.get('pending',{})}


def event_identity(row):
    return row.get('event_key') or 'market:'+row['condition'].split('|',1)[0]


def completed_event_results(state):
    """One cumulative result per fully closed event, across all retained lots."""
    history=list(state['positions'].values())+state.get('closed_positions',[])
    identities={}
    for p in history:
        if p.get('event_key'):
            identities[p['condition'].split('|',1)[0]]=p['event_key']
    for key,scale in state.get('event_scales',{}).items():
        for cid in scale.get('members',{}):
            identities.setdefault(cid.split('|',1)[0],key)
    def identity(p):
        return p.get('event_key') or identities.get(p['condition'].split('|',1)[0]) or event_identity(p)
    groups=collections.defaultdict(list)
    for p in history:
        if p['status']!='voided':groups[identity(p)].append(p)
    pending=[dict(p.get('row',p),condition=cid) for cid,p in state.get('pending',{}).items()]
    pending.extend(dict(o.get('row',{}),condition=o['condition'])
                   for o in state.get('live_orders',{}).values() if not o.get('done'))
    blocked={identity(p) for p in pending}
    results=[]
    for key,positions in groups.items():
        if key in blocked or any(p['status'] not in ('sold','settled') for p in positions):continue
        # Terminal pnl already includes partial exits and their fees. Adding
        # partial_pnl again would double-count those cash flows.
        results.append(dict(event_key=key,pnl=sum(p.get('pnl',0) for p in positions),
                            closed_at=max(p.get('sold_at') or p.get('settled_at') or 0 for p in positions)))
    return results


def exited_dust(p):
    """Hide only tiny remnants of a confirmed full source-exit sale."""
    sales=p.get('partial_sales',[])
    return (p.get('status')=='open' and 0<=p.get('quantity',0)<.05
            and bool(sales) and sales[-1].get('close_all')
            and sales[-1].get('reason')=='source exit')


def position_layout(positions,c,now):
    def grouped(rows):
        events={}
        for p in rows:
            key=event_identity(p)
            events.setdefault(key,[]).append(p)
        def end(p):return float(p['end']) if p.get('end') is not None else float('inf')
        return [p for key in sorted(events,key=lambda k:(min(end(p) for p in events[k]),k))
                for p in sorted(events[key],key=lambda p:(end(p),p['condition']))]
    return grouped([p for p in positions if not exited_dust(p)])


def display_market_price(p):
    """Best currently executable sell price for an open position (best bid).

    The midpoint is not executable and can be especially misleading when the
    spread is wide. Keep the displayed quote aligned with the side used by the
    liquidation PnL calculation.
    """
    cached=p.get('quote_status','ok') in ('stale','error','unavailable')
    bid=p.get('last_quote_bid') if cached else p.get('bid')
    return bid


def display_market_pnl(p):
    price=display_market_price(p)
    return None if price is None else (price-p['avg_price'])*p['quantity']


def display_liquidation_pnl(p):
    """Net exit value for the whole remaining position, using bid depth and fees."""
    if p.get('quote_status','ok')!='ok' or p.get('mark_value') is None:return None
    return p['mark_value']-p['debit']


def display_cached_liquidation_pnl(p):
    """Display only: never use a cached valuation to authorize an order."""
    current=display_liquidation_pnl(p)
    if current is not None:return current
    # Conservative display only: a successfully read empty/near-zero bid book
    # with insufficient depth is valued at zero. A failed fetch is not zero.
    bid=p.get('bid')
    if not p.get('mark_refresh_pending') and (
            p.get('quote_status')=='no_bid' or
            (p.get('quote_status')=='ok' and bid is not None and 0<=bid<.005)):
        return -p['debit']
    if p.get('quote_status') in ('stale','error','unavailable'):
        value=p.get('last_quote_value')
        if value is not None:return value-p['debit']
    return None


def actionable_event_intent_ids(state):
    """Event intents with any uncopied source-ratio quantity."""
    from .market_event import event_is_stopped
    positions=state.get('positions',{})
    result=set()
    for cid,intent in state.get('event_intents',{}).items():
        pos=positions.get(cid)
        if state.get('entry_no_retry',{}).get(cid)==intent.get('token'):continue
        if pos and pos.get('status')!='open':continue
        if event_is_stopped(intent.get('event_key'),state.get('manual_event_exits',{})):continue
        if intent.get('reason')=='rebalance_tolerance':continue
        own=logical_position_quantity(state,pos) if pos else 0.
        if float(intent.get('target_quantity',0))-own>1e-8:
            result.add(cid)
    return result


def event_composition_gaps(state, deficits_only=False):
    """Show buy deficits and sell excesses above the execution share tolerance."""
    from .market_event import event_is_stopped
    result={};positions=state.get('positions',{})
    opened={p.get('event_key') for p in positions.values() if p.get('status')=='open'}
    for key,scale in state.get('event_scales',{}).items():
        if key not in opened or event_is_stopped(key,state.get('manual_event_exits',{})):continue
        targets=state.get('event_source_targets',{}).get(key)
        if targets is None:
            # Upgrade fallback: last recorded source quantities, not just the
            # subset large enough to be actionable under exchange minimums.
            targets={cid:dict(token=scale.get('members',{}).get(cid),target_quantity=scale['factor']*size)
                     for cid,size in scale.get('budget_source_sizes',{}).items()}
        for cid,target in targets.items():
            pos=positions.get(cid)
            intent=state.get('event_intents',{}).get(cid,{})
            if state.get('entry_no_retry',{}).get(cid)==target.get('token'):continue
            if pos and pos.get('status')!='open':continue
            wanted=target['target_quantity']
            if pos and abs(wanted-pos.get('minimum_sale_target',-1))<1e-8:continue
            own=pos.get('quantity',0) if pos and pos.get('token')==target.get('token') else 0
            from .reconcile import quantity_delta
            delta=quantity_delta(wanted,own,accepted_buy_excess(state,pos or {}))
            gap=delta.buy
            excess=delta.sell
            reference=state.get('event_intents',{}).get(cid,{}).get('reference_price')
            # New legs below the trading threshold are retained as targets,
            # but are not actionable deficits. Held-leg additions may round up.
            buy_gap=gap>0 and (own>0 or material_rebalance(gap,reference))
            sell_price=(pos or {}).get('bid')
            if buy_gap or (not deficits_only and excess>=.01 and sell_price is not None and sell_price>0):
                result[cid]=dict(target,event_key=key,reason='buy_required' if buy_gap else 'sell_required',
                                 required_quantity=gap if buy_gap else excess)
    return result


def incomplete_event_keys(state):
    """Events still needing a non-dust buy, or awaiting an existing buy fill."""
    keys={state['event_intents'][cid].get('event_key') for cid in actionable_event_intent_ids(state)}
    keys.update(r['event_key'] for r in event_composition_gaps(state).values())
    for order in state.get('live_orders',{}).values():
        if not order.get('done') and order.get('side')=='BUY':
            keys.add(order.get('row',{}).get('event_key'))
    for pending in state.get('pending',{}).values():
        keys.add(pending.get('row',pending).get('event_key'))
    return keys-{None}-set(state.get('manual_event_exits',{}))


def pending_reason_code(reason):
    """Compact UI labels; unknown/missing reasons stay neutral."""
    reason=str(reason or '').split(':',1)[0]
    if reason.startswith('event_'):reason=reason[6:]
    groups={
        'cash':{'balance','insufficient_balance','cash_reserve','balance_below_minimum'},
        'price':{'entry_price_distance'},
        'min':{'minimum','rebalance_tolerance','rounding'},
        'data':{'source_not_ready','unavailable','stale_book','empty_book','trader_scale_waiting','inventory_wait'},
        'book':{'insufficient_ask_depth','spread','crossed_book'},
        'cap':{'budget_limit','capacity'},
        'sell':{'rebalance_sale'},
        'ratio':{'ratio_mismatch','coverage_lost','incomplete'},
        'order':{'order','busy','awaiting_execution','started','external_order'},
        'err':{'error'},
    }
    return next((code for code,reasons in groups.items() if reason in reasons),'wait')


def pending_event_summary(state):
    """All retained tasks, including sub-minimum targets; independent of highlighting."""
    rows={cid:dict(p.get('row',p),reason='order') for cid,p in state.get('pending',{}).items()}
    for order in state.get('live_orders',{}).values():
        if not order.get('done'):
            rows[order['condition']]=dict(order.get('row',{}),reason='order',order_info=order)
    deferred_cash_events=set(state.get('deferred_cash_entries',{}))
    for cid in sorted(state.get('event_intents',{})):
        intent=state['event_intents'][cid]
        if intent.get('event_key') in deferred_cash_events:continue
        if state.get('entry_no_retry',{}).get(cid)!=str(intent.get('token') or ''):
            rows.setdefault(cid,dict(intent))
    for cid,row in event_composition_gaps(state,deficits_only=True).items():
        rows.setdefault(cid,row)
    for cid,wait in state.get('inventory_waits',{}).items():
        pos=state.get('positions',{}).get(cid,{})
        # Terminal positions cannot have a live token-balance mismatch. Old
        # waits left behind after settlement must not inflate the pending UI.
        if pos.get('status') in ('sold','settled','voided'):continue
        rows[cid]=dict(pos,condition=cid,event_key=wait.get('event_key') or pos.get('event_key'),
                       reason='inventory_wait',inventory_wait=wait)
    events={}
    for cid,row in rows.items():
        pos=state.get('positions',{}).get(cid,{})
        key=row.get('event_key') or pos.get('event_key')
        label=(key.replace('-',' ') if key else row.get('title') or pos.get('title') or cid)
        group=events.setdefault(key or cid,dict(event_key=key,label=label,count=0,reasons=[],explanations=[]))
        group['count']+=1
        reason=pending_reason_code(row.get('reason'))
        if reason not in group['reasons']:group['reasons'].append(reason)
        from .messages import pending_explanation
        explanation=pending_explanation(row.get('reason'))
        inventory=row.get('inventory_wait')
        if inventory:
            explanation=(f"{inventory.get('operation','операция')}: баланс токена не совпал "
                         f"(учёт {inventory.get('expected',0):.2f}, биржа {inventory.get('actual',0):.2f}); "
                         'повторная сверка')
        order=row.get('order_info')
        if order:
            new=pos.get('status')!='open'
            side='купить' if order.get('side')=='BUY' else 'продать'
            outcome=str(row.get('outcome') or pos.get('outcome') or '?')
            outcome=' '.join(outcome.split())[:24]
            exchange_status=str(order.get('exchange_status') or '').upper()
            if order.get('cancel_reason')=='current ask below configured copy-buy floor' and not order.get('done'):
                state_label='цена ниже 1¢; отменяю ордер и сверяю исполнение'
            elif order.get('recovery_wait_reason') and not order.get('accounted'):
                state_label='исполнение/отмена ещё не подтверждены; сверяю ордер'
            elif exchange_status=='DELAYED':
                state_label='задержка матчинга (биржа: DELAYED)'
            elif exchange_status=='LIVE':
                state_label='лимитный ордер в стакане'
            elif exchange_status in ('MATCHED','FILLED'):
                state_label='сделка ожидает подтверждения'
            elif order.get('submission_status')=='DELAYED' and not order.get('accounted'):
                state_label='ожидает актуального статуса биржи'
            else:
                state_label=explanation
            age=f"; {max(0,int(time.time()-order['created_at']))}s" if order.get('created_at') else ''
            explanation=f"{'новая позиция: ' if new else ''}{side} {outcome} {order.get('quantity',0):g} ток.; {state_label}{age}"
        if row.get('reason') in ('buy_required','sell_required'):
            explanation+=f" {row.get('required_quantity',0):.2f} ток."
        if explanation not in group['explanations']:group['explanations'].append(explanation)
    return list(events.values())


def outcome_symbol(outcome):
    # A numeric team prefix must not merge with the adjacent token count.
    return next((char.upper() for char in outcome if char.isalpha()), '?')


def compact_log_market_title(title, max_chars=42):
    """Shorten long market names for the terminal while keeping useful context."""
    value=' '.join(str(title or '').split())
    if len(value)<=max_chars:return value
    separator=' ... '
    keep=max_chars-len(separator)
    head=(keep*55+50)//100
    tail=keep-head
    return value[:head].rstrip()+separator+value[-tail:].lstrip()


def render(store, c, status, page=0, height=None, width=140, color=False, hyperlinks=False):
    import unicodedata
    def link_escape(url):
        import hashlib
        # tmux 3.4 allocates every anonymous opening separately and evicts old
        # links at 5000 entries. Reuse one identity per URL across all frames.
        # Native OSC 8 keeps link metadata attached to tmux's actual cells;
        # DCS passthrough bypasses that grid and is unsafe during redraws.
        params='id=copy-'+hashlib.sha256(url.encode()).hexdigest()[:20] if url else ''
        return '\033]8;'+params+';'+url+'\033\\'
    def cells(text):
        return sum(0 if unicodedata.combining(x) else 2 if unicodedata.east_asian_width(x) in ('W','F') else 1 for x in text)
    def line(*parts):
        # Clip printable characters BEFORE wrapping in ANSI; never cut an escape.
        result=[]; remaining=max(1,width-1)
        for text, tint in parts:
            from .i18n import localize
            text=''.join(x if x.isprintable() else ' ' for x in localize(text))
            clipped=''
            for char in text:
                n=cells(char)
                if n>remaining:break
                clipped+=char;remaining-=n
            if clipped:
                end_link=link_escape('') if hyperlinks and ']8;' in (tint or '') else ''
                start_reset=link_escape('') if hyperlinks else ''
                result.append(start_reset+(tint or GREY)+clipped+end_link+RESET if color else clipped)
            if remaining<=0:break
        return ''.join(result)
    def compact(text, limit):
        text=' '.join(str(text).split())
        if cells(text)<=limit:return text
        out=''
        for char in text:
            if cells(out+char)>limit:break
            out+=char
        return out.rstrip()
    def field(text, size):
        text=compact(text,size)
        return text+' '*max(0,size-cells(text))
    def right_field(text,size):
        text=compact(text,size)
        return ' '*max(0,size-cells(text))+text
    def pnl(value):
        if value is None:return ('      --',GREY)
        return (f'{value:+8.2f}',GREEN if value>0 else RED if value<0 else GREY)
    ps=sorted(store.opened(),key=lambda p:(p['end'] if p.get('end') is not None else float('inf'),p['condition']))
    def current_position_pnl(p):
        # Keep the displayed PNL tied to the exact same local bid used for the
        # row's current price. The telemetry snapshot is asynchronous and may
        # lag a fresh CLOB mark, which made the price look current while PNL
        # remained frozen at the previous accepted snapshot.
        return display_market_pnl(p)
    def displayed_pnl(p):
        return display_pnl_by_position.get((p['condition'],p.get('token')))
    current_pnls=[current_position_pnl(p) for p in ps]
    known_current_pnls=[value for value in current_pnls if value is not None]
    # The header totals the same bot-tracked open positions shown below;
    # account-wide telemetry can also contain holdings absent from this table.
    unreal=sum(known_current_pnls) if known_current_pnls else (0. if not ps else None)
    s=store.state
    closed=completed_event_results(s)
    wins=sum(p.get('pnl',0)>0 for p in closed)
    wr_percent=str(round(100*wins/len(closed))) if closed else '-'
    wr_tint=GREEN if closed and 100*wins>=66*len(closed) else RED if closed else GREY
    history=list(s['positions'].values())+s.get('closed_positions',[])
    live_buy_orders=[order for order in s.get('live_orders',{}).values()
                     if str(order.get('side','')).upper()=='BUY' and order.get('fills')]
    combo_buy_orders=[order for order in s.get('combo_orders',{}).values()
                      if str(order.get('side','')).upper()=='BUY' and order.get('status')=='FILLED']
    purchase_count=len(live_buy_orders)+len(combo_buy_orders)
    limit_purchase_count=sum(bool(order.get('maker')) for order in live_buy_orders)
    source_sales=sum((p.get('sale_reason')=='source exit' and p.get('sold_at') is not None)+len(p.get('partial_sales',[])) for p in history)
    accounted=[p for p in list(s['positions'].values())+s.get('closed_positions',[]) if p['status']!='voided']
    fees=(sum(p.get('entry_fees_total',p.get('fees',0))+(p.get('sale_fees') or 0)+p.get('partial_sale_fees',0) for p in accounted)
          +sum(float(p.get('fees') or 0) for p in s.get('combo_positions',{}).values()))
    fee_text=f'{fees:.2f}'
    def signed_header_value(value):
        rounded=round(float(value),2)
        return '0.00' if rounded==0 else f'{rounded:+.2f}'
    # This display uses the latest known CLOB account valuation. Trading still
    # requires a fresh successful account reconciliation.
    portfolio_value=s.get('account_portfolio_value')
    balance_text='--' if portfolio_value is None else f'{portfolio_value:.2f}'
    from .i18n import localize
    header_language=str(c.get('interface_language') or 'en')
    def header_label(source):
        return localize(source,header_language).lower()
    runtime_status=str(status.get('instance_status') or 'LIVE').upper()
    if runtime_status not in {'LIVE','IDLE','STARTING','STOPPING','RESETTING'}:
        runtime_status='LIVE'
    header=[('CRYPTO CARTEL ',CYAN),(runtime_status,YELLOW),(' ИНСТАНС ',GREY),
                (str(c.get('instance_no') or '—'),GREEN),('  '+header_label('ПОРТФЕЛЬ')+': ',GREY),(balance_text,BLUE),
                ("  "+header_label('НАЛИЧНЫЕ')+": ",GREY),(f"{s['cash']:.2f}",GREEN),
                ('  rpnl: ',GREY),(signed_header_value(s['realized']),BLUE if round(float(s['realized']),2)==0 else GREEN if s['realized']>0 else RED),
                ('  fees: ',GREY), (fee_text,BLUE), ('  current pnl: ',GREY),
                ('--' if unreal is None else signed_header_value(unreal),GREY if unreal is None else BLUE if round(float(unreal),2)==0 else GREEN if unreal>0 else RED),
                ('  wr: ',GREY),(str(wins),BLUE if wins==0 else GREEN),(' ',GREY),
                (str(len(closed)),GREY)]
    if closed:header.extend([(' ',GREY),(f'{wr_percent} ',wr_tint),('%',DARK_GREY)])
    lines=[line(*header)]
    # Fixed 5 x 20 viewport; overflow pages retain every existing position.
    incomplete_events=incomplete_event_keys(s)
    from .basket_guard import covered_event_keys
    covered_events=covered_event_keys(s)
    display_now=time.time()
    slots=position_layout(ps,c,display_now)
    # Use one gross current-price PNL formula for both cards and the header.
    display_pnl_by_position={(p['condition'],p.get('token')):current_position_pnl(p)
                             for p in slots}
    side_colors=event_side_colors(slots)
    def owner_identity(p):
        source=s.get('event_scales',{}).get(p.get('event_key'),{}).get('source') or p.get('event_source')
        if not source and len(p.get('sources',[]))==1:source=p['sources'][0]
        wallet=(p.get('source_wallets',{}).get(source) or c.get('_source_wallets',{}).get(source) or
                next((t.get('wallet','') for t in c['traders'] if t['name']==source),'')).lower()
        return source or c.get('instance_no','—'),wallet

    per_column=10
    columns=4
    positions_per_page=columns*per_column*2
    pages=max(1,math.ceil(len(slots)/positions_per_page))
    offset=((page//10)%pages)*positions_per_page
    if pages>1:lines.append(line((f' Positions {offset+1}–{min(offset+positions_per_page,len(slots))} of {len(slots)}',GREY)))
    cell_width=max(1,(width-1-2*(columns-1))//columns)
    def card(index,show_number):
        if index>=len(slots):return [(' '*cell_width,GREY)]
        p=slots[index]
        if p is None:
            return [(f'{index+1:3} ' if show_number else '',DARK_GREY),(field('-',max(0,cell_width-(4 if show_number else 0))),GREY)]
        value=displayed_pnl(p)
        quote_status=p.get('quote_status','ok')
        cached=quote_status in ('stale','error','unavailable') and p.get('last_quote_bid') is not None
        outcome=p['outcome']
        side=outcome_symbol(outcome)
        tint=side_colors.get(p.get('event_key'),GREEN)
        bid='--' if p.get('bid') is None else f"{p['bid']:.3f}"
        if cached:bid=f"{p['last_quote_bid']:.3f}"
        elif quote_status=='no_bid':bid='--'
        elif quote_status=='error':bid='ERR'
        elif quote_status=='stale':bid='--'
        elif quote_status=='unavailable':bid='NA'
        quote_value=display_market_price(p)
        if quote_value is not None:bid=f'{quote_value:.3f}'
        gained_over_ten=(quote_value is not None and p.get('avg_price') is not None
                        and quote_value-p['avg_price']>.10+1e-9)
        dropped_over_twenty=(quote_value is not None and p.get('avg_price') is not None
                             and p['avg_price']-quote_value>.20+1e-9)
        bid_tint=MUTED_BLUE if bid.replace('.','',1).isdigit() and (
            dropped_over_twenty or (float(bid)<=.40 and not gained_over_ten)) else BLUE
        incomplete=p.get('event_key') in incomplete_events
        if incomplete:tint=YELLOW
        if p.get('event_key') in covered_events:tint=LIGHT_GREEN
        profit='--' if value is None else f'{value:+.2f}'
        entry_price='--' if p.get('avg_price') is None else f"{p['avg_price']:.3f}"
        current_price=f'{quote_value:.3f}' if quote_value is not None else bid
        title=p['title'].removeprefix('Will ')
        identity,owner_wallet=owner_identity(p)
        owner_tint=TRADER_GREEN
        if hyperlinks and color and owner_wallet and identity!='—':
            owner_tint+=link_escape('https://polymarket.com/profile/'+owner_wallet)
        tokens=str(min(99,max(0,math.floor(p['quantity']+.5))))
        parts=[(f'{index+1:3} ' if show_number else '',DARK_GREY),(side,tint),
               (field(tokens,2),tint),
               (right_field(entry_price,6),GREY),(' ',GREY),
               (right_field(current_price,6),bid_tint),
               (right_field(profit,7),GREEN if value is not None and value>0 else RED if value is not None and value<0 else GREY)]
        owner_index=None
        if len(c.get('traders') or [])>1:
            owner_index=len(parts)
            owner=str(identity).zfill(2) if str(identity).isdigit() else str(identity)
            owner_key=str(identity).strip().casefold()
            owner_wallet_key=str(owner_wallet or '').strip().casefold()
            is_trader=any(owner_key in {
                str(t.get('name') or '').strip().casefold(),
                str(t.get('wallet') or '').strip().casefold()
            } or (owner_wallet_key and owner_wallet_key==str(t.get('wallet') or '').strip().casefold())
              for t in c.get('traders',[]) if isinstance(t,dict))
            owner=display_trader_name(owner,c.get('hide_traders',False) and is_trader)
            parts.append((field(owner,6),owner_tint))
        parts.append((' ',GREY))
        used=sum(cells(t) for t,_ in parts)
        if bid=='1.000' and not cached:parts=[(text,GREEN) for text,_ in parts]
        if owner_index is not None:parts[owner_index]=(parts[owner_index][0],owner_tint)
        parts[-1]=(' ',GREY)
        parts[0]=(parts[0][0],DARK_GREY)
        parts[1]=(side,tint)
        parts[2]=(parts[2][0],tint)
        parts[3]=(parts[3][0],GREY)
        title_tint=GREEN if bid=='1.00' and not cached else GREY
        if hyperlinks and color:
            url=polymarket_market_url(p.get('event_key'),p.get('slug'))
            if url:title_tint+=link_escape(url)
        if cell_width>used:
            title_text=compact(title,cell_width-used)
            parts.append((title_text,title_tint))
            parts.append((' '*max(0,cell_width-used-cells(title_text)),GREY))
        # Clip each cell independently to preserve the four-column grid.
        result=[];remaining=cell_width
        for text,tint in parts:
            clipped=compact(text,remaining) if cells(text)>remaining else text
            if remaining>0:result.append((clipped,tint))
            remaining-=cells(clipped)
            if remaining<=0:break
        return result
    for block in range(2):
        block_offset=offset+block*columns*per_column
        if block_offset>=len(slots):break
        if block:lines.append('')
        for row in range(min(per_column,len(slots)-block_offset)):
            parts=[]
            for column in range(columns):
                if column:parts.append(('  ',GREY))
                parts.extend(card(block_offset+column*per_column+row,True))
            lines.append(line(*parts))
    if not slots:
        from .last_market import empty_positions_message
        empty_message=empty_positions_message(s,c,display_now)
        if empty_message:lines.append(line((empty_message,GREY)))
    combo_positions=[p for p in s.get('combo_positions',{}).values()
                     if p.get('status')=='open' and float(p.get('quantity') or 0)>1e-8]
    combo_positions.sort(key=lambda p:(p.get('opened_at',0),p.get('condition','')))
    market_ids={str(p.get('condition') or '').split('|',1)[0] for p in ps if p.get('condition')}
    for combo in combo_positions:
        legs=combo.get('legs') or []
        leg_markets={str(leg.get('condition_id') or leg.get('conditionId') or
                         leg.get('leg_condition_id') or '').split('|',1)[0]
                     for leg in legs if isinstance(leg,dict)}
        market_ids.update(market_id for market_id in leg_markets if market_id)
        if not leg_markets and combo.get('condition'):
            market_ids.add(str(combo['condition']).split('|',1)[0])
    market_count=len(market_ids)
    position_count=len(ps)+len(combo_positions)
    combo_decisions=sorted(s.get('combo_decisions',{}).values(),key=lambda p:p.get('at',0),reverse=True)
    if combo_positions or combo_decisions:
        lines.append(line((' COMBO positions',CYAN),(f' {len(combo_positions)} ',CYAN)))
        for pos in combo_positions:
            lines.append(line(('  COMBO ',CYAN),(f"{pos['quantity']:.4f} @ {pos.get('avg_price',0):.4f}  ",BLUE),
                              (pos.get('title') or pos.get('condition','Combo position'),GREY),
                              (f"  RPNL {float(pos.get('realized_pnl') or 0):+.2f}",GREEN if float(pos.get('realized_pnl') or 0)>0 else RED if float(pos.get('realized_pnl') or 0)<0 else GREY)))
            for leg in pos.get('legs',[]):
                market=leg.get('market_title') or leg.get('title') or leg.get('question') or leg.get('leg_condition_id') or 'Combo leg'
                outcome=leg.get('outcome_label') or leg.get('outcome') or ''
                status=leg.get('status') or ''
                lines.append(line(('    └ ',DARK_GREY),(f'{market}  {outcome}  {status}',GREY)))
        for decision in combo_decisions[:4]:
            if decision.get('status')!='FILLED':
                lines.append(line(('  COMBO ',CYAN),(decision.get('status',''),YELLOW),
                                  ('  '+(decision.get('text') or decision.get('condition_id','')),GREY)))
    lines.append('')
    counts=status.get('counts',{})
    active_conditions={o['condition'] for o in s.get('live_orders',{}).values() if not o.get('done')}
    summaries=pending_event_summary(s)
    pending_count=sum(item['count'] for item in summaries)
    active=[o for o in s.get('live_orders',{}).values() if not o.get('done')]
    fresh=time.time()-s.get('exchange_orders_checked_at',0)<90
    ids=set(s.get('exchange_open_order_ids',[])) if fresh else set()
    confirmed=[o for o in active if o.get('maker') and o['id'].lower() in ids]
    limit_count=len(confirmed) if fresh else '--'
    scan_fields=[]
    scan_fields_to_show=[('обрабатывается',pending_count)]
    if c.get('limit_entry_enabled',False):
        scan_fields_to_show.insert(0,('лимитные ордера',limit_count))
    for label,value in scan_fields_to_show:
        scan_fields.extend([(f'  {label}: ',GREY),(str(value),BLUE)])
    stats_header=[(' рынки: ',GREY),(str(market_count),BLUE),
                  ('  позиции: ',GREY),(str(position_count),BLUE),
                  ('  покупки: ',GREY),(str(purchase_count),BLUE)]
    if c.get('limit_entry_enabled',False):
        stats_header.extend([('  лимитные покупки: ',GREY),(str(limit_purchase_count),BLUE)])
    stats_header.extend(scan_fields)
    lines.insert(1,line(*stats_header))
    lines.insert(2,'')
    stats_start=len(lines)
    lines.append('')
    lines.append(line(('  ver. 2.14.60',DARK_GREY)))
    lines.append('')
    guard=c.get('_license_guard')
    runtime_status=guard.runtime_status() if guard and hasattr(guard,'runtime_status') else ''
    if runtime_status:
        lines.append(line((' '+runtime_status,YELLOW)))
    if counts.get('copy_registry_unavailable'):
        lines.append(line(("copy registry unavailable",YELLOW)))
    from .messages import error_explanation
    from .i18n import localize
    errors=status.get('errors',[])
    network_error_count=sum(1 for error in errors if temporary_network_error(error))
    if network_error_count:
        error_language=str(c.get('interface_language') or 'en')
        lines.append(line((' NETWORK: ',YELLOW),
                          (localize('временная ошибка соединения',error_language),YELLOW)))
    explanations=collections.Counter(error_explanation(e) for e in errors if not temporary_network_error(e))
    for explanation,count in explanations.items():
        import textwrap
        detail=explanation+(f' (×{count})' if count>1 else '')
        label=' ERROR: '
        for index,chunk in enumerate(textwrap.wrap(detail,width=max(12,width-len(label)-2))):
            lines.append(line((label if index==0 else ' '*len(label),RED),(chunk,RED)))
    market_stats=lines[stats_start:]
    del lines[stats_start:]
    selected=c.get('assigned_trader',{})
    display_traders=c.get('assigned_traders')
    if not isinstance(display_traders,list) or not display_traders:
        display_traders=c.get('traders') or [selected]
    categories=c.get('market_categories') if isinstance(c.get('market_categories'),list) else []
    language=str(c.get('interface_language') or 'en')
    from .i18n import localize
    trader_label=localize('ТРЕЙДЕР',language)
    ratio_label=localize('коэффициент копирования',language)+':'
    topics_label=localize('разрешённые категории',language)+':'
    compact_crypto_labels={
        'crypto_long':'крипто долгосрочные',
        'crypto_5m':'крипто 5 мин',
        'crypto_15m':'крипто 15 мин',
        'crypto_1h':'крипто 1 час',
        'crypto_4h':'крипто 4 часа',
    }
    trader_rows=[]
    for trader in display_traders:
        if not isinstance(trader,dict):continue
        raw_name=' '.join(str(trader.get('name') or trader.get('wallet') or 'assigned trader').split())
        shown_name=display_trader_name(raw_name,c.get('hide_traders',False))
        name=(compact(shown_name,31)+'…' if cells(shown_name)>32 else compact(shown_name,32))
        ratio=trader.get('multiplier',trader.get('ratio',selected.get('multiplier')))
        try:ratio_text=f'{float(ratio):.4f}' if ratio is not None else None
        except (TypeError,ValueError,OverflowError):ratio_text=None
        wallet=str(trader.get('wallet') or '').strip().lower()
        trader_tint=BLUE
        if hyperlinks and color and re.fullmatch(r'0x[a-f0-9]{40}',wallet):
            trader_tint+=link_escape('https://polymarket.com/profile/'+wallet)
        topics=[]
        if not c.get('_standalone_mode'):
            filters=trader.get('marketFilters',trader.get('market_filters'))
            if not isinstance(filters,dict):filters=c.get('market_filters')
            if not isinstance(filters,dict):filters={}
            for category in categories:
                if not isinstance(category,dict) or category.get('enabled') is False:continue
                code=str(category.get('code') or '')
                if code and filters.get(code,True) is True:
                    labels=category.get('labels')
                    label=(labels.get(language) if isinstance(labels,dict) else None) or category.get('label') or code
                    if code in compact_crypto_labels:
                        label=localize(compact_crypto_labels[code],language)
                    topics.append(str(label))
        trader_rows.append(dict(name=name,name_cells=cells(name),tint=trader_tint,
                                ratio=ratio_text or '—',topics=topics))
    name_width=max((row['name_cells'] for row in trader_rows),default=0)
    for trader in trader_rows:
        prefix=[(' '+trader_label+' ',GREY),(trader['name'],trader['tint']),
                (' '*(name_width-trader['name_cells']+2)+ratio_label+' ',GREY),
                (' '*(6-cells(trader['ratio']) if cells(trader['ratio'])<6 else 0)+trader['ratio'],BLUE)]
        if not c.get('_standalone_mode'):
            prefix.append(('  '+topics_label+' ',GREY))
        prefix_width=sum(cells(localize(part,language)) for part,_ in prefix)
        first_line_budget=max(1,width-1-prefix_width)
        remaining=list(trader['topics']) or ['—']
        chunks=[]
        while remaining and not c.get('_standalone_mode'):
            budget=first_line_budget if not chunks else max(1,width-2)
            selected_topics=[];used=0
            # Fill the available terminal width; the former seven-category
            # cap forced a third continuation row even when the names fit.
            while remaining:
                topic=remaining[0]
                required=cells(topic)+(2 if selected_topics else 0)
                if required>budget-used:
                    if selected_topics:break
                    topic=compact(topic,max(1,budget-1))+'…'
                    required=cells(topic)
                selected_topics.append(topic);remaining.pop(0);used+=required
            chunks.append(', '.join(selected_topics))
        lines.append(line(*prefix,*([(chunks[0],SOFT_PURPLE)] if chunks else [])))
        for chunk in chunks[1:]:
            lines.append(line((' ',GREY),(chunk,SOFT_PURPLE)))
    lines.extend(market_stats)
    configured={t.get('wallet','').lower() for t in c['traders']}
    excluded={w:x for w,x in store.state.get('excluded_sources',{}).items() if wallet_text(w) in configured}
    if excluded:
        excluded_names=', '.join(display_trader_name(x['name'],c.get('hide_traders',False))
                                  for x in excluded.values())
        lines.append(line(('EXCLUDED ',RED),(excluded_names,BLUE),(' | both sides held; no new copying',GREY)))
    stats_lines=lines[stats_start:]
    del lines[stats_start:]
    recent=[a for a in store.state.get('recent_actions',[])
            if not (a['kind']=='EVENT' and a['text'].startswith('complete | '))
            and not (a['kind']=='EVENT' and a['text'].startswith('unwinding | '))
            and not (a['kind']=='RELEASE' and
                     a.get('text','').startswith('Order reconciled; unused reserve released'))
            and a.get('kind')!='MARKET_FALLBACK']
    unique_actions={ (a.get('at'),a.get('kind'),a.get('condition'),a.get('token'),a.get('text')):a
                    for a in recent }
    # Keep the terminal history bounded to the ten newest events. Older buys
    # for open positions are represented by the position rows above.
    actions=sorted(unique_actions.values(),key=lambda action:action['at'])[-10:]
    for action in actions:
        stamp=datetime.fromtimestamp(action['at'],timezone.utc).strftime('%d-%m-%y %H:%M:%S')
        kind='BUY_ADD' if action['kind']=='BUY_FILL' else action['kind']
        kind_tint=GREEN if kind in ('BUY','BUY_ADD','BUY_MARKET_FULL','BUY_MARKET_PARTIAL') else RED if kind in ('SELL','PARTIAL_SELL') else CYAN
        closed_pnl=action.get('realized_pnl')
        if kind=='MARKET_CLOSED':
            if closed_pnl is None:
                closed_match=re.search(r'\bPnL ([+-]\d+(?:\.\d+)?)',action.get('text',''))
                if closed_match:closed_pnl=float(closed_match.group(1))
            kind_tint=GREEN if closed_pnl is not None and closed_pnl>0 else RED if closed_pnl is not None and closed_pnl<0 else WHITE
        if kind=='ENTRY_WAIT':kind_tint=YELLOW
        action_number=action.get('number')
        if kind in ('BUY','BUY_ADD','BUY_MARKET_FULL','BUY_MARKET_PARTIAL') and action.get('condition'):
            action_number=next((i+1 for i,p in enumerate(slots) if p is not None and
                p['condition']==action['condition'] and p.get('token')==action.get('token')),action_number)
        label={'SELL':'SELL FULL','PARTIAL_SELL':'SELL PARTIAL','BUY_ADD':'BUY ADD',
               'BUY_MARKET_FULL':'BUY MARKET FULL','BUY_MARKET_PARTIAL':'BUY MARKET PARTIAL',
               'MARKET_CLOSED':'РЫНОК ЗАКРЫТ','MARKET_FOUND':'РЫНОК НАЙДЕН',
               'POSITION_ADD_FOUND':'НАЙДЕНА ДОКУПКА ПОЗИЦИИ','ENTRY_WAIT':'ПРОПУСК',
               'LIMIT_PLACED':'LIMIT ORDER CREATED','LIMIT_CANCELLED':'LIMIT ORDER CANCELLED',
               'MARKET_FALLBACK':'MARKET BUY AFTER LIMIT'}.get(kind,kind)
        stamp_prefix=' '
        parts=[(stamp_prefix+stamp+' ',DARK_GREY),(label,kind_tint),(' ' if kind in ('MARKET_FOUND','POSITION_ADD_FOUND') else ' ' if kind in ('EVENT','MARKET_CLOSED','ENTRY_WAIT','POSITION_SYNC','LIMIT_PLACED','LIMIT_CANCELLED','MARKET_FALLBACK','RELEASE') else ' #'+str(action_number or '?')+' ',CYAN)]
        text=action['text'];action_sources=[];market_title=None;market_url=None;skip_reason=None;skip_detail=None;event_key=None;entry_price_value=None;closed_metrics=None;sync_details=None
        fee_value=action.get('fees') if kind in ('BUY','BUY_ADD','BUY_MARKET_FULL','BUY_MARKET_PARTIAL') else None
        fee_match=re.search(r';?\s*fees?\s+\$?([0-9]+(?:\.[0-9]+)?)(?:\s*(?:USDC|USD|U))?;?',text,re.I)
        if fee_match:
            if fee_value is None:
                try:fee_value=float(fee_match.group(1))
                except (TypeError,ValueError,OverflowError):pass
            text=text[:fee_match.start()]+text[fee_match.end():]
        if kind=='RELEASE':
            event_key=action.get('event_key')
            market_title=action.get('market_title')
            market_slug=action.get('market_slug')
            if ' | ' in text:
                text,title_from_text=text.rsplit(' | ',1)
                market_title=market_title or title_from_text
            if not action.get('market_url'):
                legacy_order=next((order for order in reversed(list(s.get('live_orders',{}).values()))
                    if isinstance(order.get('row'),dict)
                    and order['row'].get('title')==market_title
                    and (not action.get('condition') or order.get('condition')==action.get('condition'))),None)
                if legacy_order:
                    row=legacy_order.get('row',{})
                    event_key=event_key or row.get('event_key')
                    market_slug=market_slug or row.get('slug')
            market_url=action.get('market_url') or polymarket_market_url(event_key,market_slug)
        elif kind=='EVENT':
            event_key=action.get('event_key')
            if ' | ' in text:
                status_text,key_from_text=text.split(' | ',1)
                text=status_text
                event_key=event_key or key_from_text
            market_title=action.get('market_title')
            market_slug=action.get('market_slug')
            if not market_title:
                event_record=next((record for record in reversed(list(s.get('event_orders',{}).values()))
                                   if record.get('event_key')==event_key),{})
                event_rows=[]
                for order in event_record.get('orders',[]):
                    row=order.get('row') if isinstance(order.get('row'),dict) else order
                    title=str(row.get('title') or row.get('market_title') or row.get('market') or '').strip()
                    slug=str(row.get('slug') or row.get('market_slug') or '').strip()
                    if title and title not in [item[0] for item in event_rows]:event_rows.append((title,slug))
                if event_rows:
                    _,group_slug=__import__('cartel.market_event',fromlist=['split_basket_key']).split_basket_key(event_key)
                    group_slug=str(group_slug or '').removeprefix('market:').lower()
                    selected=next((item for item in event_rows if item[1].lower()==group_slug),event_rows[0])
                    market_title,market_slug=selected
                if not market_title:
                    known=next((item for item in reversed(s.get('recent_actions',[]))
                                if item.get('kind')=='MARKET_FOUND' and item.get('event_key')==event_key
                                and item.get('market_title')),None)
                    if known:
                        market_title=known.get('market_title');market_slug=known.get('market_slug')
            market_url=action.get('market_url') or polymarket_market_url(event_key,market_slug)
        elif kind=='ENTRY_WAIT':
            market_title=action.get('market_title');skip_reason=action.get('skip_reason')
            skip_detail=action.get('skip_detail')
            # Normalize this legacy reason too, so persisted skip rows from
            # earlier runs use the lowercase translation key when rendered.
            if str(skip_reason or '').casefold()=='no sell offers in the order book':
                skip_reason='no sell offers in the order book'
            event_key=action.get('event_key')
            action_sources=list(action.get('sources') or [])
            if market_title is not None and skip_reason is not None:
                text=''
            else:
                chunks=text.split(' | ')
                if len(chunks)>=3:
                    reason_text,market_title=chunks[0],chunks[-2]
                    if not action_sources:action_sources=chunks[-1].split(', ')
                elif len(chunks)==2:
                    reason_text=chunks[0]
                    possible_title=chunks[1]
                    if '?' in possible_title or possible_title.lower().startswith(('basket:','market:')):
                        market_title=possible_title
                else:
                    reason_text=chunks[0]
                if reason_text.lower().startswith('skip reason:'):
                    reason_text=reason_text.split(':',1)[1].strip()
                reason_text=re.sub(r';\s*Trader entry price:.*$','',reason_text,flags=re.I)
                skip_reason=action.get('skip_reason') or reason_text
                event_key=action.get('event_key')
                text=''
            if str(skip_reason or '').casefold() in {
                    'текущая цена ниже цены входа трейдера больше допустимого порога',
                    'current price is more than the allowed amount below the trader entry price'}:
                skip_reason=localize('цена слишком низкая',language)
                skip_detail=None
            elif 'cash_waiting' in str(skip_reason or '').casefold():
                skip_reason=localize('недостаточно свободного баланса',language)
        elif (kind in ('BUY','BUY_ADD','BUY_MARKET_FULL','BUY_MARKET_PARTIAL') or action.get('sources')) and text.count(' | ')>=2:
            text,source_text=text.rsplit(' | ',1)
            action_sources=source_text.split(', ')
        matches=[p for p in history if p['condition']==action.get('condition')
                 and (not action.get('token') or p.get('token')==action['token'])
                 and p.get('opened_at',0)<=action['at']
                 and action['at']<=(p.get('sold_at') or p.get('settled_at') or float('inf'))]
        if fee_value is None and kind=='BUY' and len(matches)==1:
            position_fills=matches[0].get('fills') or []
            if position_fills and abs(matches[0].get('opened_at',0)-action['at'])<.001:
                fee_value=position_fills[0].get('fee')
        if kind in ('SELL','SETTLE'):
            gain=action.get('realized_pnl')
            if gain is None and len(matches)==1:
                pos=matches[0]
                if pos.get('pnl') is not None:gain=pos['pnl']-pos.get('partial_pnl',0)
            if gain is not None:text=re.sub(r'\bPnL [+-]\d+(?:\.\d+)?',f'PnL {gain:+.2f}',text)
        # Legacy BUY messages predate quantity text. Use the initial fill,
        # never today's remaining holding after later sales/additions.
        if kind in ('BUY','BUY_MARKET_FULL','BUY_MARKET_PARTIAL') and ' ток.' not in text and len(matches)==1:
            pos=matches[0];fills=pos.get('fills',[])
            if fills and abs(pos.get('opened_at',0)-action['at'])<.001:
                qty=fills[0].get('quantity')
                if qty is not None:
                    body,sep,title=text.partition(' | ')
                    text=f'{body}; {qty:.2f} ток.'+sep+title
        if not action_sources and kind in ('BUY','BUY_ADD','BUY_MARKET_FULL','BUY_MARKET_PARTIAL','SELL','PARTIAL_SELL','SETTLE'):
            if len(matches)==1:
                pos=matches[0]
                action_sources=list(dict.fromkeys([pos['event_source']] if pos.get('event_source') else pos.get('sources',[])))
        if kind in ('BUY','BUY_ADD','BUY_MARKET_FULL','BUY_MARKET_PARTIAL'):
            leader=action.get('copy_source')
            if not leader and len(matches)==1:
                pos=matches[0]
                leader=pos.get('event_source') or s.get('event_scales',{}).get(pos.get('event_key'),{}).get('source')
            if leader:action_sources=[leader]
        if kind in ('BUY','BUY_ADD','BUY_MARKET_FULL','BUY_MARKET_PARTIAL'):
            quantity_match=re.search(r'; ([0-9]+(?:\.[0-9]+)?) ток\.',text)
            if quantity_match:
                qty=float(quantity_match.group(1))
                outcome=matches[0]['outcome'] if len(matches)==1 else text.split(' $',1)[0]
                side=outcome_symbol(outcome)
                event_key=matches[0].get('event_key') if len(matches)==1 else None
                tint=GREEN
                parts.append((side+str(max(0,math.floor(qty+.5)))+' ',tint))
                if kind=='BUY_ADD':
                    parts.extend([(f'{qty:.2f}'.rstrip('0').rstrip('.'),CYAN),(' tokens ',GREY)])
                elif kind in ('BUY_MARKET_FULL','BUY_MARKET_PARTIAL'):
                    parts.append((f'{qty:.2f} tokens ',tint))
                text=text[:quantity_match.start()]+text[quantity_match.end():]
                if text.startswith(outcome+' '):text=text[len(outcome)+1:]
        if kind in ('SELL','PARTIAL_SELL'):
            qty=action.get('quantity')
            if qty is None and kind=='SELL' and len(matches)==1:qty=matches[0]['quantity']
            legacy=re.search(r'([0-9]+(?:\.[0-9]+)?) tokens;',text)
            if qty is None and legacy:qty=float(legacy.group(1))
            if qty is not None:
                # Legacy partial sales placed quantity after the price.
                text=re.sub(r'[0-9]+(?:\.[0-9]+)? tokens; ', '', text)
                label=f'{qty:.2f}'.rstrip('0').rstrip('.')+' tokens '
                buy_avg=action.get('buy_avg_price')
                # A closed lot's final average is valid for its final sale only.
                # Old partial-sale averages may have changed after later buys.
                if buy_avg is None and kind=='SELL' and len(matches)==1:
                    buy_avg=matches[0].get('avg_price')
                prices=f'bought @ {buy_avg:.3f} sold @ ' if buy_avg is not None else '@ '
                text=text.replace('@ ',label+prices,1)
        # A single assigned source is already identified by the TRADER status
        # line. Include source names in action rows only when they distinguish
        # between multiple configured traders.
        if len(c.get('traders') or [])<=1:
            action_sources=[]
        inventory_sync_details=None
        if kind=='INVENTORY_SYNC':
            inventory_match=re.match(
                r'^INVENTORY SYNC ([0-9]+(?:\.[0-9]+)?) → ([0-9]+(?:\.[0-9]+)?) tokens \| (.+)$',
                text)
            if inventory_match:
                inventory_sync_details=(inventory_match.group(1),inventory_match.group(2))
                market_title=inventory_match.group(3)
                pos=next((item for item in reversed(history)
                          if item.get('condition')==action.get('condition')
                          and item.get('token')==action.get('token')),None)
                if pos:
                    market_url=polymarket_market_url(pos.get('event_key'),pos.get('slug'))
                text=''
        if kind=='POSITION_SYNC':
            sync_match=re.match(r'^Exchange position closed; PnL ([+-]\d+(?:\.\d+)?); dust ([0-9]+(?:\.[0-9]+)?) \| (.+)$',text)
            if sync_match:
                sync_details=(float(sync_match.group(1)),sync_match.group(2))
                market_title=sync_match.group(3)
                text=''
        if kind=='MARKET_CLOSED':
            closed_match=re.match(r'^PnL ([+-]\d+(?:\.\d+)?) \| positions (\d+) \| wins (\d+) \| losses (\d+) \| (.+)$',text)
            if closed_match:
                closed_metrics=(closed_pnl if closed_pnl is not None else float(closed_match.group(1)),
                    closed_match.group(2),closed_match.group(3),closed_match.group(4))
                known=next((item for item in reversed(s.get('recent_actions',[]))
                    if item.get('kind')=='MARKET_FOUND'
                    and item.get('event_key')==action.get('event_key')
                    and item.get('market_title')),None)
                market_title=action.get('market_title') or (known.get('market_title') if known else None) or closed_match.group(5)
                market_url=polymarket_market_url(action.get('event_key'),
                    action.get('market_slug') or (known.get('market_slug') if known else None))
                text=''
            elif ' | ' in text:
                text,market_title=text.rsplit(' | ',1)
                market_url=polymarket_market_url(market_title)
        elif kind in ('MARKET_FOUND','POSITION_ADD_FOUND'):
            event_key=action.get('event_key')
            if action.get('market_title'):
                market_title=action['market_title']
                source_price=action.get('source_entry_price')
                if source_price is not None and 0<float(source_price)<=1:
                    entry_price_value=float(source_price)
                text=''
            elif ' | ' in text:
                market_title,event_key=text.rsplit(' | ',1)
                text=''
            if event_key:market_url=polymarket_market_url(event_key,action.get('market_slug'))
        elif kind=='LIMIT_PLACED':
            market_title=action.get('market_title')
            market_url=polymarket_market_url(action.get('condition'),action.get('market_slug'))
        elif kind=='LIMIT_CANCELLED':
            market_title=action.get('market_title')
            market_url=polymarket_market_url(action.get('condition'),action.get('market_slug'))
        elif kind=='ENTRY_WAIT' and market_title:
            if event_key:market_url=polymarket_market_url(event_key,action.get('market_slug'))
        elif kind in ('BUY','BUY_ADD','BUY_MARKET_FULL','BUY_MARKET_PARTIAL','SELL','PARTIAL_SELL','SETTLE') and ' | ' in text:
            text,market_title=text.rsplit(' | ',1)
            if len(matches)==1:
                pos=matches[0]
                market_url=polymarket_market_url(pos.get('event_key'),pos.get('slug'))
        if kind in ('MARKET_FOUND','POSITION_ADD_FOUND','ENTRY_WAIT'):
            internal_title=str(market_title or '')
            market_id=str(action.get('condition') or '').split('|',1)[0].lower()
            if event_key and str(event_key).startswith('market:'):
                market_id=str(event_key).split(':',1)[1].split('|',1)[0].lower()
            if internal_title.startswith(('market:','basket:')) or not market_url:
                known=next((item for item in reversed(s.get('recent_actions',[]))
                    if item.get('kind')=='MARKET_FOUND'
                    and ((market_id and str(item.get('condition') or '').split('|',1)[0].lower()==market_id)
                         or (event_key and item.get('event_key')==event_key)
                         or (market_id and str(item.get('event_key') or '').startswith('market:'+market_id)))),None)
                if known:
                    if internal_title.startswith(('market:','basket:')):
                        market_title=known.get('market_title') or str(known.get('text','')).split(' | ',1)[0]
                    if not market_url:
                        market_url=polymarket_market_url(known.get('event_key'),known.get('market_slug'))
        if kind=='MARKET_CLOSED' and closed_metrics is not None:
            value,position_count,wins_count,losses_count=closed_metrics
            value=float(value)
            value_tint=GREEN if value>0 else RED if value<0 else GREY
            parts.extend([('PNL ',GREY),(f'{value:+.2f}',value_tint),
                (' позиции ',GREY),(position_count,BLUE),(' побед ',GREY),
                (wins_count,BLUE),(' проигрышей ',GREY),(losses_count,BLUE),(' | ',GREY)])
        elif kind=='POSITION_SYNC' and sync_details is not None:
            value,dust=sync_details
            parts.extend([('Позиция закрыта | PNL ',GREY),
                (f'{value:+.2f}',GREEN if value>0 else RED if value<0 else GREY),
                (' пыль ',GREY),(dust,GREY),(' | ',GREY)])
        elif kind=='INVENTORY_SYNC' and inventory_sync_details is not None:
            old_quantity,new_quantity=inventory_sync_details
            parts.extend([('INVENTORY SYNC ',GREY),(old_quantity,BLUE),
                          (' → ',GREY),(new_quantity,BLUE),(' tokens ',GREY)])
        elif kind=='LIMIT_CANCELLED':
            order_id=action.get('order_id')
            remaining=action.get('remaining_quantity')
            reason=action.get('cancel_reason')
            chunks=text.split(' | ')
            if not order_id and chunks:
                found=re.search(r'order\s+(.+)',chunks[0],re.I)
                if found:order_id=found.group(1).strip()
            if remaining is None and len(chunks)>1:
                found=re.search(r'unfilled\s+([0-9]+(?:\.[0-9]+)?)',chunks[1],re.I)
                if found:remaining=float(found.group(1))
            if not reason and len(chunks)>2:reason=chunks[2].strip()
            if str(reason or '').lower()=='limit timeout or price trigger':
                reason='причина отмены неизвестна'
            parts.extend([(localize('ордер',language)+': ',GREY),(str(order_id or '—'),BLUE),
                (' '+localize('неисполнено',language)+': ',GREY),
                (f'{float(remaining or 0):.2f}',BLUE),
                (' '+localize('токенов',language),GREY),
                (' '+localize('причина',language)+': ',GREY),
                (localize(str(reason or 'причина отмены неизвестна'),language),YELLOW)])
        else:
            match=re.search(r'\bPnL ([+-]\d+(?:\.\d+)?)',text)
            if match:
                value=float(match.group(1))
                parts.extend([(text[:match.start(1)],BLUE),
                              (match.group(1),GREEN if value>0 else RED if value<0 else GREY),
                              (text[match.end(1):],BLUE)])
            else:
                price_match=(re.search(r'(@\s*)([0-9]+(?:\.[0-9]+)?)',text)
                             if kind in ('BUY','BUY_ADD','BUY_MARKET_FULL','BUY_MARKET_PARTIAL','LIMIT_PLACED') else None)
                if price_match:
                    prefix=text[:price_match.start()]
                    cursor=0
                    for money in re.finditer(r'\$([0-9]+(?:\.[0-9]+)?)|\bUSD\b|(?<!/)U\b',prefix):
                        parts.append((prefix[cursor:money.start()],BLUE))
                        if money.group(1):
                            parts.extend([(money.group(1),BLUE),(' USD',DARK_GREY)])
                        else:
                            parts.append(('USD',DARK_GREY))
                        cursor=money.end()
                    parts.append((prefix[cursor:],BLUE))
                    parts.extend([(price_match.group(1),GREY),
                                  (price_match.group(2),CYAN),
                                  (text[price_match.end():],BLUE)])
                else:
                    cursor=0
                    for money in re.finditer(r'\$([0-9]+(?:\.[0-9]+)?)|\bUSD\b|(?<!/)U\b',text):
                        parts.append((text[cursor:money.start()],BLUE))
                        if money.group(1):
                            parts.extend([(money.group(1),BLUE),(' USD',DARK_GREY)])
                        else:
                            parts.append(('USD',DARK_GREY))
                        cursor=money.end()
                    parts.append((text[cursor:],BLUE))
        if kind in ('MARKET_FOUND','POSITION_ADD_FOUND') and entry_price_value is not None:
            parts.extend([('цена входа: ',GREY),(f'{entry_price_value:.3f}',kind_tint),(' ',GREY)])
        if kind in ('MARKET_FOUND','POSITION_ADD_FOUND') and action.get('outcome'):
            parts.extend([(localize('токен',language)+' ',GREY),
                          (str(action['outcome']),BLUE),(' ',GREY)])
        if kind in ('MARKET_FOUND','POSITION_ADD_FOUND'):
            calculated_size=action.get('source_target_quantity')
            try:calculated_size=float(calculated_size)
            except (TypeError,ValueError,OverflowError):calculated_size=None
            if calculated_size is not None and math.isfinite(calculated_size) and calculated_size>0:
                size_text=f'{calculated_size:.2f}'.rstrip('0').rstrip('.')
                parts.extend([(localize('рассчитанный размер',language)+': ',GREY),
                              (size_text,kind_tint),(' '+localize('токенов',language)+' ',GREY)])
        if fee_value is not None:
            try:fee_value=float(fee_value)
            except (TypeError,ValueError,OverflowError):fee_value=None
            if fee_value is not None and math.isfinite(fee_value) and fee_value>=0:
                fee_text=f'{fee_value:.8f}'.rstrip('0').rstrip('.')
                whole,fraction=fee_text.split('.',1) if '.' in fee_text else (fee_text,'')
                parts.extend([(' fee ',GREY),(whole+'.'+fraction.ljust(3,'0'),BLUE)])
        if market_title is not None:
            if text:parts.append((' ' if kind in ('MARKET_FOUND','POSITION_ADD_FOUND','LIMIT_CANCELLED') else ' | ',GREY))
            label=compact_log_market_title(market_title)
            # Keep linked market titles in logs the same accent as the
            # numeric counters in the header.
            tint=SOFT_PURPLE
            if hyperlinks and color and market_url:tint+=link_escape(market_url)
            parts.append((label,tint))
        if kind=='ENTRY_WAIT' and skip_reason:
            skip_reason=localize(skip_reason,language)
            parts.append((' причина: ',GREY))
            cursor=0
            for money in re.finditer(r'\$([0-9]+(?:\.[0-9]+)?)(?:\s*(?:USDC|USD|U))?|\b(?:USDC|USD)\b|(?<!/)U\b',skip_reason):
                parts.append((skip_reason[cursor:money.start()],YELLOW))
                if money.group(1):parts.extend([(money.group(1),YELLOW),(' USD',DARK_GREY)])
                else:parts.append(('USD',DARK_GREY))
                cursor=money.end()
            parts.append((skip_reason[cursor:],YELLOW))
            if skip_detail:parts.extend([(' (',GREY),(str(skip_detail),GREY),(')',GREY)])
        if action_sources:
            parts.append((' | ',GREY))
            for i,name in enumerate(action_sources):
                if i:parts.append((', ',GREY))
                recorded={p.get('source_wallets',{}).get(name) for p in matches}-{None,''}
                wallet=(next(iter(recorded)) if len(recorded)==1 else
                        c.get('_source_wallets',{}).get(name) or
                        next((t.get('wallet','') for t in c['traders'] if t['name']==name),''))
                source_tint=TRADER_GREEN
                if hyperlinks and color and wallet:
                    source_tint+=link_escape('https://polymarket.com/profile/'+wallet)
                parts.append((compact(display_trader_name(name,c.get('hide_traders',False)),6),source_tint))
        if kind in ('BUY','BUY_ADD','BUY_MARKET_FULL','BUY_MARKET_PARTIAL') and action.get('remaining_to_buy') is not None:
            remaining=action['remaining_to_buy']
            if matches:
                pos=matches[-1]
                if remaining<=max(.010001,(pos.get('quantity',0)+remaining)*.05):remaining=0.
            detail=f'осталось {remaining:.2f} ток.' if remaining>1e-6 else 'full'
            if kind in ('BUY','BUY_ADD'):
                if kind=='BUY_ADD':
                    parts[1]=('BUY ADD',GREEN)
                else:
                    parts[1]=('BUY'+(' PARTIAL' if remaining>1e-6 else ' FULL'),GREEN)
            if remaining>1e-6:parts.append((' | '+detail,GREY))
            # Keep fill quantities, source and progress visible on narrow
            # terminals; shorten the market description before the suffix.
            overflow=sum(cells(text) for text,_ in parts)-(width-1)
            if overflow>0:
                body,tint=parts[3]
                parts[3]=(compact(body,max(0,cells(body)-overflow)),tint)
        # BUY rows carrying remaining_to_buy are partial fills. Keep their
        # timestamp column explicitly inset like every other action row;
        # old terminal output made these rows appear flush against the border.
        if kind in ('BUY','BUY_ADD') and action.get('remaining_to_buy') is not None:
            parts[0]=(' '+stamp+' ',DARK_GREY)
        lines.append(line(*parts))
    lines.extend(['']*(10-len(actions)))
    lines.append('')
    lines.extend(stats_lines)
    # Align the colored header with the first data row. Previously the generic
    # one-space inset allowed this row to drift relative to the market count.
    if len(lines)>1 and lines[0] and lines[1]:
        ansi=re.compile(r'\x1b\[[0-?]*[ -/]*[@-~]|\x1b\][^\x07]*(?:\x07|\x1b\\)')
        target_visible=ansi.sub('',lines[1])
        target_indent=len(target_visible)-len(target_visible.lstrip(' '))
        row=lines[0];index=0
        while index<len(row):
            match=ansi.match(row,index)
            if not match:break
            index=match.end()
        start=index
        while index<len(row) and row[index]==' ':index+=1
        current_indent=index-start
        if current_indent>target_indent:
            lines[0]=row[:start]+row[start+current_indent-target_indent:]
        elif current_indent<target_indent:
            lines[0]=row[:start]+(' '*(target_indent-current_indent))+row[start:]
    # Keep the dashboard's left inset consistent for every row.
    # Empty rows stay empty so deliberate vertical spacing remains visible.
    def inset(row):
        if not row:return row
        visible=re.sub(r'\x1b\[[0-?]*[ -/]*[@-~]|\x1b\][^\x07]*(?:\x07|\x1b\\)', '', row)
        return row if visible.startswith(' ') else ' '+row
    return '\n'.join(inset(row) for row in lines)


def run(path, *, once=False, check=False, license_session=None, standalone=False):
    if license_session is None and not standalone:
        raise ValueError('A valid server license session is required for live trading')
    c=load_settings(path, license_session.config if license_session else None, standalone=standalone)
    if license_session:c['_license_guard']=license_session
    if standalone:c['_standalone_mode']=True
    c['_config_path']=str(Path(path).resolve())
    assigned=c.get('assigned_trader',{})
    assigned_traders=c.get('assigned_traders')
    if not isinstance(assigned_traders,list) or not assigned_traders:
        assigned_traders=c.get('traders') or [assigned]
    trader_names=', '.join(display_trader_name(t.get('name') or t.get('wallet') or 'unassigned',
                                                c.get('hide_traders',False))
                           for t in assigned_traders if isinstance(t,dict)) or 'unassigned'
    ratio=assigned.get('multiplier',assigned.get('ratio'))
    print(f"COPY config: {Path(path).resolve()}  instance: {GREEN}{c['instance_no']}{RESET} "
          f"traders: {GREEN}{trader_names}{RESET} | ratio: {GREEN}{ratio}{RESET}",flush=True)
    from .live import run_live
    return run_live(c,once=once,check=check)
