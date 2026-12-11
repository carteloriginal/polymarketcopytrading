"""Authenticated CLOB execution for the live portfolio copier.

Persist signed order hashes BEFORE posting. Unknown submissions retain their budget;
only confirmed trades add lots. Once orders are reconciled, exchange inventory is
authoritative for an already tracked lot. Foreign inventory/orders are never
attached to a new lot or sold/cancelled.
"""
from __future__ import annotations
import collections
import requests
import copy
import dataclasses
import hashlib
from decimal import Decimal, ROUND_DOWN, ROUND_CEILING
import json
import logging
import math
from logging.handlers import RotatingFileHandler
import os
import shutil
import sys
import threading
import time

from .api import PublicAPI, number, MarketUnavailable, StaleBook, positions_pagewalk
from .terminal import Dashboard
from .balance import update_live_balance
from .copy import (Store, Copier, candidate, eligible_market, levels,
    fee_per_share, instance_lock, render, position_layout, one_sided,
    annotate_buy_progress, buy_spread_ceiling, addition_needed, minimum_add_quantity, buy_minimum_met, minimum_sale_quantity, accepted_buy_excess, quantity_buy_plan, prune_runtime_log_archives, polymarket_market_url)
from .reconcile import (InventoryWait,record_inventory_wait,clear_inventory_wait,
                                  INVENTORY_DUST_THRESHOLD,sell_quantity)

MARKET_FALLBACK_MAX_WAIT_SECONDS=120


def protocol_v2_position_id(market, token):
    """Return the protocol position ID for new V2 markets, or None for legacy."""
    market=market or {}
    if str(market.get('version') or '').strip().lower() not in {'v2','2'}:
        return None
    token_ids=market.get('clobTokenIds') or market.get('clob_token_ids') or []
    position_ids=market.get('positionIds') or market.get('position_ids') or []
    if isinstance(token_ids,str):token_ids=json.loads(token_ids)
    if isinstance(position_ids,str):position_ids=json.loads(position_ids)
    if not isinstance(token_ids,list) or not isinstance(position_ids,list) or len(token_ids)!=len(position_ids):
        raise ValueError('Protocol V2 market is missing aligned position IDs')
    try:index=[str(value) for value in token_ids].index(str(token))
    except ValueError as exc:raise ValueError('Token is not part of Protocol V2 market metadata') from exc
    position_id=str(position_ids[index]).strip()
    if not position_id or not position_id.isdecimal():
        raise ValueError('Protocol V2 market has an invalid position ID')
    return position_id


def down(value, step):
    d=Decimal(str(step))
    return float((Decimal(str(value))/d).to_integral_value(rounding=ROUND_DOWN)*d)


class EventQuoteChanged(ValueError):
    def __init__(self, message, targets=None):
        super().__init__(message)
        self.targets=targets


class RoundedQuoteUnavailable(ValueError):
    def __init__(self, message, reason_code='event_entry_price_distance', *,
                 max_price=None, target=None, available=None):
        super().__init__(message)
        self.reason_code=reason_code
        self.max_price=max_price
        self.target=target
        self.available=available


CASH_RETRY_WINDOW_SECONDS=120


def exact_buy_quantity(quantity, price, *, strict=True):
    """Return an exchange-valid share quantity without reducing the target."""
    p=Decimal(str(price)).normalize();digits=max(0,-p.as_tuple().exponent)
    denominator=10**digits;numerator=int(p*denominator)
    step=Decimal(denominator//math.gcd(numerator,denominator))/100
    rounded=float((Decimal(str(quantity))/step).to_integral_value(rounding=ROUND_CEILING)*step)
    if rounded<=0:
        raise ValueError('Event quantity rounds to zero')
    if strict and rounded-quantity>max(.010001,quantity*.05):
        raise ValueError('Exchange rounding would distort event proportions by more than 5%')
    return rounded


def required_basket_cash(orders,debit,per_order_buffer=.01):
    """Cash required for every quoted leg, including exchange rounding headroom."""
    return sum(float(debit(order))+per_order_buffer for order in orders)


def can_fund_basket(available,required):
    return float(available)+1e-8>=float(required)


def exact_buy_quote(quantity, ask, ceiling, tick, *, nearest=False, rate=0., exponent=1., asks=None, min_quantity=0., price_buffer=0.):
    """Best representable shares within the allowed executable price interval.

    Round share quantities upward to the valid cent lattice. Cash is checked
    after every leg is quoted; it must never change the target quantity.
    """
    step=Decimal(str(tick))
    first=(Decimal(str(ask))/step).to_integral_value(rounding=ROUND_CEILING)
    last=(Decimal(str(ceiling))/step).to_integral_value(rounding=ROUND_DOWN)
    options=[];quote_without_depth=False
    for n in range(int(first),int(last)+1):
        price=float(n*step)
        try:qty=exact_buy_quantity(quantity,price,strict=False)
        except ValueError:continue
        if qty+1e-8>=min_quantity:
            quote_without_depth=True
            if asks is None or sum(q for p,q in asks if p<=price+1e-9)+1e-8>=qty:
                options.append((qty,-price))
    # If the initial slippage/spread quote cannot fill the copied amount,
    # sweep the remaining visible asks up to the highest valid price below 1.
    # A partial depth match at a cheaper price should not discard the whole
    # source trade when the remainder is available a little higher.
    report_last=int(last)
    if not options and asks is not None:
        legal_last=int(((Decimal('1')-step)/step).to_integral_value(rounding=ROUND_DOWN))
        report_last=max(report_last,legal_last)
        for n in range(max(int(first),int(last)+1),legal_last+1):
            price=float(n*step)
            try:qty=exact_buy_quantity(quantity,price,strict=False)
            except ValueError:continue
            if qty+1e-8>=min_quantity and sum(q for p,q in asks if p<=price+1e-9)+1e-8>=qty:
                options.append((qty,-price))
                break
    if not options and not nearest:raise ValueError('Insufficient depth or no executable event price within limit')
    if not options:
        max_price=float(report_last*step)
        available=sum(q for p,q in (asks or []) if p<=max_price+1e-9)
        if asks is not None and quote_without_depth:
            raise RoundedQuoteUnavailable(
                f'Not enough sell volume at the allowed price (max price {max_price:g}; available {available:g}; required {quantity:g})',
                'event_insufficient_ask_depth',max_price=max_price,
                target=float(quantity),available=float(available))
        raise RoundedQuoteUnavailable('No executable price tick exists inside the allowed price interval')
    qty,negative_price=min(options,key=lambda x:(-x[1],x[0]))
    if price_buffer>0:
        # Keep the selected quantity and its ratios; spend the buffer only if
        # the exact cent lattice and the already checked budget allow it.
        buffered=[x for x in options if abs(x[0]-qty)<1e-8
                  and -x[1]<=-negative_price+price_buffer+1e-9]
        if buffered:qty,negative_price=min(buffered,key=lambda x:x[1])
    return -negative_price,qty


def market_buy_quote(quantity, ask, ceiling, tick, *, rate=0., exponent=1., asks=None, **_):
    """Dollar-sized FAK, rounding collateral upward so shares meet the target."""
    first=math.ceil((ask-1e-10)/tick);last=math.floor((ceiling+1e-10)/tick)
    quote_without_depth=False
    for n in range(first,last+1):
        price=float(Decimal(str(tick))*n)
        amount=float((Decimal(str(quantity))*Decimal(str(price))).quantize(Decimal('.01'),rounding=ROUND_CEILING))
        if amount<1:continue
        qty=amount/price
        if qty+1e-8<quantity:continue
        quote_without_depth=True
        if asks is not None and sum(q for p,q in asks if p<=price+1e-9)+1e-8<qty:continue
        return price,qty
    # Keep trying the full copied amount against deeper asks up to the
    # exchange's highest legal price before reporting insufficient depth.
    if asks is not None:
        step=Decimal(str(tick))
        legal_last=int(((Decimal('1')-step)/step).to_integral_value(rounding=ROUND_DOWN))
        for n in range(max(first,last+1),legal_last+1):
            price=float(step*n)
            amount=float((Decimal(str(quantity))*Decimal(str(price))).quantize(Decimal('.01'),rounding=ROUND_CEILING))
            if amount<1:continue
            qty=amount/price
            if qty+1e-8<quantity:continue
            if sum(q for p,q in asks if p<=price+1e-9)+1e-8>=qty:
                return price,qty
    report_ceiling=(1.-tick) if asks is not None else ceiling
    available=sum(q for p,q in (asks or []) if p<=report_ceiling+1e-9)
    if asks is not None and quote_without_depth:
        raise RoundedQuoteUnavailable(
            f'Not enough sell volume at the allowed price (max price {report_ceiling:g}; available {available:g}; required {quantity:g})',
            'event_insufficient_ask_depth',max_price=float(report_ceiling),
            target=float(quantity),available=float(available))
    raise RoundedQuoteUnavailable('No executable price tick exists inside the allowed price interval')


def mark_refresh_batch(positions, now, limit=3):
    """Prioritize changed inventory while retaining the retry throttle/batch cap."""
    return sorted((p for p in positions if now-p.get('live_refresh_attempt',0)>=30),
                  key=lambda p:(not p.get('mark_refresh_pending',False),
                                p.get('live_refresh_attempt',0)))[:limit]


class Gateway:
    """Use the installed CLOB V2 SDK, not crypto-strategy order rounding."""
    def __init__(self):
        from .clob import ClobGateway, CLOB_SDK_VERSION
        if CLOB_SDK_VERSION!=2: raise ValueError('Install requirements.txt: CLOB V2 SDK required')
        for key in ('POLYMARKET_PRIVATE_KEY','POLYMARKET_FUNDER'):
            if not os.environ.get(key):raise ValueError(key+' is required in .env for COPY LIVE')
        self.gateway=ClobGateway()
        self.client=self.gateway._build_client()
        self.wallet=str(self.client.builder.funder).lower()
        if not self.wallet.startswith('0x'): raise ValueError('Missing trading wallet')

    def balance(self, token=None):
        from py_clob_client_v2.clob_types import BalanceAllowanceParams, AssetType
        p=self.client.get_balance_allowance(BalanceAllowanceParams(
            asset_type=AssetType.CONDITIONAL if token else AssetType.COLLATERAL,token_id=token))
        if not isinstance(p,dict):
            raise ValueError(f'Invalid CLOB balance response: expected object, got {type(p).__name__}')
        balance=number(p['balance'])/1e6
        if token is None:self.collateral_balance=balance
        allowances=p.get('allowances')
        if isinstance(allowances,dict):
            allowed=max((number(v)/1e6 for v in allowances.values()),default=0.)
        else: allowed=number(p.get('allowance',0))/1e6
        if token is None:self.collateral_allowance=allowed
        return min(balance,allowed)

    def refresh_token(self,token):
        from py_clob_client_v2.clob_types import BalanceAllowanceParams, AssetType
        self.client.update_balance_allowance(BalanceAllowanceParams(asset_type=AssetType.CONDITIONAL,token_id=token))

    def refresh_collateral(self):
        from py_clob_client_v2.clob_types import BalanceAllowanceParams, AssetType
        self.client.update_balance_allowance(BalanceAllowanceParams(asset_type=AssetType.COLLATERAL))

    def inventory(self,token):
        from py_clob_client_v2.clob_types import BalanceAllowanceParams, AssetType
        p=self.client.get_balance_allowance(BalanceAllowanceParams(asset_type=AssetType.CONDITIONAL,token_id=token))
        return number(p['balance'])/1e6

    def open_orders(self):
        rows=self.client.get_open_orders()
        if not isinstance(rows,list) or any(not isinstance(row,dict) for row in rows):
            raise ValueError('Incomplete or malformed open-order response')
        return rows

    def account_trades(self, after):
        from py_clob_client_v2.clob_types import TradeParams
        rows=self.client.get_trades(TradeParams(after=int(after)-1))
        if not isinstance(rows,list):raise ValueError('Incomplete account trades response')
        return rows

    def order(self, oid):
        try:
            r=self.client.get_order(oid)
        except Exception as exc:
            if getattr(exc,'status_code',None)==404: return None
            raise
        if r is None or r=='':return None
        if not isinstance(r,dict) or not r.get('id'):
            shape=type(r).__name__+(' keys='+','.join(sorted(str(k) for k in r)[:8]) if isinstance(r,dict) else '')
            raise ValueError('Invalid order response ('+shape+')')
        if str(r['id']).lower()!=oid.lower():raise ValueError('Order lookup ID mismatch')
        return r

    def trades(self, order):
        from py_clob_client_v2.clob_types import TradeParams
        ids=order.get('associate_trades') or []
        if ids:
            rows={}
            for tid in dict.fromkeys(ids):
                for trade in self.client.get_trades(TradeParams(id=tid)):
                    if str(trade.get('id'))!=str(tid):
                        raise ValueError('Trade lookup ID mismatch')
                    rows[str(tid)]=trade
            return list(rows.values())
        return self.client.get_trades(TradeParams(asset_id=order['token'],after=int(order['created_at'])-60))

    def order_price(self,token,price):
        """Refresh SDK metadata when its cached grid cannot represent this quote."""
        if not math.isfinite(price) or not 0<price<1:
            raise RoundedQuoteUnavailable('Цена вне допустимого диапазона; нужен новый стакан')
        tick=self.client.get_tick_size(token)
        value=Decimal(str(price));step=Decimal(str(tick))
        if value%step or value<step or value>1-step:
            # get_order_book does not refresh the SDK cache. The public market
            # metadata method refreshes it for both sibling tokens and the SDK's
            # own signing validation, without touching private cache attributes.
            book=self.client.get_order_book(token)
            if str(book.get('asset_id'))!=str(token) or not book.get('market'):
                raise RoundedQuoteUnavailable('Не удалось проверить шаг цены токена','event_unavailable')
            self.client.get_clob_market_info(book['market'])
            tick=self.client.get_tick_size(token);step=Decimal(str(tick))
        rounded=down(price,tick)
        if not step<=Decimal(str(rounded))<=1-step:
            raise RoundedQuoteUnavailable('Цена ниже шага или выше предела рынка; нужен новый стакан')
        return rounded,tick

    def prepare(self, token, side, price, qty, maker, exact_quantity=False, position_id=None):
        from py_clob_client_v2.clob_types import OrderArgs, MarketOrderArgs, OrderType, PartialCreateOrderOptions
        from py_clob_client_v2.config import get_contract_config
        from py_clob_client_v2.order_utils.exchange_order_builder_v2 import ExchangeOrderBuilderV2
        from py_clob_client_v2.order_utils.exchange_order_builder_v1 import ExchangeOrderBuilderV1
        price,tick=self.order_price(token,price)
        neg=self.client.get_neg_risk(token)
        order_asset={'position_id':str(position_id)} if position_id else {'token_id':token}
        if maker or side!='BUY':qty=down(qty,.01)
        options=PartialCreateOrderOptions(tick_size=tick,neg_risk=neg)
        if side=='BUY' and not maker and not exact_quantity:
            # FAK BUY amounts are collateral dollars, not a limit-order share
            # quantity whose product with price may have fractional cents.
            amount=float((Decimal(str(qty))*Decimal(str(price))).quantize(Decimal('.01'),rounding=ROUND_CEILING))
            if amount<=0:raise ValueError('Market buy amount is zero after rounding')
            signed=self.client.create_market_order(MarketOrderArgs(**order_asset,side=side,
                price=price,amount=amount,order_type=OrderType.FAK),options)
            qty=int(signed.takerAmount)/1_000_000
        elif side=='SELL' and not maker:
            signed=self.client.create_market_order(MarketOrderArgs(**order_asset,side=side,
                price=price,amount=math.nextafter(qty,math.inf),order_type=OrderType.FAK),options)
            if int(signed.makerAmount)!=int(Decimal(str(qty))*1000000):
                raise ValueError('Signed sell quantity changed; no order submitted')
        else:
            # SDK floors size*100 using floats: 151.45 can become 151.44.
            # Nudge the input only; the signed quantity remains at the intended cent.
            size=math.nextafter(qty,math.inf) if side=='BUY' and not maker and exact_quantity else qty
            signed=self.client.create_order(OrderArgs(**order_asset,side=side,price=price,size=size),options)
        if side=='BUY' and not maker:
            maker_units=int(signed.makerAmount);taker_units=int(signed.takerAmount)
            share_decimals=min(5,2+max(0,-Decimal(str(tick)).normalize().as_tuple().exponent))
            if maker_units%10000 or taker_units%(10**(6-share_decimals)):
                raise ValueError('Signed buy amounts have invalid precision; no order submitted')
            if exact_quantity and taker_units!=int(Decimal(str(qty))*1000000):
                raise ValueError('Signed buy quantity changed during rounding; no order submitted')
        v2=hasattr(signed,'timestamp')
        exchange_version=3 if position_id else 2 if v2 else 1
        cfg=get_contract_config(self.client.signer.get_chain_id())
        addr=(cfg.exchange_v3 if exchange_version==3 else
              (cfg.neg_risk_exchange_v2 if neg else cfg.exchange_v2) if v2 else
              (cfg.neg_risk_exchange if neg else cfg.exchange))
        builder=(ExchangeOrderBuilderV2 if v2 else ExchangeOrderBuilderV1)(
            addr,self.client.signer.get_chain_id(),self.client.signer,
            **({'domain_version':'3'} if exchange_version==3 else {}))
        oid=builder.build_order_hash(builder.build_order_typed_data(signed))
        return dict(id=oid,signed=dataclasses.asdict(signed),version=2 if v2 else 1,
                    exchange_version=exchange_version,price=price,quantity=qty,
                    maker=maker,token=token,position_id=position_id,side=side)

    def post(self, order):
        guard=getattr(self,'license_guard',None)
        if guard:guard.assert_trade_allowed()
        from py_clob_client_v2.order_utils.model.order_data_v2 import SignedOrderV2
        from py_clob_client_v2.order_utils.model.order_data_v1 import SignedOrderV1
        from py_clob_client_v2.clob_types import OrderType
        signed=(SignedOrderV2 if order['version']==2 else SignedOrderV1)(**order['signed'])
        return self.client.post_order(signed,OrderType.FOK if order.get('event_id') and order['side']=='BUY' and not order.get('retain_partial') else OrderType.GTC if order['maker'] else OrderType.FAK,
                                      post_only=order['maker'])

    def cancel(self, oid):
        return self.gateway.cancel_order(oid)


class LiveStore(Store):
    def queue_telemetry(self, event):
        events=self.state.setdefault('telemetry_events',[])
        if not any(item.get('eventId')==event.get('eventId') for item in events):
            events.append(event)
            self.telemetry_due=True

    def record_skipped_buy(self, event_key, row, reason_code, reason, *,
                           available_cash=None, required_cash=None):
        """Journal a copy-entry refusal for the licensed Telegram pipeline."""
        if getattr(self,'display_config',{}).get('_standalone_mode'):
            return
        row=row or {}
        condition=str(row.get('condition') or row.get('conditionId') or
                      row.get('condition_id') or event_key).split('|',1)[0]
        token=str(row.get('token') or row.get('asset') or row.get('tokenId') or '')
        if not condition or not token:return
        import hashlib
        code=str(reason_code or 'event_deferred')
        code_aliases={'empty_book':'event_empty_book',
                      'insufficient_ask_depth':'event_insufficient_ask_depth',
                      'event_insufficient_ask_depth':'event_insufficient_ask_depth',
                      'insufficient_balance':'event_balance',
                      'entry_deferred':'event_deferred'}
        code=code_aliases.get(code,code)
        identity=hashlib.sha256(
            f"skipped-buy|{condition}|{token}|{code}".encode()).hexdigest()
        if identity in self.state.get('skip_notification_ids',{}):return
        token_amount=next((row.get(key) for key in ('target_quantity','quantity','size')
                           if row.get(key) is not None),0)
        source_price=row.get('source_entry_price')
        if source_price is None:
            source_prices=row.get('source_avg')
            source_sizes=row.get('source_sizes') if isinstance(row.get('source_sizes'),dict) else {}
            if isinstance(source_prices,dict):
                weighted=[]
                for source,value in source_prices.items():
                    try:
                        value=float(value);weight=float(source_sizes.get(source,1) or 0)
                        if 0<=value<=1 and weight>0:weighted.append((value,weight))
                    except (TypeError,ValueError,OverflowError):continue
                if weighted:
                    source_price=sum(value*weight for value,weight in weighted)/sum(weight for _,weight in weighted)
        if source_price is None:
            source_price=next((action.get('source_entry_price')
                for action in reversed(self.state.get('recent_actions',[]))
                if action.get('kind')=='MARKET_FOUND' and
                (action.get('event_key')==str(event_key) or
                 str(action.get('condition') or '').split('|',1)[0]==condition) and
                action.get('source_entry_price') is not None),None)
        if source_price is None:
            source_price=next((row.get(key) for key in ('avgPrice','avg_price','price')
                               if row.get(key) is not None),None)
        event=dict(eventId=identity,eventAt=int(time.time()),type='SKIPPED_BUY',
            marketId=condition,tokenId=token,market=str(row.get('title') or row.get('market') or '')[:500],
            marketUrl=str(row.get('marketUrl') or ''),outcome=str(row.get('outcome') or ''),
            tokens=max(0.,number(token_amount)),amount=max(0.,number(required_cash or 0)),fee=0.,
            reasonCode=code[:80],reason=str(reason)[:600],eventKey=str(event_key)[:240])
        # SKIPPED_BUY is not a fill, but the metrics endpoint requires a
        # numeric price. Use the source trader's observed entry price when the
        # candidate itself has no executable quote.
        if source_price is not None:
            value=number(source_price)
            if 0<=value<=1:event['price']=value
        if available_cash is not None:event['availableCash']=max(0.,number(available_cash))
        if required_cash is not None:event['requiredCash']=max(0.,number(required_cash))
        self.commit('LIVE_SKIP_NOTICE',dict(event=event))

    @staticmethod
    def _market_metadata(row, condition, token):
        row=row or {}
        slug=str(row.get('event_slug') or row.get('eventSlug') or row.get('slug') or '').strip()
        return dict(marketId=str(condition).split('|',1)[0],tokenId=str(token),
                    market=str(row.get('title') or row.get('market') or ''),
                    marketUrl=('https://polymarket.com/event/'+slug) if slug else '',
                    outcome=str(row.get('outcome') or ''))

    def apply(self,e):
        s=self.state;p=e['data'];kind=e['type']
        if kind=='TELEMETRY_ACK':
            if e['seq']!=s['seq']+1: raise ValueError('LIVE journal sequence gap')
            acknowledged=set(p.get('eventIds',[]))
            s['telemetry_events']=[item for item in s.get('telemetry_events',[]) if item.get('eventId') not in acknowledged]
            s['seq']=e['seq'];return
        if kind=='TELEMETRY_REPAIR_SKIP':
            if e['seq']!=s['seq']+1: raise ValueError('LIVE journal sequence gap')
            old_id=p['oldEventId'];event=p['event']
            s['telemetry_events']=[item for item in s.get('telemetry_events',[]) if item.get('eventId')!=old_id]
            s.setdefault('skip_notification_ids',{}).pop(old_id,None)
            self.queue_telemetry(event)
            s.setdefault('skip_notification_ids',{})[event['eventId']]=e['at']
            s['seq']=e['seq'];return
        if kind=='MERGE_DONE':
            already_done=s.get('merge_jobs',{}).get(p['id'],{}).get('status')=='done'
            positions=[s['positions'][cid] for cid in p['conditions']]
            quantity=float(p.get('quantity') or 0)
            realized=sum(quantity/2-position['debit']*quantity/position['quantity']
                         for position in positions)
            fully_closed=all(quantity>=position['quantity']-1e-8 for position in positions)
            result=super().apply(e)
            if not already_done:
                from .identity import market_condition
                position=positions[0]
                condition=market_condition(position.get('condition') or '')
                tx=p.get('tx') if isinstance(p.get('tx'),dict) else {}
                tx_hash=str(tx.get('hash') or tx.get('tx_hash') or '')
                self.queue_telemetry(dict(
                    eventId=hashlib.sha256(f"merge|{p['id']}|{tx_hash}".encode()).hexdigest(),
                    eventAt=int(e['at']),type='MERGE',executionStatus='merged',
                    **self._market_metadata(position,condition,position.get('token') or 'merge'),
                    tokens=quantity,price=1.0,amount=quantity,fee=0.0,
                    realizedPnl=realized,closedAt=int(e['at']) if fully_closed else None,
                    partial=not fully_closed,
                    legs=[dict(market=str(item.get('title') or ''),outcome=str(item.get('outcome') or ''),
                               marketId=condition,tokenId=str(item.get('token') or ''),
                               tokens=quantity,amount=quantity) for item in positions],
                ))
            return result
        if not kind.startswith('LIVE_'):
            return super().apply(e)
        if e['seq']!=s['seq']+1: raise ValueError('LIVE journal sequence gap')
        if kind=='LIVE_SKIP_NOTICE':
            skip_ids=s.setdefault('skip_notification_ids',{})
            skip_ids[p['event']['eventId']]=e['at']
            if len(skip_ids)>10000:
                for old in sorted(skip_ids,key=skip_ids.get)[:len(skip_ids)-10000]:skip_ids.pop(old,None)
            self.queue_telemetry(p['event'])
        elif kind=='LIVE_CASH_DEFERRED':
            deferred=s.setdefault('deferred_cash_entries',{})
            old=deferred.get(p['eventKey'],{})
            updated=dict(old)
            updated.update(p)
            updated['firstDeferredAt']=old.get('firstDeferredAt') or p.get('firstDeferredAt') or e['at']
            updated['updatedAt']=e['at']
            deferred[p['eventKey']]=updated
        elif kind=='LIVE_CASH_DEFERRED_CLEAR':
            s.setdefault('deferred_cash_entries',{}).pop(p['eventKey'],None)
        elif kind=='LIVE_BIND':
            s['live_wallet']=p['wallet'];s['execution_mode']='live'
        elif kind=='LIVE_EVENT':
            s.setdefault('event_orders',{})[p['id']]={k:v for k,v in p.items() if k!='orders'}
            for order in p['orders']:
                s.setdefault('live_orders',{})[order['id']]=order
                if order.get('source_add_sizes'):
                    s['positions'][order['condition']]['source_add_sizes']=dict(order['source_add_sizes'])
        elif kind=='LIVE_CASH':
            s['cash']=p['cash'];s['cash_checked_at']=e['at']
        elif kind=='LIVE_COMBO_ORDER':
            s.setdefault('combo_orders',{})[p['dedupe_key']]=dict(p,updated_at=e['at'])
        elif kind=='LIVE_COMBO_FILL':
            positions=s.setdefault('combo_positions',{});key=p['key'];side=p['side']
            pos=positions.get(key);quantity=float(p['quantity']);cash=float(p['cash_amount'])
            fee=max(0.,float(p.get('fee_amount') or 0));gross=max(cash,float(p.get('gross_amount') or cash))
            if quantity<=0 or cash<0:raise ValueError('Invalid confirmed combo fill')
            if side=='BUY':
                if not pos or pos.get('status')!='open':
                    pos=dict(key=key,condition=p['condition_id'],token=p['position_id'],
                        title=p.get('title') or 'Combo position',outcome=p.get('outcome') or 'YES',
                        source_wallet=p['source_wallet'],sources=[p.get('source_name') or p['source_wallet']],
                        quantity=0.,cost=0.,avg_price=0.,realized_pnl=0.,fees=0.,status='open',
                        opened_at=e['at'],legs=p.get('legs') or [])
                    positions[key]=pos
                pos['quantity']+=quantity;pos['cost']+=cash
                pos['fees']=float(pos.get('fees') or 0)+fee
                pos['avg_price']=pos['cost']/pos['quantity']
                pos['legs']=p.get('legs') or pos.get('legs',[])
                pos['title']=p.get('title') or pos.get('title')
                pos['last_trade_at']=e['at'];pos['last_tx_hash']=p.get('tx_hash')
            elif side=='SELL':
                if not pos or pos.get('status')!='open' or quantity>pos['quantity']+1e-8:
                    raise ValueError('Confirmed combo sale exceeds tracked inventory')
                sold=min(quantity,pos['quantity']);fraction=sold/pos['quantity']
                basis=pos['cost']*fraction;gain=cash-basis
                pos['quantity']-=sold;pos['cost']-=basis
                pos['realized_pnl']=float(pos.get('realized_pnl') or 0)+gain
                pos['fees']=float(pos.get('fees') or 0)+fee
                s['realized']=float(s.get('realized') or 0)+gain
                if pos['quantity']<=1e-8:
                    pos.update(quantity=0.,cost=0.,status='sold',closed_at=e['at'])
                pos['last_trade_at']=e['at'];pos['last_tx_hash']=p.get('tx_hash')
            else:raise ValueError('Unknown confirmed combo fill side')
            order=s.setdefault('combo_orders',{}).get(p['dedupe_key'])
            if order:order.update(status='FILLED',tx_hash=p.get('tx_hash'),filled_at=e['at'])
            s.setdefault('recent_actions',[]).append(dict(at=e['at'],kind='COMBO_'+side,
                combo=True,condition=p['condition_id'],token=p['position_id'],quantity=quantity,
                tx_hash=p.get('tx_hash'),text=f"COMBO {side} {quantity:.4f} @ {cash/quantity:.4f} | {p.get('title') or p['condition_id']}"))
            s['recent_actions']=s['recent_actions'][-100:]
            combo_meta=self._market_metadata(p,p['condition_id'],p['position_id'])
            combo_event_id=hashlib.sha256(
                f"combo|{p['dedupe_key']}|{p.get('tx_hash') or e['seq']}|{side}".encode()).hexdigest()
            self.queue_telemetry(dict(eventId=combo_event_id,eventAt=int(e['at']),
                type=side,executionStatus='filled',**combo_meta,tokens=quantity,
                price=gross/quantity,amount=gross,fee=fee,combo=True,
                legs=p.get('legs') or pos.get('legs') or []))
        elif kind=='LIVE_COMBO_POSITION_SYNC':
            pos=s.setdefault('combo_positions',{}).get(p['key'])
            if pos:
                row=p['row'];pos['server_status']=row.get('status')
                pos['legs']=row.get('legs') or pos.get('legs',[])
                pos['updated_at']=e['at'];pos['redeemable']=bool(row.get('redeemable'))
                pos['current_size']=float(row.get('current_size') or 0)
                pos['realized_payout_usdc']=row.get('realized_payout_usdc')
                pos['first_entry_at']=row.get('first_entry_at')
        elif kind=='LIVE_COMBO_REDEEM':
            order=s.setdefault('combo_orders',{}).get(p['dedupe_key'])
            if order:order.update(status='REDEEMED_ONCHAIN',tx_hash=p.get('tx_hash'),updated_at=e['at'])
        elif kind=='LIVE_COMBO_SETTLEMENT':
            pos=s.setdefault('combo_positions',{}).get(p['key'])
            if pos and pos.get('status')=='open':
                payout=float(p['payout_usdc']);basis=float(pos.get('cost') or 0)
                gain=payout-basis
                settled_quantity=float(pos.get('quantity') or 0)
                pos.update(quantity=0.,cost=0.,status='settled',closed_at=e['at'],
                           settlement_payout_usdc=payout,settlement_tx_hash=p.get('tx_hash'),
                           realized_pnl=float(pos.get('realized_pnl') or 0)+gain)
                s['realized']=float(s.get('realized') or 0)+gain
                s.setdefault('recent_actions',[]).append(dict(at=e['at'],kind='COMBO_SETTLE',
                    combo=True,condition=pos['condition'],tx_hash=p.get('tx_hash'),
                    realized_pnl=gain,text=f"COMBO SETTLED payout ${payout:.2f}; realized {gain:+.2f}"))
                s['recent_actions']=s['recent_actions'][-100:]
                self.queue_telemetry(dict(eventId=hashlib.sha256(
                    f"combo-settle|{p['key']}|{p.get('tx_hash') or e['seq']}".encode()).hexdigest(),
                    eventAt=int(e['at']),type='CLOSE',executionStatus='settled',
                    **self._market_metadata(pos,pos['condition'],pos['token']),
                    tokens=settled_quantity,price=payout/settled_quantity if settled_quantity else 0.0,
                    amount=payout,fee=0.0,realizedPnl=gain,closedAt=int(e['at']),combo=True,
                    result='WIN' if gain>0 else 'LOSS'))
        elif kind=='LIVE_PORTFOLIO':
            s['account_portfolio_value']=p['value'];s['account_portfolio_checked_at']=e['at']
        elif kind=='LIVE_INVENTORY_SYNC':
            pos=s['positions'].get(p['condition'])
            if not pos or pos.get('status')!='open' or pos.get('token')!=p['token']:
                raise ValueError('Inventory sync requires the tracked open token')
            old=max(0.,number(pos.get('quantity',0)))
            actual=max(0.,number(p['actual']))
            if old<=1e-12:
                raise ValueError('Cannot scale inventory basis from zero quantity')
            ratio=actual/old
            for key in ('quantity','cost','fees','debit','entry_fees_total','initial_quantity','minimum_buy_excess'):
                if pos.get(key) is not None:pos[key]=number(pos[key])*ratio
            pos['quantity']=actual
            pos['avg_price']=pos['cost']/actual if actual>1e-12 else pos.get('avg_price',0.)
            pos['mark_value']=None;pos['mark_gross']=None;pos['last_quote_value']=None
            pos['mark_refresh_pending']=True;pos['live_refresh_attempt']=0
            pos['inventory_synced_at']=e['at'];pos['inventory_sync_reason']=p.get('reason','exchange balance')
            if actual<=1e-12:
                # No shares remain on the exchange. The unpriced external
                # reduction is kept at cost basis until account history supplies
                # a realized result; it must not block other event legs.
                pos.update(status='sold',sold_at=e['at'],proceeds=pos['debit'],
                           pnl=pos.get('partial_pnl',0.),sale_reason='exchange inventory sync')
            s.setdefault('recent_actions',[]).append(dict(
                at=e['at'],kind='INVENTORY_SYNC',condition=p['condition'],token=p['token'],
                quantity=actual,previous_quantity=old,
                text=f'INVENTORY SYNC {old:.4f} → {actual:.4f} tokens | {pos.get("title",p["condition"])}'))
            s['recent_actions']=s['recent_actions'][-100:]
        elif kind=='LIVE_ACCOUNT_CLOSE':
            pos=s['positions'].get(p['condition'])
            if not pos or pos.get('status')!='open' or pos.get('token')!=p['token']:
                return
            if p['last_event_at']+2<pos.get('opened_at',0):return
            # Partial-sale PnL is already in realized. Add only the remaining
            # leg's PnL from the account snapshot, and let LIVE_CASH remain the
            # authority for collateral.
            partial=pos.get('partial_pnl',0.)
            final_gain=p['total_pnl']-partial
            pos.update(status='sold',sold_at=e['at'],pnl=p['total_pnl'],
                       sale_reason='account position reconciliation',
                       dust_quantity=p['actual_quantity'],
                       account_reconciled_at=p['last_event_at'],
                       account_reconcile_reason=p['reason'],
                       proceeds=max(0.,pos.get('debit',0.)+final_gain))
            s['realized']+=final_gain
            s.setdefault('recent_actions',[]).append(dict(
                at=e['at'],kind='POSITION_SYNC',condition=p['condition'],token=p['token'],
                realized_pnl=final_gain,quantity=pos.get('quantity',0.),
                text=f'Exchange position closed; PnL {p["total_pnl"]:+.2f}; dust {p["actual_quantity"]:.6f} | {pos.get("title",p["condition"])}'))
            s['recent_actions']=s['recent_actions'][-100:]
            self.queue_telemetry(dict(eventId=hashlib.sha256(
                f"account-close|{p['condition']}|{p['last_event_at']}".encode()).hexdigest(),
                eventAt=int(e['at']),type='CLOSE',executionStatus='settled',
                **self._market_metadata(pos,p['condition'],p['token']),
                tokens=number(pos.get('quantity',0)),price=0.0,amount=number(pos.get('proceeds',0)),
                fee=0.0,realizedPnl=number(p['total_pnl']),closedAt=int(e['at']),
                result='WIN' if number(p['total_pnl'])>0 else 'LOSS'))
        elif kind=='LIVE_MANUAL_SELL':
            if p['key'] not in s.get('manual_sale_keys',[]):
                pos=s['positions'][p['condition']]
                if pos['status']!='open' or p['quantity']>pos['quantity']+1e-6:
                    raise ValueError('Manual sale exceeds tracked inventory')
                cash=s['cash']
                dust=max(0.,pos['quantity']-p['quantity'])
                closing=dust<.010001
                if closing:pos['dust_quantity']=dust
                super().apply(dict(e,at=p['trade_at'],type='SELL' if closing else 'PARTIAL_SELL',data=p))
                s['cash']=cash  # Only account balance refresh credits actual collateral.
                s.setdefault('manual_sale_keys',[]).append(p['key'])
                metadata=self._market_metadata(pos,p['condition'],pos.get('token',''))
                gross=number(p['proceeds'])+number(p.get('sale_fees',0))
                self.queue_telemetry(dict(eventId=hashlib.sha256(f"manual|{p['key']}|SELL".encode()).hexdigest(),
                    eventAt=int(p['trade_at']),type='SELL',executionStatus='filled',**metadata,tokens=number(p['quantity']),
                    price=number(p['sale_price']),amount=gross,fee=number(p.get('sale_fees',0))))
                key=p.get('event_key') or pos.get('event_key')
                if key:s.setdefault('manual_event_exits',{}).setdefault(key,dict(trigger=p['condition'],at=e['at']))
        elif kind=='LIVE_DUST_CLOSE':
            pos=s['positions'][p['condition']]
            if pos['status']=='open':
                if not 0<=pos['quantity']<.010001 or 'partial_pnl' not in pos:
                    raise ValueError('Not a sold dust remainder')
                cash=s['cash'];pos['dust_quantity']=pos['quantity']
                super().apply(dict(e,type='SELL',data=dict(condition=p['condition'],proceeds=0.,sale_fees=0.,reason='manual sale rounding remainder',sale_price=0.)))
                s['cash']=cash
        elif kind=='LIVE_ENTRY_ABANDONED':
            s['live_orders'][p['order_id']].update(done=True,confirmation_pending=False,recovered=True)
            if p.get('retry_allowed'):
                s.setdefault('entry_no_retry',{}).pop(p['condition'],None)
            else:
                s.setdefault('entry_no_retry',{})[p['condition']]=p['token']
            s.get('pending',{}).pop(p['condition'],None)
            order=s['live_orders'][p['order_id']]
            row=order.get('row',{})
            s.setdefault('recent_actions',[]).append(dict(at=e['at'],kind='RELEASE',
                condition=p['condition'],token=p.get('token'),event_key=row.get('event_key'),
                market_title=row.get('title') or row.get('market_title'),
                market_slug=row.get('slug'),
                market_url=polymarket_market_url(row.get('event_key'),row.get('slug')),
                text='Order reconciled; unused reserve released | '+(row.get('title') or p['condition'])))
            s['recent_actions']=s['recent_actions'][-100:]
        elif kind=='LIVE_PRICE_FLOOR':
            s.setdefault('entry_no_retry',{})[p['condition']]=p['token']
            s.setdefault('entry_price_floor',{})[p['condition']]=dict(
                token=p['token'],price=p['price'],floor=p['floor'],at=e['at'],event_key=p.get('event_key'))
        elif kind=='LIVE_ENTRY_STOPPED':
            cid=p['condition'];token=str(p.get('token') or '')
            if token:
                s.setdefault('entry_no_retry',{})[cid]=token
                s.setdefault('entry_no_retry_meta',{})[cid]=dict(token=token,
                    event_key=p.get('event_key'),reason=p.get('reason'),
                    source_buy_at=number(p.get('sourceBuyAt')),stopped_at=e['at'])
            s.setdefault('pending',{}).pop(cid,None)
            intent=s.setdefault('event_intents',{}).get(cid)
            if intent and (not token or str(intent.get('token') or '')==token):
                s['event_intents'].pop(cid,None)
        elif kind=='LIVE_ENTRY_RETRY_REOPEN':
            cid=str(p['condition']);token=str(p.get('token') or '')
            if str(s.setdefault('entry_no_retry',{}).get(cid) or '')==token:
                s['entry_no_retry'].pop(cid,None)
                s.setdefault('entry_no_retry_meta',{}).pop(cid,None)
            floor=s.setdefault('entry_price_floor',{}).get(cid)
            if floor and str(floor.get('token') or '')==token:
                s['entry_price_floor'].pop(cid,None)
        elif kind=='LIVE_ORDER':
            s.setdefault('live_orders',{})[p['id']]=p
            if p.get('source_add_sizes'):
                # Persist the consumed source increase with the signed order,
                # before posting: an uncertain response must never buy twice.
                s['positions'][p['condition']]['source_add_sizes']=dict(p['source_add_sizes'])
        elif kind=='LIVE_LIMIT_PLACED':
            order=s['live_orders'].get(p['order_id'])
            if order and not order.get('limit_logged'):
                order['limit_logged']=True
                row=order.get('row',{})
                s.setdefault('recent_actions',[]).append(dict(at=e['at'],kind='LIMIT_PLACED',
                    condition=order['condition'],token=order['token'],quantity=order['quantity'],
                    price=order['price'],market_title=row.get('title') or order['condition'],
                    market_slug=row.get('slug'),
                    text=f"order {order['id'][-10:]} | {order['quantity']:.2f} tokens @ {order['price']:.3f}"))
                s['recent_actions']=s['recent_actions'][-100:]
        elif kind=='LIVE_LIMIT_CANCELLED':
            order=s['live_orders'].get(p['order_id'])
            if order and not order.get('limit_cancel_logged'):
                order['limit_cancel_logged']=True
                row=order.get('row',{})
                s.setdefault('recent_actions',[]).append(dict(at=e['at'],kind='LIMIT_CANCELLED',
                    condition=order['condition'],token=order['token'],
                    market_title=row.get('title') or order['condition'],market_slug=row.get('slug'),
                    order_id=order['id'][-10:],
                    remaining_quantity=float(p.get('remaining_quantity') or 0),
                    cancel_reason=p.get('reason') or 'not filled',
                    text=f"order {order['id'][-10:]} | unfilled {float(p.get('remaining_quantity') or 0):.2f} tokens | {p.get('reason') or 'not filled'}"))
                s['recent_actions']=s['recent_actions'][-100:]
        elif kind=='LIVE_MARKET_FALLBACK':
            order=s['live_orders'].get(p['order_id'])
            if order and not order.get('market_fallback_logged'):
                order['market_fallback_logged']=True
                previous=s['live_orders'].get(p.get('limit_order_id'))
                if previous:previous['market_fallback_order_id']=order['id']
        elif kind=='LIVE_FILL':
            order=s['live_orders'][p['order_id']]
            if p['key'] in order.get('fills',[]):
                s['seq']=e['seq'];return
            cid=order['condition'];pending=copy.deepcopy(s.get('pending',{}).get(cid))
            pos=s['positions'].get(cid)
            qty=p['quantity'];gross=p['gross'];fee=p['fee']
            if order['side']=='BUY':
                # Legacy V1 charges BUY fees in shares; V2 charges collateral.
                shares_fee=order['version']==1
                net=qty-fee/p['price'] if shares_fee else qty
                debit=gross if shares_fee else gross+fee
                cost=gross-fee if shares_fee else gross
                if net<=0: raise ValueError('Invalid net buy fill')
                if pos and pos['status']=='open':
                    if pos['token']!=order['token']: raise ValueError('Conflicting live fill')
                    for k,v in dict(quantity=net,cost=cost,fees=fee,debit=debit).items(): pos[k]+=v
                    pos['initial_quantity']=pos.get('initial_quantity',pos['quantity']-net)+net
                    pos['avg_price']=pos['cost']/pos['quantity']
                    target=order['row'].get('source_target_quantity',order['quantity'])
                    pos['source_target_quantity']=target
                    pos['minimum_buy_excess']=max(0.,pos['quantity']-target)
                    if order.get('source_add_sizes'):
                        pos['source_sizes']=dict(order['source_add_sizes'])
                        pos['initial_quantity']=pos['quantity']
                    pos['mark_value']=None;pos['mark_gross']=None;pos['last_quote_value']=None
                    pos['mark_refresh_pending']=True;pos['live_refresh_attempt']=0
                    index=next(i+1 for i,x in enumerate(position_layout(self.opened(),getattr(self,'display_config',{}),time.time())) if x is not None and x['condition']==cid)
                    s.setdefault('recent_actions',[]).append(dict(at=e['at'],kind='BUY_ADD',number=index,condition=cid,token=pos['token'],quantity=net,
                        copy_source=order.get('row',{}).get('event_source') or pos.get('event_source'),
                        fees=fee,
                        text=f"{pos.get('outcome','')} ${cost:.2f} @ {p['price']:.3f}; {net:.2f} ток. | {pos['title']}"+
                             (' | '+', '.join(dict.fromkeys(pos.get('sources',[]))) if pos.get('sources') else '')))
                    s['recent_actions']=s['recent_actions'][-100:]
                    s['cash']-=debit
                    if 'entry_fees_total' in pos: pos['entry_fees_total']+=fee
                    pos.setdefault('fills',[]).append(dict(price=p['price'],quantity=net,fee=fee,order_id=order['id']))
                else:
                    if pos and order.get('recovered'):
                        # A late remainder after a closed position is a new lot;
                        # retain the completed lot and its recorded outcome.
                        s.setdefault('closed_positions',[]).append(copy.deepcopy(pos))
                        s['positions'].pop(cid)
                    row=copy.deepcopy(order['row']);row.pop('rank',None)
                    carried=row.pop('confirmed_dust_baseline',0)
                    row['source_target_quantity']=row.get('source_target_quantity',order['quantity'])
                    row['minimum_buy_excess']=max(0.,net+carried-row['source_target_quantity'])
                    row.update(fills=[dict(price=p['price'],quantity=net,fee=fee,order_id=order['id'])],
                        quantity=net+carried,cost=cost,fees=fee,debit=debit,avg_price=cost/(net+carried),
                        opened_at=e['at'],execution='live',mark_value=None,mark_gross=None,
                        mark_refresh_pending=True,live_refresh_attempt=0)
                    super().apply(dict(e,type='BUY',data=row))
                if pending:
                    pending['spent']=pending.get('spent',0)+debit
                    pending['budget']=max(0.,pending.get('total_budget',pending['budget'])-pending['spent'])
                    s.setdefault('pending',{})[cid]=pending
                annotate_buy_progress(s,cid)
                if order.get('limit_fallback_of'):
                    action=next((item for item in reversed(s.get('recent_actions',[]))
                        if item.get('condition')==cid and item.get('token')==order['token']
                        and item.get('at')==e['at'] and item.get('kind') in ('BUY','BUY_ADD')),None)
                    if action:
                        tracked=s['positions'].get(cid,{})
                        target=number(order.get('row',{}).get('source_target_quantity',
                            order.get('row',{}).get('target_quantity',0)))
                        remaining=action.get('remaining_to_buy')
                        full=(remaining is not None and number(remaining)<=.010001) or (
                            remaining is None and target>0 and number(tracked.get('quantity'))>=target-.010001)
                        action['kind']='BUY_MARKET_FULL' if full else 'BUY_MARKET_PARTIAL'
                        action['quantity']=net;action['fees']=fee
                        action['market_fallback_order_id']=order['id']
                        title=tracked.get('title') or order.get('row',{}).get('title') or cid
                        sources=action.get('sources') or []
                        suffix=(' | '+', '.join(sources)) if sources else ''
                        action['text']=(f"{tracked.get('outcome','')} ${debit:.2f}; fees ${fee:.4f}; "
                            f"{net:.2f} ток. @ {p['price']:.3f} | {title}{suffix}")
                        fallback_suffix='after limit '+str(order.get('limit_fallback_of') or '')[-10:]
                        s['recent_actions']=[item for item in s.get('recent_actions',[])
                            if not (item.get('kind')=='MARKET_FALLBACK' and
                                item.get('condition')==cid and item.get('token')==order['token'] and
                                fallback_suffix in item.get('text',''))]
            else:
                if not pos or pos['status']!='open' or qty>pos['quantity']+1e-6:
                    raise ValueError('Live sale exceeds tracked inventory')
                data=dict(condition=cid,quantity=min(qty,pos['quantity']),proceeds=gross-fee,
                          sale_fees=fee,sale_price=p['price'],**order['sale'])
                dust=max(0.,pos['quantity']-qty)
                closing=(dust<1e-6 or (order['sale'].get('close_all') and dust<INVENTORY_DUST_THRESHOLD))
                event='SELL' if closing else 'PARTIAL_SELL'
                if closing:pos['dust_quantity']=dust # unsellable rounding remainder, valued at zero
                super().apply(dict(e,type=event,data=data))
                sale=order.get('sale',{})
                if (sale.get('direct_source_sell') and sale.get('source_name')
                        and sale.get('source_remaining') is not None):
                    source=str(sale['source_name'])
                    remaining=max(0.,number(sale['source_remaining']))
                    target=max(0.,number(sale.get('source_target')))
                    allowance=accepted_buy_excess(s,pos)
                    # A partially filled FAK must remain eligible for another
                    # reconciliation. Advance the source baseline only when
                    # the confirmed fills brought our holding to its target.
                    if pos.get('status')!='open' or pos['quantity']<=target+allowance+.010001:
                        event_key=str(pos.get('event_key') or '')
                        scale=s.setdefault('event_scales',{}).get(event_key,{})
                        if scale.get('source')==source:
                            source_sizes=dict(scale.get('budget_source_sizes',{}))
                            source_key=next((key for key in (cid,cid.split('|',1)[0])
                                             if key in source_sizes),cid)
                            source_sizes[source_key]=remaining
                            scale['budget_source_sizes']=source_sizes
                            scale['budget_snapshot_at']=e['at']
                        else:
                            source_sizes=dict(pos.get('source_sizes',{}))
                            source_sizes[source]=remaining
                            pos['source_sizes']=source_sizes
            row=order.get('row',{})
            event_type='BUY' if order['side']=='BUY' else 'SELL'
            event_tokens=(qty-fee/p['price'] if order['side']=='BUY' and order.get('version')==1 else qty)
            metadata=self._market_metadata(row,cid,order['token'])
            self.queue_telemetry(dict(eventId=hashlib.sha256(
                f"{order['id']}|{p['key']}|{event_type}".encode()).hexdigest(),
                eventAt=int(e['at']),type=event_type,executionStatus='filled',**metadata,
                tokens=event_tokens,price=p['price'],amount=gross,fee=fee))
            order.setdefault('fills',[]).append(p['key'])
            order['accounted']=order.get('accounted',0)+qty
            s.setdefault('recent_live_fills',[]).append(dict(at=e['at'],order_id=order['id'],side=order['side'],quantity=qty))
            s['recent_live_fills']=s['recent_live_fills'][-100:]
        elif kind=='LIVE_REDEEM':
            previous=s.setdefault('redemptions',{}).get(p['condition'],{})
            s['redemptions'][p['condition']]=copy.deepcopy(p)
            if p['status']=='done':
                s['positions'][p['condition']]['redemption_required']=False
                if previous.get('status')!='done':
                    s.setdefault('recent_actions',[]).append(dict(at=e['at'],kind='REDEEM',
                        text='Claim confirmed | '+s['positions'][p['condition']]['title']))
                    s['recent_actions']=s['recent_actions'][-100:]
        elif kind=='LIVE_SETTLE':
            cash=s['cash']
            super().apply(dict(e,type='SETTLE',data=p))
            s['cash']=cash  # Resolution is a receivable, NOT a wallet deposit/redemption.
            s['positions'][p['condition']]['redemption_required']=p['payout']>0
            pos=s['positions'][p['condition']]
            self.queue_telemetry(dict(eventId=hashlib.sha256(
                f"settle|{p['condition']}|{e['seq']}".encode()).hexdigest(),
                eventAt=int(e['at']),type='CLOSE',executionStatus='settled',
                **self._market_metadata(pos,p['condition'],pos.get('token','')),
                tokens=number(pos.get('initial_quantity',pos.get('quantity',0))),
                price=1.0 if p['payout'] else 0.0,amount=number(p['payout']),fee=0.0,
                realizedPnl=number(pos.get('pnl',0)),closedAt=int(e['at']),
                result='WIN' if number(pos.get('pnl',0))>0 else 'LOSS'))
        else: raise ValueError('Unknown live journal event '+kind)
        s['seq']=e['seq']


def matched_fills(order, trades):
    """Use only this exact signed order ID; never infer execution from a quote."""
    result=[];unconfirmed=False;failed=0.
    for t in trades:
        legs=[]
        if str(t.get('taker_order_id','')).lower()==order['id'].lower():
            legs=[(number(t['size']),number(t['price']),False)]
        else:
            legs=[(number(m['matched_amount']),number(m['price']),True)
                  for m in t.get('maker_orders',[]) if str(m.get('order_id','')).lower()==order['id'].lower()]
        if not legs:continue
        status=str(t.get('status','')).upper().replace('TRADE_STATUS_','')
        if status=='FAILED':failed+=sum(x[0] for x in legs);continue
        if status!='CONFIRMED':unconfirmed=True;continue
        if len(legs)!=1: raise ValueError('Ambiguous execution legs')
        qty,price,maker=legs[0]
        if qty<=0 or not 0<price<1: raise ValueError('Invalid trade execution')
        fee=0. if maker else round(qty*fee_per_share(price,order['row']['rate'],order['row']['exponent']),5)
        result.append(dict(order_id=order['id'],key=str(t['id']),quantity=qty,price=price,gross=qty*price,fee=fee))
    return result,unconfirmed,failed


class LiveCopier(Copier):
    def __init__(self,c,api,store,gateway):
        self._trade_gate=threading.RLock();self._control_paused=False
        self._control_cycle_lock=threading.RLock()
        self.gateway=gateway;self.busy=True;self.last_tick=0;self.execution_errors=self.new_errors()
        self.groups={};self.groups_at=0;self.account_ok=False;self.foreign_tokens=set();self.foreign_reserve=0.
        self.foreign_buy_order_count=0
        if store.state.get('live_wallet') not in (None,gateway.wallet):
            raise ValueError('State belongs to a different wallet')
        if not store.state.get('live_wallet'):
            if store.state['positions'] or store.state.get('pending') or store.state.get('initial',0):
                raise ValueError('Refusing an existing non-live state; use an empty robot/logs directory')
            store.commit('LIVE_BIND',dict(wallet=gateway.wallet))
        super().__init__(c,api,store)
        if c.get('auto_merge'):
            from .merge import ChainMerger,MergeManager
            self.merger=MergeManager(self,ChainMerger(gateway.wallet,gateway.client.get_neg_risk,c))
        self.busy=False

    def prune_excluded_positions(self):
        # Real assets cannot be erased/refunded by config edits.
        return

    def pause_trading(self):
        """Block new executions after any operation already holding the gate ends."""
        with self._trade_gate:
            self._control_paused=True

    def resume_trading(self):
        with self._trade_gate:
            self._control_paused=False

    def active(self,cid=None):
        return [o for o in self.store.state.get('live_orders',{}).values()
                if not o.get('done') and (cid is None or o['condition']==cid)]

    def current_inventory(self,token,*,allowance=False):
        """Refresh the exchange balance before using it as the tracked quantity."""
        if hasattr(self.gateway,'refresh_token'):
            self.gateway.refresh_token(token)
        return self.gateway.balance(token) if allowance else self.gateway.inventory(token)

    def sync_position_inventory(self,pos,actual,reason):
        """Reconcile balances without treating one zero read as a confirmed exit."""
        cid=pos['condition'];token=str(pos['token'])
        if pos.get('status') in ('sold','settled','voided'):
            # A terminal local trade is authoritative: a zero wallet balance
            # is expected, so it must not create an inventory wait.
            clear_inventory_wait(self.store,cid)
            return False
        if pos.get('status')!='open' or self.active(cid):
            raise InventoryWait(token,pos.get('quantity',0),actual,reason,cid)
        expected=max(0.,number(pos.get('quantity',0)))
        actual=max(0.,number(actual))
        if abs(actual-expected)<=1e-8:
            clear_inventory_wait(self.store,cid)
            return True
        if actual<=1e-12:
            # A balance endpoint can briefly return zero after a confirmed
            # fill. Without a confirmed SELL/SETTLE, closing here hides a real
            # position and fabricates a zero-PnL MARKET_CLOSED event.
            previous=self.store.state.get('inventory_waits',{}).get(cid)
            wait=InventoryWait(token,expected,actual,reason,cid)
            record_inventory_wait(self.store,pos.get('event_key'),cid,wait)
            if not previous or previous.get('expected')!=expected or previous.get('actual')!=actual:
                logging.getLogger(__name__).warning(
                    'INVENTORY CHECK waiting | %s | balance reported zero; '
                    'kept open quantity %.6f pending confirmed exit',cid,expected)
            return False
        self.store.commit('LIVE_INVENTORY_SYNC',dict(condition=cid,token=token,
            expected=expected,actual=actual,reason=reason))
        clear_inventory_wait(self.store,cid)
        getattr(self,'error_logger',lambda _:None)(
            f'INVENTORY SYNC | {pos.get("event_key") or cid} | {expected:.6f} -> {actual:.6f} | {reason}')
        return True

    def execute_event(self,rows,key,adding=False):
        with self._trade_gate:
            if self._control_paused:return
            return self._execute_event_locked(rows,key,adding)

    def _execute_event_locked(self,rows,key,adding=False):
        previous=self.busy;self.busy=True
        rows=list(rows)
        self._attempt_ask_anchors={}
        self._attempt_requote=False
        try:
            for attempt in range(2):
                try:return self._execute_event(rows,key,adding)
                except EventQuoteChanged as exc:
                    if attempt:
                        detail=str(exc).casefold()
                        if 'depth changed before submission' in detail:
                            self.event_execution_reason='event_insufficient_ask_depth'
                        elif 'source quantities changed before submission' in detail:
                            self.event_execution_reason='event_source_changed'
                        else:
                            self.event_execution_reason='event_recheck_changed'
                        getattr(self,'error_logger',lambda _:None)('ENTRY execution waiting | '+key+' | '+str(exc))
                        return
                    # Rebuild this still-unsubmitted basket from the snapshot
                    # that detected the change. Retrying the old rows repeats the
                    # same mismatch and can leave a valid top-up pending forever.
                    if exc.targets is not None:
                        rebuilt=[]
                        intents=self.store.state.get('event_intents',{})
                        for row in rows:
                            identity=(row['condition'],str(row['token']))
                            deficit=float(exc.targets.get(identity,0) or 0)
                            intent=intents.get(row['condition'],{})
                            if deficit<=.010001 or intent.get('event_key')!=key:
                                continue
                            rebuilt.append(dict(row,target_quantity=deficit,
                                source_target_quantity=float(intent.get('target_quantity',0) or 0),
                                _planned_source_deficit=deficit))
                        rows=rebuilt
                        if not rows:
                            self.event_execution_reason='event_rebalance_tolerance'
                            return
                    self._attempt_requote=True
        except RoundedQuoteUnavailable as exc:
            reason=(exc.reason_code if exc.reason_code in {
                'event_insufficient_ask_depth','event_entry_price_distance','event_unavailable'
            } else 'event_entry_price_distance')
            self.event_execution_reason=reason
            self.event_execution_detail={
                'max_price':getattr(exc,'max_price',None),
                'target':getattr(exc,'target',None),
                'available':getattr(exc,'available',None),
            }
            label=('insufficient sell depth' if reason=='event_insufficient_ask_depth'
                   else 'executable price unavailable')
            getattr(self,'error_logger',lambda _:None)(f'EVENT {label} waiting | {key} | {exc}')
            return
        finally:self.busy=previous

    def refresh_event_targets(self,key,rows):
        """Read the leader again; update only this event's durable deficits."""
        scale=self.store.state.get('event_scales',{}).get(key)
        if not scale:return None
        source=scale['source'];wallet=dict(self.traders).get(source)
        if not wallet:raise ValueError('Event leader missing from source registry')
        started=time.time()
        conditions={r['condition'] for r in rows}
        conditions.update(p['condition'] for p in self.store.opened() if p.get('event_key')==key)
        positions=self.api.positions(wallet,conditions=sorted(conditions))
        if time.time()-started>60:raise ValueError('Event source recheck exceeded 60 seconds; no buy submitted')
        self._basket_source_snapshot=(key,source,started,positions)
        from .budget import update_scales
        update_scales(self,[(source,positions)],started,event_keys={key})
        if key in self.store.state.get('event_budget_waiting',{}):
            raise ValueError('Event source recheck incomplete: '+self.store.state['event_budget_waiting'][key])
        scale=self.store.state['event_scales'][key]
        sizes={}
        for p in positions:
            cid=p['conditionId']
            if p.get('_event_key')!=key and cid not in conditions:continue
            sizes[(cid,str(p['asset']))]=float(p['size'])
        intents={cid:i for cid,i in self.store.state.get('event_intents',{}).items() if i['event_key']!=key}
        targets={}
        for (cid,token),size in sizes.items():
            pos=self.store.state['positions'].get(cid)
            if pos and pos['status']!='open':
                if not (pos.get('sale_reason') in ('source exit','source partial exit','event budget rebalance') and pos.get('rotation_token')==token):continue
                pos=None
            desired=scale['factor']*size
            from .copy import logical_position_quantity
            logical_held=logical_position_quantity(self.store.state,pos) if pos else 0.
            deficit=desired-logical_held
            targets[(cid,token)]=deficit if deficit>1e-8 else 0.
            from .copy import material_rebalance
            source_row=next((p for p in positions if p['conditionId']==cid and str(p['asset'])==token),{})
            reference=float(source_row['curPrice']) if source_row.get('curPrice') is not None else None
            if deficit>1e-8:
                intents[cid]=dict(event_key=key,token=token,source=source,target_quantity=desired,reference_price=reference,checked_at=time.time(),
                    reason='buy_required',required_quantity=deficit)
        self.store.commit('EVENT_INTENTS',dict(intents=intents))
        return targets

    def _execute_event(self,rows,key,adding=False):
        if self.expire_deferred_cash_entry(key):
            self.event_execution_reason='cash_waiting'
            return
        self.event_execution_reason=None
        self.event_execution_detail=None
        def defer(reason):
            self.event_execution_reason=reason
            import json
            from .identity import market_condition
            legs=[]
            for row in rows:
                pos=self.store.state.get('positions',{}).get(row.get('condition'),{})
                legs.append(dict(condition=row.get('condition'),marketCondition=market_condition(row.get('condition','')),
                    token=str(row.get('token','')),eventKey=row.get('event_key'),sourceNames=row.get('sources',[]),
                    targetQuantity=row.get('target_quantity',row.get('quantity')),sourceTargetQuantity=row.get('source_target_quantity'),
                    price=row.get('price'),averagePrice=row.get('avg_price'),entryBudget=row.get('entry_budget'),
                    activeOrder=bool(self.active(row.get('condition'))) if row.get('condition') else False,
                    pendingOrder=bool(row.get('condition') in self.pending()) if row.get('condition') else False,
                    existingPosition=dict(status=pos.get('status'),token=pos.get('token'),quantity=pos.get('quantity')) if pos else None))
            failed_check={
                'event_awaiting_execution':'noActiveEventOrders',
                'event_retry_backoff':'retryBackoffClear',
                'event_external_order':'noExternalTokenOrders',
                'event_entry_not_allowed':'entryPolicyAllowed',
                'event_merge_pending':'mergeIdle',
                'event_basket_pending':'noPendingBasket',
                'event_manual_exit':'manualExitClear',
                'event_account_wait':'accountConfirmed',
                'event_balance':'sufficientCashForFullBasket',
                'event_coverage_waiting':'eventCoverageVerified',
                'event_ratio_mismatch':'basketRatioMatchesTarget',
                'event_source_recheck_failed':'sourceSnapshotVerified',
                'event_rebalance_tolerance':'remainingTargetAboveTolerance',
            }.get(reason)
            checks={'basketRows':len(rows),'allRowsHaveEventKey':all(r.get('event_key')==key for r in rows)}
            if failed_check:checks[failed_check]=False
            scale=self.store.state.get('event_scales',{}).get(key) or next((r.get('event_scale_record') for r in rows if r.get('event_scale_record')), {})
            detail=dict(stage='live_order_preflight',event=key,reason=reason,checks=checks,legs=legs,
                coefficient=(scale or {}).get('factor'),coverageReason=self.store.state.get('event_coverage_waiting',{}).get(key),
                coverageDiagnostic=self.store.state.get('event_coverage_diagnostics',{}).get(key))
            if reason=='event_entry_not_allowed':
                detail['entryPolicy']=[dict(condition=r.get('condition'),token=str(r.get('token') or ''),
                    title=r.get('title') or r.get('market'),eventKey=r.get('event_key'),
                    sources=r.get('sources') or [],
                    rejection=self.entry_row_rejection(r),
                    marketFilterKeys=__import__('cartel.market_filters',fromlist=['market_filter_keys']).market_filter_keys(
                        r,self.c.get('market_categories')),
                    marketMetadata={name:r.get(name) for name in ('question','title','slug','event_slug',
                        'category','subcategory','tags','_tags') if r.get(name) is not None},
                    marketFilters=self.c.get('market_filters'),
                    enabledCategories=[item.get('code') for item in self.c.get('market_categories',[])
                        if isinstance(item,dict) and item.get('enabled') is True],
                    categoryCatalog=[dict(code=item.get('code'),label=item.get('label') or item.get('name'),
                        enabled=item.get('enabled')) for item in self.c.get('market_categories',[])
                        if isinstance(item,dict)]) for r in rows]
                gate=self.c.get('_fresh_entries')
                wallets=dict(self.traders)
                detail['sourceRechecks']=[dict(wallet=wallet,event=key,
                    result=getattr(gate,'last_recheck',{}).get((str(wallet).lower(),str(key)),
                        'not_run_or_passed')) for name in sorted({n for r in rows for n in r.get('sources',[])})
                    for wallet in [wallets.get(name,'')]]
            state=self.store.state.setdefault('event_incomplete_diagnostics',{})
            signature='|'.join((key,'live_order_preflight',reason))
            encoded=json.dumps(detail,sort_keys=True,separators=(',',':'),default=str)
            if len(encoded)>6000:encoded=encoded[:5980]+'...TRUNCATED'
            self.event_execution_detail=detail
            if reason!='event_awaiting_execution' and state.get(signature)!=encoded:
                state[signature]=encoded
                if len(state)>500:
                    for old in list(state)[:len(state)-500]:state.pop(old,None)
                getattr(self,'error_logger',lambda _:None)('EVENT INCOMPLETE | '+encoded)
        def defer_cash(available,required):
            from .i18n import localize,entry_wait_detail
            previous=self.store.state.get('deferred_cash_entries',{}).get(key,{})
            if previous.get('cashRetryAttempted'):
                # The single delayed retry still lacked enough free cash.
                # End this source attempt quietly and leave the copy ratio
                # unchanged; do not emit another skip or telemetry event.
                for leg in previous.get('legs',[]):
                    condition=str(leg.get('condition') or '')
                    if condition:
                        self.store.commit('LIVE_ENTRY_STOPPED',dict(condition=condition,
                            token=str(leg.get('token') or ''),event_key=key,
                            sourceBuyAt=number(leg.get('sourceBuyAt')),
                            reason='cash still insufficient after quiet recheck'))
                for wallet in {str(w).lower() for w in previous.get('sourceWallets',[]) if w}:
                    self.store.commit('ENTRY_SKIP_TERMINAL',dict(key=wallet+'|'+key,
                        event_key=key,wallet=wallet,reason='cash still insufficient after quiet recheck'))
                self.store.commit('LIVE_CASH_DEFERRED_CLEAR',dict(eventKey=key,
                    reason='quiet cash recheck completed without sufficient balance'))
                self.event_execution_reason='cash_waiting'
                return True
            ratio=next((r.get('event_scale_record',{}).get('factor') for r in rows
                        if r.get('event_scale_record',{}).get('factor') is not None),
                       self.c.get('assigned_trader',{}).get('multiplier'))
            ratio_text='unknown' if ratio is None else f'{float(ratio):.8g}'
            detail=f'ratio={ratio_text} available=${available:.2f} required=${required:.2f}'
            if not previous and rows:
                self.store.record_skipped_buy(key,rows[0],'insufficient_balance',
                    entry_wait_detail('insufficient_balance',ratio=ratio_text,cash=f'{available:.2f}',required=f'{required:.2f}'),
                    available_cash=available,required_cash=required)
            cash_details=self.cash_reservation_details(exclude=rotating)
            source_names=sorted({name for row in rows for name in row.get('sources',[])})
            source_wallets=sorted({str(dict(self.traders).get(name,'')).lower()
                                   for name in source_names if dict(self.traders).get(name)})
            proofs=self.store.state.get('activity_proofs',{})
            source_buy_at=max((number(proofs.get(wallet+'|'+key)) for wallet in source_wallets),default=0.)
            next_values=dict(eventKey=key,sourceNames=source_names,sourceWallets=source_wallets,
                coefficient=ratio,legs=[dict(condition=r.get('condition'),token=str(r.get('token') or ''),
                    targetQuantity=r.get('target_quantity',r.get('quantity')),
                    sourceBuyAt=source_buy_at) for r in rows],
                availableCash=round(available,6),requiredCash=round(required,6),
                firstDeferredAt=previous.get('firstDeferredAt') or time.time())
            if (not previous or time.time()-previous.get('updatedAt',0)>=30 or
                    abs(number(previous.get('availableCash'))-available)>=.01 or
                    abs(number(previous.get('requiredCash'))-required)>=.01):
                self.store.commit('LIVE_CASH_DEFERRED',next_values)
            self.event_execution_detail=dict(stage='live_order_preflight',event=key,reason='insufficient cash; coefficient unchanged; full basket deferred',
                checks={'availableCash':round(available,6),'requiredCash':round(required,6),'sufficientCash':False},
                cashReservations=cash_details,
                legs=[dict(condition=r.get('condition'),token=str(r.get('token','')),entryBudget=r.get('entry_budget'),
                           targetQuantity=r.get('target_quantity',r.get('quantity'))) for r in rows])
            if not previous:
                getattr(self,'error_logger',lambda _:None)(
                    f'ENTRY WAIT | {key} | insufficient cash; ratio unchanged; entire basket deferred | {detail} | '+
                    json.dumps(cash_details,sort_keys=True,separators=(',',':'),default=str)+' | '+
                    json.dumps(self.event_execution_detail,sort_keys=True,separators=(',',':'),default=str))
                first=rows[0] if rows else {}
                self.store.commit('ENTRY_WAIT',dict(event_key=key,reason='cash_wait',
                    market_title=first.get('title') or key,
                    market_slug=first.get('slug'),
                    skip_reason=localize('недостаточно свободного баланса'),
                    sources=first.get('sources') or [],
                    condition=first.get('condition'),token=first.get('token'),
                    text=localize('недостаточно свободного баланса')))
            return False
        from .reconcile import active_event_orders
        if active_event_orders(self.store.state,key):
            defer('event_awaiting_execution');return
        if any(o.get('no_match') and o.get('row',{}).get('event_key')==key
               and o.get('retry_at',0)>time.time() for o in self.store.state.get('live_orders',{}).values()):
            defer('event_retry_backoff');return
        activity_leg_reentry=(len(rows)==1 and rows[0].get('confirmed_activity_reentry'))
        strict=bool(self.c.get('preserve_source_coverage')) and not activity_leg_reentry
        self._basket_source_snapshot=None
        if not all(self.entry_row_allowed(r) for r in rows):
            defer('event_entry_not_allowed');return
        if getattr(self,'merger',None) and any(self.merger.busy(p['condition']) for p in self.store.opened() if p.get('event_key')==key):
            defer('event_merge_pending');return
        import uuid
        ident=uuid.uuid4().hex
        if any(b['event_key']==key and b['status'] not in ('complete','aborted') for b in self.store.state.get('event_orders',{}).values()):
            defer('event_basket_pending');return
        # An external exit in ANY sibling must block replenishing the event.
        self.sync_manual_sales(force=True)
        from .market_event import event_is_stopped
        if event_is_stopped(key,self.store.state.get('manual_event_exits',{})):
            defer('event_manual_exit');return
        for pos in self.store.opened():
            if pos.get('event_key')!=key:continue
            if self.active(pos['condition']) or pos['condition'] in self.pending():
                defer('event_awaiting_execution');return
            inventory=self.gateway.inventory(pos['token'])
            if abs(inventory-pos['quantity'])>1e-8:
                inventory=self.current_inventory(pos['token'])
                if not self.sync_position_inventory(pos,inventory,'BUY basket'):return
        self.account()
        rotating=next((r['condition'] for r in rows if r.get('rotation')),None)
        event_c=self.event_config(key)
        gate=self.c.get('_fresh_entries')
        # Confirmed activity BUY rows are already proof that the source traded.
        # Skip the lagging positions API recheck before posting this entry.
        source_trade_confirmed=bool(rows) and all(r.get('source_trade_confirmed') for r in rows)
        if gate and not event_c['_continuing_event'] and not source_trade_confirmed:
            wallets=dict(self.traders)
            names={n for r in rows for n in r.get('sources',[])}
            if not names or not all(gate.recheck(self.api,wallets.get(n),key) for n in names):
                defer('event_entry_not_allowed');return
        if not self.account_ok:
            defer('event_account_wait');return
        targets=self.refresh_event_targets(key,rows) if event_c['_continuing_event'] else None
        if targets is not None:
            rows=[dict(r,target_quantity=targets.get((r['condition'],r['token']),0),
                       source_target_quantity=self.store.state.get('event_intents',{}).get(r['condition'],{}).get('target_quantity',0)) for r in rows
                  if targets.get((r['condition'],r['token']),0)>.010001]
        if not rows:
            defer('event_rebalance_tolerance');return
        prepared=[];baselines={}
        # Prepare every signature and validate every inventory before any post.
        for row_index,row in enumerate(rows):
            cid=row['condition'];token=row['token']
            pos=self.store.state['positions'].get(cid)
            is_add=adding or bool(row.get('source_add_sizes'))
            expected=pos['quantity'] if pos and pos['status']=='open' and pos['token']==token else 0.
            if is_add and not expected and pos and pos.get('status')=='sold':
                is_add=False
            if is_add and not expected:raise ValueError('Event add requires an existing position')
            if self.active(cid) or cid in self.pending():
                defer('event_awaiting_execution');return
            if token in self.foreign_tokens:
                defer('event_external_order');return
            inventory=self.gateway.inventory(token)
            carried=0.
            if pos and pos.get('status')=='open' and pos.get('token')==token:
                if abs(inventory-pos['quantity'])>1e-8:
                    inventory=self.current_inventory(token)
                    if not self.sync_position_inventory(pos,inventory,'BUY basket'):return
                expected=pos['quantity']
            elif (not expected and pos and pos.get('status')=='sold' and pos.get('token')==token
                    and 0<pos.get('dust_quantity',0)<.01
                    and 0<=inventory<=pos['dust_quantity']+.010001):
                carried=inventory
                expected=inventory
            elif abs(inventory-expected)>1e-8:
                # Untracked balance is not this strategy's inventory. Preserve
                # the foreign-token guard instead of attaching it to a new lot.
                wait=InventoryWait(token,expected,inventory,'BUY basket',cid)
                record_inventory_wait(self.store,key,cid,wait)
                defer('event_foreign_inventory');return
            if abs(inventory-expected)>1e-8:
                wait=InventoryWait(token,expected,inventory,'BUY basket',cid)
                record_inventory_wait(self.store,key,cid,wait)
                defer('event_foreign_inventory');return
            clear_inventory_wait(self.store,cid)
            baselines[cid]=expected
            market_metadata=self.api.market_fresh(cid)
            market_reason=eligible_market(market_metadata,time.time(),event_c)
            if market_reason:
                defer('event_'+market_reason);return
            try:book=self.event_book(token,key)
            except MarketUnavailable:
                defer('event_unavailable')
                return
            asks=levels(book,'asks')
            if not asks:
                defer('event_empty_book')
                return
            spread_ceiling=buy_spread_ceiling(book,self.c)
            if spread_ceiling is None:
                defer('event_crossed_book');return
            tick=float(book.get('tick_size','.01'))
            # CLOB prices must be strictly below 1. Never sign a 1.000 price;
            # if the best ask is 1.000, defer until a legal ask is available.
            ceiling=min(spread_ceiling,1.0-tick)
            if event_c['_continuing_event']:
                anchors=self._attempt_ask_anchors
                anchor=anchors.setdefault(token,asks[0][0])
                ceiling=min(ceiling,anchor+.10)
            if asks[0][0]>ceiling:
                defer('event_entry_price_distance');return
            price=down(min(ceiling,asks[0][0]+self.c.get('live_max_slippage',.02)),tick)
            target=row.get('target_quantity')
            planned_source_deficit=target
            source_target=row.get('source_target_quantity',target)
            if target is not None:target=minimum_add_quantity(target,book,asks[0][0])
            if target is not None and not buy_minimum_met(target,book,asks[0][0]):
                defer('event_minimum');return
            rounding_args=dict(nearest=True,rate=row['rate'],exponent=row['exponent'],asks=asks,price_buffer=0)
            flexible=event_c['_continuing_event'] and self._attempt_requote
            if flexible:rounding_args['price_buffer']=.10
            if target is not None:rounding_args['min_quantity']=target
            quote=market_buy_quote if target is not None and target<float(book.get('min_order_size',5)) else exact_buy_quote
            if target is not None:
                price,qty=quote(target,asks[0][0],price,float(book.get('tick_size','.01')),**rounding_args)
                if qty+1e-8<target:
                    raise ValueError('Exchange rounding reduced the configured copy target')
            else:
                defer('event_copy_target_unavailable');return
            scale=row.get('event_scale_record',{})
            if not is_add and scale.get('basis')=='first_entry' and scale.get('anchor_condition')==cid and abs(qty-scale['bot_quantity'])>1e-8:
                raise ValueError('Anchor quantity changed during preflight; waiting for a consistent event quote')
            if not buy_minimum_met(qty,book,price):
                defer('event_minimum');return
            if strict and sum(q for p,q in asks if p<=price+1e-9)+1e-8<qty:
                raise ValueError('Insufficient depth for complete event leg')
            position_id=protocol_v2_position_id(market_metadata,token)
            o=(self.gateway.prepare(token,'BUY',price,qty,False,exact_quantity=True,position_id=position_id)
               if target is not None and qty+1e-8>=float(book.get('min_order_size',5)) else
               self.gateway.prepare(token,'BUY',price,qty,False,position_id=position_id))
            if target is not None and o['version']!=2:raise ValueError('Exact event quantities require collateral-denominated buy fees')
            r=copy.deepcopy(row);r['event_id']=ident
            r['_planned_source_deficit']=planned_source_deficit
            if flexible:r['execution_slippage_ceiling']=ceiling
            if carried:r['confirmed_dust_baseline']=carried
            if source_target is not None:
                r['source_target_quantity']=source_target
                from .copy import accepted_buy_excess
                prior_excess=accepted_buy_excess(self.store.state,pos) if expected and pos else 0.
                total_excess=max(0.,expected+qty-source_target)
                r['minimum_buy_excess']=max(0.,total_excess-prior_excess)
                r['target_quantity']=source_target+total_excess
            r['source_wallets']={n:dict(self.traders)[n] for n in r.get('sources',[])}
            o.update(condition=cid,row=r,created_at=time.time(),accounted=0.,fills=[],event_id=ident,event_unsubmitted=True,retain_partial=event_c['_continuing_event'])
            if is_add:o['source_add_sizes']=row['source_add_sizes']
            prepared.append(o)
        if not prepared:
            if not self.event_execution_reason:
                defer('event_balance_below_minimum' if self.active_event_balance_wait
                      else 'event_no_executable_leg')
            return
        rows=[o['row'] for o in prepared]
        baselines={o['condition']:baselines[o['condition']] for o in prepared}
        def debit(o):
            return o['quantity']*(o['price']+fee_per_share(min(o['price'],.5),o['row']['rate'],o['row']['exponent']))
        cash=self.available_cash(exclude=rotating)
        required=required_basket_cash(prepared,debit)
        if not can_fund_basket(cash,required):
            self.active_event_balance_wait=True
            defer_cash(cash,required)
            self.event_execution_reason='cash_waiting'
            return
        if targets is not None:
            latest=self.refresh_event_targets(key,rows)
            if any(abs(latest.get((o['condition'],o['token']),0)-o['row'].get('_planned_source_deficit',0))>1e-8 for o in prepared):
                # Compare deficit-to-buy against the planned deficit, not the
                # total desired position. No order has been persisted yet.
                raise EventQuoteChanged('Source quantities changed before submission',latest)
        if not all(self.entry_row_allowed(o['row']) for o in prepared):
            defer('event_entry_not_allowed');return
        if strict:
            from .basket_guard import check
            # Include a cent per order for collateral/fee rounding, as in the
            # initial basket budget. A marginal profit must not hide rounding loss.
            purchases=[dict(token=o['token'],quantity=o['quantity'],debit=debit(o)+.01,
                minimum_buy_excess=o['row'].get('minimum_buy_excess',0),
                minimum_order_applied=o['row'].get('minimum_order_applied',False)) for o in prepared]
            if not check(self,key,rows,purchases,live=True):
                defer(self.store.state.get('event_coverage_waiting',{}).get(key) or 'event_coverage_unavailable');return
        # Requote the whole basket before any durable reservation or submission.
        # Never reprice a single signed leg without rechecking total cost/coverage.
        if strict:
            for o in prepared:
                latest_asks=levels(self.event_book(o['token'],key),'asks')
                if sum(q for p,q in latest_asks if p<=o['price']+1e-9)+1e-8<o['quantity']:
                    raise EventQuoteChanged('Basket depth changed before submission')
        # A one-leg event is safe to route through the ordinary limit-entry
        # lifecycle: it already handles post-only GTC orders, source checks,
        # price-move/timeout cancellation, and market fallback. Keep multi-leg
        # baskets on the FOK event path so one leg cannot sit unmatched while
        # another fills.
        if self.c.get('limit_entry_seconds',0)>0 and not adding and not event_c['_continuing_event']:
            if len(prepared)==1:
                from .copy import pending_limit_entry
                order=prepared[0]
                event_scale=order['row'].get('event_scale_record')
                if event_scale and key not in self.store.state.get('event_scales',{}):
                    self.store.commit('EVENT_SCALE',dict(event_key=key,event_scale_record=event_scale))
                book=self.event_book(order['token'],key)
                pending=pending_limit_entry(self.c,order['row'],book,
                                            rotation=bool(order['row'].get('rotation')))
                if pending is not None:
                    pending['row']=dict(order['row'])
                    pending['row'].pop('event_id',None)
                    self.execute('PENDING',pending)
                    self.event_execution_reason='limit_order_pending'
                    return
                runtime=getattr(self,'runtime',None)
                if runtime:
                    runtime.info('LIMIT ORDER NOT CREATED | no valid maker price | %s | ask %.3f offset %dc',
                        order['row'].get('title') or key,
                        levels(book,'asks')[0][0] if levels(book,'asks') else 0.,
                        self.c.get('limit_entry_price_offset_cents',2))
                self.event_execution_reason='limit_price_unavailable'
                return
            elif len(prepared)>1:
                runtime=getattr(self,'runtime',None)
                if runtime:
                    runtime.info('LIMIT ORDER SKIPPED | multi-leg event uses atomic basket execution | %s | legs %d',
                                 key,len(prepared))
        self.store.commit('LIVE_EVENT',dict(id=ident,event_key=key,status='assembling',retain_partial=event_c['_continuing_event'],created_at=time.time(),
                          order_ids=[o['id'] for o in prepared],conditions=[r['condition'] for r in rows],baselines=baselines,
                          source_sizes={r['condition']:r['source_add_sizes'] for r in rows if r.get('source_add_sizes')},orders=prepared))
        # All legs are durably reserved before the first network submission.
        # Do not wait behind a long source scan while the basket deadline runs.
        for prepared_order in prepared:
            try:self.submit_event_order(self.store.state['live_orders'][prepared_order['id']])
            except Exception as exc:
                self.execution_errors.append('LIVE event submit '+prepared_order['id']+': '+str(exc))

    def submit_event_order(self,o):
        o=self.store.state['live_orders'][o['id']]
        if o.get('done') or not o.get('event_unsubmitted'):return
        if o.get('book_retry_at',0)>time.time():return
        if not self.entry_row_allowed(o['row']):
            self.persist_order(o,done=True,event_unsubmitted=False,rejected=True);return
        from .market_event import event_is_stopped
        if event_is_stopped(o['row'].get('event_key'),self.store.state.get('manual_event_exits',{})):
            self.persist_order(o,done=True,event_unsubmitted=False);return
        basket=self.store.state['event_orders'][o['event_id']]
        gate=self.c.get('_fresh_entries');key=o['row'].get('event_key')
        if gate and not self.active_event({'event_key':key}):
            names=o['row'].get('sources',[])
            if not names or not all(gate.allowed(dict(self.traders).get(n),key) for n in names):
                self.persist_order(o,done=True,event_unsubmitted=False)
                return
        if not basket.get('retain_partial') and any(self.store.state['live_orders'][oid].get('rejected') for oid in basket['order_ids']):
            self.store.commit('EVENT_STATE',dict(basket,status='unwinding'))
            basket=self.store.state['event_orders'][o['event_id']]
        if basket['status']!='assembling' or time.time()-basket['created_at']>=60:
            self.persist_order(o,done=True,event_unsubmitted=False);return
        # Recheck each leg immediately before its first post. A quote may have
        # changed while other signatures were being prepared.
        for attempt in range(2):
            try:
                book=self.api.book(o['token'])
                break
            except StaleBook:
                if attempt==0:continue
                # Nothing has been posted: retain the reservation and retry,
                # without classifying an old quote as an execution failure.
                self.persist_order(o,book_retry_at=time.time()+10)
                return
        asks=levels(book,'asks')
        ceiling=buy_spread_ceiling(book,self.c)
        if ceiling is None or o['price']>ceiling+1e-9:
            self.persist_order(o,done=True,event_unsubmitted=False,rejected=True,
                               rejection_reason='buy spread limit')
            return
        if self.c.get('preserve_source_coverage') and sum(q for p,q in levels(book,'asks') if p<=o['price']+1e-9)+1e-8<o['quantity']:
            self.persist_order(o,done=True,event_unsubmitted=False,rejected=True,
                               rejection_reason='insufficient basket depth')
            return
        self.persist_order(o,event_unsubmitted=False)
        self.sync_order(self.store.state['live_orders'][o['id']],first_submission=True)

    def recover_legacy_event_attempts(self):
        """Retain legacy completion fills, without reviving manual event exits."""
        state=self.store.state
        for ident,saved in list(state.get('event_orders',{}).items()):
            if saved['status'] in ('complete','aborted'):continue
            if saved.get('retain_partial') and not saved.get('legacy_recovered'):continue
            key=saved['event_key']
            from .market_event import event_is_stopped
            if event_is_stopped(key,state.get('manual_event_exits',{})):continue
            continuing=any(v>0 for v in saved.get('baselines',{}).values()) or any(
                p.get('event_key')==key and p.get('opened_at',float('inf'))<saved['created_at']
                for p in state['positions'].values())
            if not continuing:continue
            # Journal the migration before reconciling/submitting any old order.
            if not saved.get('legacy_recovered'):
                self.store.commit('EVENT_STATE',dict(saved,retain_partial=True,status='assembling',
                                                    legacy_recovered=True))
            for oid in saved['order_ids']:
                o=state['live_orders'][oid]
                if o.get('done'):continue
                if o.get('event_unsubmitted'):
                    self.persist_order(o,done=True,event_unsubmitted=False)
                else:self.persist_order(o,cancel_requested=True)
            for o in list(self.active()):
                if (o['side']=='SELL' and o['condition'] in saved['conditions']
                    and o.get('sale',{}).get('reason')=='event combination incomplete; unwind'
                    and o['created_at']>=saved['created_at']):
                    self.persist_order(o,cancel_requested=True)

    def manage_events(self):
        self.recover_legacy_event_attempts()
        for ident,saved in list(self.store.state.get('event_orders',{}).items()):
            basket=dict(saved)
            orders=[self.store.state['live_orders'][oid] for oid in basket['order_ids']]
            tokens={o['condition']:o['token'] for o in orders}
            positions=[p for p in self.store.opened() if tokens.get(p['condition'])==p['token'] and
                       p['quantity']>basket.get('baselines',{}).get(p['condition'],0)+.010001]
            if basket['status']=='complete':continue
            if basket.get('retain_partial') and basket['status']=='assembling':
                # A completion attempt may fill only part of an existing hedge.
                # Keep confirmed fills; the source target is recomputed next pass.
                if all(o.get('done') for o in orders):
                    basket['status']='complete';self.store.commit('EVENT_STATE',basket)
                elif time.time()-basket['created_at']>=60:
                    for o in orders:
                        if o.get('done'):continue
                        if o.get('event_unsubmitted'):
                            self.persist_order(o,done=True,event_unsubmitted=False)
                        else:self.persist_order(o,cancel_requested=True)
                continue
            if basket['status']=='aborted':
                if not any(o.get('accounted',0)>basket.get('accounted_at_abort',{}).get(o['id'],o.get('accounted',0))+1e-8 for o in orders):continue
                late={}
                for o in orders:
                    late[o['condition']]=late.get(o['condition'],0)+max(0,o.get('accounted',0)-basket.get('accounted_at_abort',{}).get(o['id'],o.get('accounted',0)))
                # Preserve subsequent independent purchases; unwind only recovered fills.
                basket['baselines']={p['condition']:max(0,p['quantity']-late.get(p['condition'],0))
                    for p in self.store.opened() if tokens.get(p['condition'])==p['token']}
                positions=[p for p in self.store.opened() if tokens.get(p['condition'])==p['token'] and late.get(p['condition'],0)>.010001]
                basket['status']='unwinding' # A recovered late fill is still ours.
                self.store.commit('EVENT_STATE',basket)
            if basket['status']=='assembling':
                full=all(o.get('done') and o.get('accounted',0)>=o['quantity']-.010001 for o in orders)
                if full:
                    basket['status']='complete';self.store.commit('EVENT_STATE',basket);continue
                failed=any(o.get('rejected') or (o.get('done') and o.get('accounted',0)<o['quantity']-.010001) for o in orders)
                if not failed and time.time()-basket['created_at']<60:continue
                if (not positions and any(o.get('no_match') for o in orders)
                        and all(o.get('done') and o.get('accounted',0)==0 for o in orders)):
                    basket.update(status='aborted',no_fill=True,
                                  accounted_at_abort={o['id']:0 for o in orders})
                    self.store.commit('EVENT_STATE',basket)
                    continue
                basket['status']='unwinding';self.store.commit('EVENT_STATE',basket)
            # Never release an ambiguous order or sell before matching its fills.
            for o in orders:
                if o.get('done'):continue
                if o.get('event_unsubmitted'):
                    self.persist_order(o,done=True,event_unsubmitted=False)
                else:self.persist_order(o,cancel_requested=True)
            if any(self.active(cid) for cid in basket['conditions']):continue
            if positions:
                for pos in positions:
                    baseline=basket.get('baselines',{}).get(pos['condition'],0)
                    try:self.execute('PARTIAL_SELL' if baseline else 'SELL',dict(condition=pos['condition'],
                        quantity=pos['quantity']-baseline,reason='event combination incomplete; unwind'))
                    except InventoryWait as exc:
                        record_inventory_wait(self.store,basket['event_key'],pos['condition'],exc)
                    except Exception as exc:self.execution_errors.append('LIVE event unwind '+ident+': '+str(exc))
            else:
                basket['status']='aborted'
                basket['accounted_at_abort']={o['id']:o.get('accounted',0) for o in orders}
                self.store.commit('EVENT_STATE',basket)

    def occupied_slots(self,exclude=None):
        return len(({p['condition'] for p in self.store.opened()}|set(self.pending())|{o['condition'] for o in self.active()}|self.reservations())-{exclude})

    def sync_manual_sales(self,force=False):
        if not hasattr(self.gateway,'account_trades'):return
        now=time.time()
        if not force and now-getattr(self,'manual_checked_at',0)<30:return
        self.manual_checked_at=now
        for pos in self.store.opened():
            cid=pos['condition']
            if getattr(self,'merger',None) and self.merger.busy(cid):continue
            if (0<=pos['quantity']<.010001 and 'partial_pnl' in pos
                and not self.active(cid) and cid not in self.pending()
                and self.gateway.inventory(pos['token'])<.010001):
                self.store.commit('LIVE_DUST_CLOSE',dict(condition=cid))
        positions=self.store.opened()
        if not positions:return
        trades=self.gateway.account_trades(min(p['opened_at'] for p in positions))
        known={str(k).lower() for k in self.store.state.get('live_orders',{})}
        seen=set(self.store.state.get('manual_sale_keys',[]))
        for pos in positions:
            cid=pos['condition'];fills=[]
            if getattr(self,'merger',None) and self.merger.busy(cid):continue
            for t in trades:
                if str(t.get('status','')).upper().replace('TRADE_STATUS_','')!='CONFIRMED':continue
                at=number(t.get('match_time',0))
                if at<pos['opened_at']:continue
                legs=[]
                if str(t.get('trader_side','')).upper()=='TAKER' and str(t.get('side','')).upper()=='SELL' and str(t.get('asset_id'))==pos['token']:
                    legs.append((t.get('taker_order_id'),t.get('size'),t.get('price'),False))
                for m in t.get('maker_orders',[]):
                    if (str(m.get('maker_address','')).lower()==self.gateway.wallet.lower()
                        and str(m.get('asset_id'))==pos['token'] and str(m.get('side','')).upper()=='SELL'):
                        legs.append((m.get('order_id'),m.get('matched_amount'),m.get('price'),True))
                for oid,qty,price,maker in legs:
                    if not oid or str(oid).lower() in known:continue
                    if not t.get('id'):raise ValueError('Manual trade missing ID')
                    key=str(t['id'])+':'+str(oid).lower()
                    if key in seen:continue
                    qty=number(qty);price=number(price)
                    if qty<=0 or not 0<price<1:raise ValueError('Invalid manual sale fill')
                    fee=0. if maker else round(qty*fee_per_share(price,pos['rate'],pos['exponent']),5)
                    fills.append(dict(key=key,quantity=qty,proceeds=qty*price-fee,sale_fees=fee,
                                      sale_price=price,reason='manual sale',condition=cid,trade_at=at))
                    seen.add(key)
            if not fills:continue
            # Reconcile/cancel bot orders before attributing an external inventory change.
            if not self.cancel(cid):continue
            pos=self.store.state['positions'][cid]
            if pos['status']!='open':continue
            quantity=sum(f['quantity'] for f in fills)
            if quantity>pos['quantity']+1e-6:
                raise ValueError('Confirmed manual sale exceeds tracked inventory: '+cid)
            if cid in self.pending():self.store.commit('CANCEL_PENDING',dict(condition=cid))
            for fill in sorted(fills,key=lambda f:(f['trade_at'],f['key'])):
                key=pos.get('event_key')
                if not key:
                    from .identity import market_condition
                    metadata=self.api.market(cid)
                    events={e['slug'] for e in metadata.get('events',[]) if e.get('slug')}
                    key=next(iter(events)) if len(events)==1 else 'market:'+market_condition(cid)
                fill['event_key']=key
                self.store.commit('LIVE_MANUAL_SELL',fill)
            pos=self.store.state['positions'].get(cid)
            if pos and pos.get('status')=='open':
                actual=self.current_inventory(pos['token'])
                if not self.sync_position_inventory(pos,actual,'manual sale'):continue

    def close_manual_events(self):
        exits=self.store.state.get('manual_event_exits',{})
        if not exits:return
        from .identity import market_condition
        from .market_event import event_is_stopped,matches_parent_event
        def event(row):
            if row.get('event_key'):return row['event_key']
            metadata=self.api.market(row['condition'])
            keys={e['slug'] for e in metadata.get('events',[]) if e.get('slug')}
            return next(iter(keys)) if len(keys)==1 else 'market:'+market_condition(row['condition'])
        for cid,p in list(self.pending().items()):
            if event_is_stopped(event(p.get('row',p)),exits) and self.cancel(cid):
                self.store.commit('CANCEL_PENDING',dict(condition=cid))
        for order in list(self.active()):
            if (order['side']=='BUY' and event_is_stopped(event(order['row']),exits)) or matches_parent_event(event(order['row']),self.c.get('hold_until_resolution_events',[])):
                if order.get('event_unsubmitted'):self.persist_order(order,done=True,event_unsubmitted=False)
                else:self.cancel(order['condition'])
        waiting=self.store.state.setdefault('manual_exit_stale',{})
        opened={p['condition']:p for p in self.store.opened()}
        for cid in list(waiting):
            if cid not in opened or not event_is_stopped(event(opened[cid]),exits) or self.active(cid):waiting.pop(cid,None)
        for pos in opened.values():
            cid=pos['condition']
            if not event_is_stopped(event(pos),exits) or self.active(cid):continue
            previous=waiting.get(cid,{})
            if time.time()<previous.get('retry_at',0):continue
            try:
                payout=self.api.settlement(cid,pos['token'])
                if payout is not None:self.execute('SETTLE',dict(condition=cid,payout=payout))
                elif not matches_parent_event(event(pos),self.c.get('hold_until_resolution_events',[])):
                    self.execute('SELL',dict(condition=cid,reason='manual event exit'))
            except StaleBook as exc:
                now=time.time();logged=previous.get('logged_at')
                if logged is None or now-logged>=300:
                    getattr(self,'error_logger',lambda _:None)(
                        'LIVE manual event exit waiting | '+pos.get('title',cid)+' | '+str(exc))
                    logged=now
                waiting[cid]=dict(retry_at=now+30,logged_at=logged)
                continue
            except InventoryWait as exc:
                record_inventory_wait(self.store,pos.get('event_key'),cid,exc)
                waiting[cid]=dict(retry_at=time.time()+15,logged_at=previous.get('logged_at'))
                continue
            waiting.pop(cid,None)

    def available_cash(self,exclude=None):
        if not self.account_ok:return 0.
        return self.cash_reservation_details(exclude).get('freeCash',0.)

    def cash_reservation_details(self,exclude=None):
        """Current exchange collateral after real outstanding-order reserves."""
        cash=max(0.,float(self.store.state.get('cash',0.) or 0.))
        tracked=max(0.,float(self.buy_reserve(exclude) or 0.))
        foreign=max(0.,float(self.foreign_reserve or 0.))
        return dict(accountOk=bool(self.account_ok),cashBalance=round(cash,6),
                    trackedOrderReserve=round(tracked,6),
                    untrackedExchangeOrderReserve=round(foreign,6),
                    untrackedBuyOrders=int(getattr(self,'foreign_buy_order_count',0)),
                    freeCash=round(max(0.,cash-tracked-foreign),6))

    def buy_reserve(self, exclude=None):
        # Union of pending allocations and durable live orders, without counting
        # the same market twice. Unknown/cancel-in-flight orders still reserve cash.
        reserved={cid:p['budget'] for cid,p in self.pending().items() if cid!=exclude}
        orders={}
        for o in self.active():
            # exclude replaces a pending allocation, never an actual order.
            if o['side']!='BUY':continue
            price=o['price'];row=o.get('row',{})
            unit=price+(0 if o.get('maker') else fee_per_share(min(price,.5),row.get('rate',0),row.get('exponent',1)))
            amount=max(0.,o['quantity']-o.get('accounted',0))*unit
            orders[o['condition']]=orders.get(o['condition'],0)+amount
        for cid,amount in orders.items():reserved[cid]=max(reserved.get(cid,0),amount)
        return sum(reserved.values())

    def settlement_reserve(self):
        # Diagnostic subset of buy_reserve, NOT an additional cash deduction.
        # Unknown/matched obligations remain reserved once until reconciled.
        amount=0.
        for o in self.active():
            if o['side']!='BUY' or not self.order_settling(o):continue
            row=o.get('row',{});price=o['price']
            unit=price+(0 if o.get('maker') else fee_per_share(min(price,.5),row.get('rate',0),row.get('exponent',1)))
            amount+=max(0.,o['quantity']-o.get('accounted',0))*unit
        return amount

    def order_settling(self,o):
        remote=getattr(self,'remote_orders',{})
        return (not o.get('maker') or o.get('confirmation_pending') or
                number(remote.get(o['id'].lower(),{}).get('size_matched',0))>o.get('accounted',0)+1e-6 or
                (o.get('acknowledged') and o['id'].lower() in getattr(self,'missing_order_ids',set())))

    def account(self):
        self.account_ok=False
        self.account_stage='collateral balance'
        # Refresh collateral independently before order-history reconciliation.
        # If /data/orders is temporarily down, the UI can still show a fresh
        # cash figure. account_ok remains false until BOTH calls succeed, so no
        # live order can use a partial account snapshot.
        cash=self.gateway.balance()
        if cash<0:raise ValueError('Invalid exchange balance')
        self.store.commit('LIVE_CASH',dict(cash=cash))
        self.account_stage='open orders'
        orders=self.gateway.open_orders()
        self.account_stage='match local and exchange orders'
        self.store.state['exchange_open_order_ids']=[str(o['id']).lower() for o in orders]
        self.store.state['exchange_orders_checked_at']=time.time()
        known={str(k).lower():v for k,v in self.store.state.get('live_orders',{}).items()}
        remote={str(o['id']).lower():o for o in orders}
        self.remote_orders=remote
        self.missing_order_ids={o['id'].lower() for o in self.active() if o['id'].lower() not in remote}
        # A short grace period absorbs normal fill/balance propagation. Its
        # deadline is durable order creation time, so polling/restarts cannot
        # prolong a global pause indefinitely.
        self.foreign_tokens={str(x['asset_id']) for x in orders if str(x['id']).lower() not in known}
        foreign_buys=[x for x in orders if str(x['id']).lower() not in known and x['side']=='BUY']
        self.foreign_buy_order_count=len(foreign_buys)
        self.foreign_reserve=sum(max(0.,number(x['original_size'])-number(x['size_matched']))*number(x['price'])
                                 for x in foreign_buys)
        self.account_ok=True
        # Reconcile locally tracked legs against the account's CLOSED
        # positions. A confirmed MERGE or external close can remove inventory
        # without producing a CLOB SELL fill for this process to attribute.
        # Only consume a complete, condition-scoped snapshot and never while
        # this bot still has an order in flight for the token.
        if time.time()-getattr(self,'closed_positions_check_attempt',0)>=30:
            self.closed_positions_check_attempt=time.time()
            self.account_stage='closed-position reconciliation'
            try:self.reconcile_closed_positions()
            except Exception as exc:self.execution_errors.append('LIVE position reconciliation: '+str(exc))
            try:
                control=self.api.request_control
                previous_background=getattr(control,'background',False)
                control.background=True
                try:self.reconcile_combo_positions()
                finally:control.background=previous_background
            except Exception as exc:self.execution_errors.append('LIVE combo reconciliation: '+str(exc))
        if time.time()-getattr(self,'portfolio_check_attempt',0)>=60:
            self.portfolio_check_attempt=time.time()
            # Portfolio valuation is display-only. Keep its /value requests in
            # the shared background lane so source activity and order checks
            # retain the foreground API budget.
            control=self.api.request_control
            previous_background=getattr(control,'background',False)
            control.background=True
            self.account_stage='portfolio valuation'
            try:
                value=self.api.positions_value(self.gateway.wallet)
                self.store.commit('LIVE_PORTFOLIO',dict(value=getattr(self.gateway,'collateral_balance',cash)+value))
            except Exception as exc:
                self.execution_errors.append('LIVE portfolio value: '+str(exc))
            finally:
                control.background=previous_background
        checked_at=self.store.state.get('account_portfolio_checked_at',0)
        balance=(self.store.state.get('account_portfolio_value')
                 if time.time()-checked_at<=180 else None)
        self.account_stage='publish balance heartbeat'
        try:update_live_balance(self.c,balance)
        except (OSError,TypeError,ValueError):pass
        self.account_stage=None
        telemetry=getattr(self,'telemetry',None)
        if telemetry:telemetry.publish()

    def reconcile_closed_positions(self):
        opened=[p for p in self.store.state.get('positions',{}).values()
                if p.get('status')=='open' and p.get('token') and p.get('condition')]
        waits=self.store.state.get('inventory_waits',{})
        # Settled/sold positions no longer require an exchange balance check.
        # Remove stale waits before querying the Data API, whose CLOSED feed
        # may not include a locally accounted settlement.
        for wait_key in list(waits):
            pos=self.store.state.get('positions',{}).get(wait_key,{})
            if pos.get('status') in ('sold','settled','voided'):
                clear_inventory_wait(self.store,wait_key)
        waits=self.store.state.get('inventory_waits',{})
        # Internal position keys are condition|token, while the Data API's
        # condition filter and condition_id contain only the condition hash.
        conditions=sorted({p['condition'].split('|',1)[0] for p in opened}
                          |{str(cid).split('|',1)[0] for cid in waits})
        if not conditions:return
        rows=[]
        # positions_pagewalk rejects incomplete pagination, so no partial
        # response can close a local position.
        for start in range(0,len(conditions),20):
            rows.extend(positions_pagewalk(self.api,self.gateway.wallet,'CLOSED',200,
                                           conditions=conditions[start:start+20]))
        by_token={str(r['token_id']):r for r in rows}
        now=time.time()
        # Clear orphaned waits too: settlement may already have moved the local
        # position out of OPEN, so iterating open positions alone would leave
        # a stale PENDING line forever.
        for wait_key,wait in list(waits.items()):
            if self.active(wait_key):continue
            row=by_token.get(str(wait.get('token','')))
            if not row or row.get('status')!='CLOSED':continue
            if str(row.get('condition_id'))!=str(wait_key).split('|',1)[0]:continue
            try:
                actual=max(0.,number(row.get('current_size',0)))
                last_event=number(row['last_event_at'])
            except (KeyError,TypeError,ValueError):continue
            if actual<5. and now-last_event<=7*24*3600:
                clear_inventory_wait(self.store,wait_key)
        for pos in opened:
            token=str(pos['token']);row=by_token.get(token)
            if not row or row.get('status')!='CLOSED':continue
            if str(row.get('condition_id'))!=pos['condition'].split('|',1)[0]:continue
            if self.active(pos['condition']):continue
            if any(j.get('condition')==pos['condition'] and j.get('status') in ('prepared','submitted','confirming','waiting')
                   for j in self.store.state.get('merge_jobs',{}).values()):continue
            try:
                actual=max(0.,number(row.get('current_size',0)))
                last_event=number(row['last_event_at'])
                total_pnl=number(row.get('total_pnl',row.get('realized_pnl')))
            except (KeyError,TypeError,ValueError):continue
            # Closed endpoint rows may include below-minimum rounding dust.
            # The exchange will not accept a sale of that remainder; preserve
            # it as audit metadata while releasing the local slot.
            if actual>=5. or now-last_event>7*24*3600:continue
            if last_event+2<pos.get('opened_at',0):continue
            if pos.get('account_reconciled_at')==last_event:continue
            self.store.commit('LIVE_ACCOUNT_CLOSE',dict(
                condition=pos['condition'],token=token,actual_quantity=actual,
                total_pnl=total_pnl,last_event_at=last_event,
                reason='account reports CLOSED; residual below minimum sell size'))
            clear_inventory_wait(self.store,pos['condition'])

    def reconcile_combo_positions(self):
        """Reconcile tracked combo outcomes against the account's combo ledger."""
        from .activity_watch import fetch_combo_positions
        opened=[p for p in self.store.state.get('combo_positions',{}).values()
                if p.get('status')=='open' and p.get('condition') and p.get('token')]
        if not opened:return
        rows=fetch_combo_positions(self.gateway.wallet,api=self.api)
        by_identity={(str(r.get('combo_condition_id') or r.get('condition_id') or '').lower(),
                      str(r.get('combo_position_id') or r.get('position_id') or '')):r for r in rows}
        grouped=collections.defaultdict(list)
        for pos in opened:
            grouped[(str(pos['condition']).lower(),str(pos['token']))].append(pos)
        for identity,positions in grouped.items():
            row=by_identity.get(identity)
            if not row:continue
            sync_row={key:row.get(key) for key in (
                'status','legs','redeemable','current_size','realized_payout_usdc',
                'first_entry_at','resolved_at','settlement_tx_hash','tx_hash')}
            for pos in positions:
                unchanged=(pos.get('server_status')==sync_row.get('status') and
                    pos.get('legs')==(sync_row.get('legs') or pos.get('legs',[])) and
                    bool(pos.get('redeemable'))==bool(sync_row.get('redeemable')) and
                    abs(float(pos.get('current_size') or 0)-number(sync_row.get('current_size') or 0))<=1e-9 and
                    pos.get('realized_payout_usdc')==sync_row.get('realized_payout_usdc') and
                    pos.get('first_entry_at')==sync_row.get('first_entry_at'))
                if not unchanged:
                    self.store.commit('LIVE_COMBO_POSITION_SYNC',dict(key=pos['key'],row=sync_row))
            status=str(row.get('status') or '').upper()
            if not status.startswith('RESOLVED_') or bool(row.get('redeemable')):
                continue
            payout_value=row.get('realized_payout_usdc')
            if payout_value is None:continue
            payout=max(0.,number(payout_value))
            total_quantity=sum(max(0.,float(pos.get('quantity') or 0)) for pos in positions)
            if total_quantity<=1e-8:continue
            # The owner's combo ledger reports one payout for this outcome
            # token. Allocate it across source-specific local lots by shares.
            for pos in positions:
                share=max(0.,float(pos.get('quantity') or 0))/total_quantity
                self.store.commit('LIVE_COMBO_SETTLEMENT',dict(
                    key=pos['key'],payout_usdc=payout*share,
                    tx_hash=str(row.get('settlement_tx_hash') or row.get('tx_hash') or ''),
                    resolved_at=row.get('resolved_at'),status=status))

    def persist_order(self,o,**updates):
        o=dict(o,**updates);self.store.commit('LIVE_ORDER',o);return o

    def log_limit_cancelled(self,o,reason=None):
        current=self.store.state.get('live_orders',{}).get(o.get('id'),o)
        if (not current.get('maker') or current.get('side')!='BUY' or
                not current.get('limit_logged') or current.get('limit_cancel_logged')):
            return
        remaining=max(0.,float(current.get('quantity',0))-float(current.get('accounted',0)))
        detail=reason or current.get('cancel_reason') or current.get('exchange_status') or 'order closed without full fill'
        self.store.commit('LIVE_LIMIT_CANCELLED',dict(order_id=current['id'],reason=str(detail)[:160],
                                                       remaining_quantity=remaining))
        runtime=getattr(self,'runtime',None)
        if runtime:runtime.info('LIMIT ORDER CANCELLED order: %s unfilled: %.2f tokens reason: %s',
                                current['id'][-10:],remaining,str(detail)[:160])

    def retryable_cross(self,o,reason=None):
        message=str(reason if reason is not None else o.get('error','')).lower()
        return bool(o.get('maker') and 'post-only' in message and 'crosses book' in message)

    def reject_order(self,o,reason):
        message=str(reason).lower()
        no_match=('no orders found to match with fak order' in message or
                  "order couldn't be fully filled. fok orders are fully filled or killed" in message)
        retry=self.retryable_cross(o,reason)
        self.persist_order(o,done=True,rejected=True,error=str(reason)[:200],
                           retryable_cross=retry,no_match=no_match,retry_at=time.time()+(60 if no_match else 5) if retry or no_match else 0)
        if o.get('maker') and o.get('side')=='BUY':
            runtime=getattr(self,'runtime',None)
            if runtime:runtime.info('LIMIT ORDER REJECTED | %s | %s',o['id'][-10:],str(reason)[:180])
        if not retry and not no_match:self.execution_errors.append('LIVE rejected '+o['id']+': '+str(reason)[:200])

    def recover_entry(self,o,remote):
        """Read exchange evidence; a timeout or a missing order is not a no-fill."""
        now=time.time()
        status=str((remote or {}).get('status','')).upper()
        age=now-o['created_at']
        # Sports-market DELAYED is normally brief. When CLOB keeps returning
        # DELAYED but the order is already absent from open_orders, reconcile
        # it promptly instead of imposing the generic one-minute retry cadence.
        delayed_reconcile=(status=='DELAYED' or
                           (remote is None and o.get('exchange_status')=='DELAYED')) and age>=15
        if now-o.get('recovery_checked_at',0)<(5 if delayed_reconcile else 60):return False
        verified=o.get('recovery_verified_at')
        o=self.persist_order(o,recovery_checked_at=now,recovery_verified_at=None)
        trades=self.gateway.trades(o)  # Full asset history, not just remote associated IDs.
        fills,waiting,failed=matched_fills(o,trades)
        for fill in fills:
            if fill['key'] not in o.get('fills',[]):
                self.store.commit('LIVE_FILL',fill)
                o=self.store.state['live_orders'][o['id']]
        if waiting:return False
        matched=number((remote or {}).get('size_matched',o.get('exchange_matched',0)))
        if matched>o.get('accounted',0)+failed+1e-6:return False
        # A fully reconciled execution needs no cancellation acknowledgement.
        # Immediate orders may disappear from order lookup after execution.
        if o.get('accounted',0)>=o['quantity']-1e-6:
            self.persist_order(o,done=True);return True
        opened=self.gateway.open_orders()
        order_still_open=any(str(x['id']).lower()==o['id'].lower() for x in opened)
        if order_still_open:
            r=self.gateway.cancel(o['id'])
            if o['id'] in r.get('canceled',r.get('cancelled',[])):
                self.persist_order(o,cancel_ack=True)
            return False  # Recheck fills after cancellation, never release in the race.
        terminal=status in ('CANCELED','CANCELLED','EXPIRED','UNMATCHED','MATCHED','FILLED')
        missing_closed=False
        if not terminal and not o.get('cancel_ack'):
            r=self.gateway.cancel(o['id'])
            if o['id'] in r.get('canceled',r.get('cancelled',[])):
                self.persist_order(o,cancel_ack=True)
            else:
                reason=str(r.get('not_canceled',r.get('not_cancelled',{})).get(o['id'],'exchange cancellation not confirmed'))[:240]
                if o.get('recovery_wait_reason')!=reason:
                    self.persist_order(o,recovery_wait_reason=reason)
                    getattr(self,'error_logger',lambda _:None)('LIVE order reconciliation waiting | '+o['id']+' | '+reason)
                # Only the exchange's explicit already-closed response, not an
                # arbitrary 404/timeout, permits evidence-based reconciliation.
                missing_closed=((remote is None and age>=300 or delayed_reconcile and not order_still_open) and
                    'already canceled or matched' in reason.lower())
            if not missing_closed:return False
        pos=self.store.state['positions'].get(o['condition'],{})
        expected=pos.get('quantity',0) if pos.get('status') in ('open','settled') and pos.get('token')==o['token'] else 0.
        inventory=self.gateway.inventory(o['token'])
        redeemed=self.store.state.get('redemptions',{}).get(o['condition'],{}).get('status')=='done'
        if redeemed:
            # A zero post-redeem balance cannot prove an ambiguous BUY never
            # filled. Keep that ambiguity reserved; do not invent trade PnL.
            if missing_closed:return False
            expected=0.
        redemption_verified=False
        if missing_closed and inventory<=.010001 and expected>.010001:
            payout=self.api.settlement(o['condition'],o['token'])
            if payout is not None:
                redemption_verified=self.verify_external_redemption(pos,payout)
                if redemption_verified:expected=0.
        if abs(inventory-expected)>.010001:return False
        if missing_closed:
            payout=self.api.settlement(o['condition'],o['token'])
            # A resolved market plus zero inventory can mean a previously
            # confirmed position was redeemed. Keep that case open until the
            # wallet activity audit proves the redemption. An order with no
            # acknowledged submission, matched amount, accounted fill or local
            # position has no position to redeem: once the exact-order trade
            # query, open-order query, cancellation lookup and inventory all
            # agree twice, do not leave a phantom pending entry forever.
            possible_fill=(expected>.010001 or number(o.get('accounted',0))>.010001
                or number(o.get('exchange_matched',0))>.010001 or bool(o.get('fills')))
            if (payout is not None and inventory<=.010001 and not redemption_verified
                    and possible_fill):
                return False # Burned/redeemed inventory could conceal an execution.
        # Require two full inventory/trade checks, close together for an
        # expired sports DELAYED response and at the normal cadence otherwise.
        verify_interval=5 if delayed_reconcile and missing_closed else 60
        if not verified or now-verified<verify_interval:
            self.persist_order(o,recovery_verified_at=now);return False
        # A proven cancelled/unmatched order must not permanently blacklist the
        # token. A new attempt still goes through fresh targets and all guards.
        # Ambiguous "cancelled or matched" evidence keeps the no-retry latch.
        no_fill_proven=missing_closed and abs(inventory-expected)<=.010001 and not waiting
        retry_allowed=bool(o.get('cancel_ack')) or status in ('CANCELED','CANCELLED','EXPIRED','UNMATCHED') or no_fill_proven
        self.store.commit('LIVE_ENTRY_ABANDONED',dict(order_id=o['id'],condition=o['condition'],token=o['token'],retry_allowed=retry_allowed))
        self.log_limit_cancelled(o,o.get('cancel_reason') or status or 'cancellation reconciled')
        if redemption_verified and not self.active(o['condition']):
            if pos.get('status')=='open':
                self.store.commit('LIVE_SETTLE',dict(condition=o['condition'],payout=payout))
            self.store.commit('LIVE_REDEEM',dict(condition=o['condition'],status='done',external=True))
        return True

    def verify_external_redemption(self,pos,payout):
        """A burned balance alone is not evidence of cancellation or settlement.

        Require complete, wallet-scoped activity and an exact redemption of the
        tracked remainder. Unattributable redemptions remain unresolved.
        """
        from .sequence import fetch_activity
        from .identity import market_condition
        cid=market_condition(pos['condition'])
        history=fetch_activity(self.api,self.gateway.wallet,cid,time.time(),20)
        rows=[r for r in history if number(r['timestamp'])>=pos['opened_at']]
        redemptions=[r for r in rows if r['type']=='REDEEM' and str(r.get('token_id',''))==pos['token']]
        if len(redemptions)!=1:return False
        redemption=redemptions[0]
        if abs(number(redemption.get('size',0))-pos['quantity'])>1e-6:return False
        if abs(number(redemption.get('usdc_size',0))-pos['quantity']*payout)>.00001:return False
        # A later mutation, including one at the same second, needs a new audit.
        if any(r is not redemption and r['type'] in ('TRADE','SPLIT','MERGE','REDEEM')
               and not (r['type']=='REDEEM' and r.get('token_id')
                        and str(r['token_id'])!=pos['token'])
               and number(r['timestamp'])>=number(redemption['timestamp']) for r in rows):return False
        return True

    def audit_released_entries(self):
        # Keep checking released orders indefinitely, in bounded fair batches.
        # Trade IDs are journaled by LIVE_FILL, so replay/restarts are idempotent.
        now=time.time()
        due=sorted((o for o in self.store.state.get('live_orders',{}).values()
                    if o.get('recovered') and o.get('done') and o['side']=='BUY'
                    and now-o.get('late_checked_at',0)>=60),
                   key=lambda o:o.get('late_checked_at',0))[:3]
        for o in due:
            o=self.persist_order(o,late_checked_at=now)
            try:
                fills,waiting,failed=matched_fills(o,self.gateway.trades(o))
                for fill in fills:
                    if fill['key'] not in o.get('fills',[]):
                        self.account_ok=False
                        self.store.commit('LIVE_FILL',fill)
                        o=self.store.state['live_orders'][o['id']]
                if waiting:
                    self.persist_order(o,done=False,confirmation_pending=True,
                                       recovery_verified_at=None)
            except Exception as exc:
                self.execution_errors.append('LIVE late fill audit '+o['id']+': '+str(exc))

    def sync_order(self,o,first_submission=False):
        remote=None if first_submission else self.gateway.order(o['id'])
        if not first_submission and o['side']=='BUY' and time.time()-o['created_at']>=(300 if o.get('maker') else 15) and (
                remote is None or o.get('confirmation_pending') or
                (time.time()-o['created_at']>=300 and self.order_settling(o))):
            return self.recover_entry(o,remote)
        if remote is None:
            if not first_submission:
                return False  # Unknown submission: never resend, even with the same signature.
            if o.get('acknowledged'):
                raise ValueError('Acknowledged order missing: '+o['id'])
            # Same persisted signature/hash only. Never create a replacement on timeout.
            try:
                r=self.gateway.post(o)
            except Exception as exc:
                code=getattr(exc,'status_code',None)
                if code in (400,401,403,422) and 'duplicate' not in str(exc).lower():
                    self.reject_order(o,exc);return True
                raise
            if r.get('success') is False:
                reason=str(r.get('errorMsg') or r.get('error') or 'rejected')[:200]
                self.reject_order(o,reason);return True
            oid=r.get('orderID') or r.get('id')
            if oid and oid.lower()!=o['id'].lower():raise ValueError('Exchange order hash mismatch')
            if not oid:raise ValueError('Submission outcome unknown; keeping reservation')
            submitted_status=str(r.get('status','')).upper()
            self.persist_order(o,acknowledged=True,submission_status=submitted_status,
                               exchange_status=submitted_status)
            o=self.store.state['live_orders'][o['id']]
            if o.get('limit_fallback_of') and not o.get('market_fallback_logged'):
                self.store.commit('LIVE_MARKET_FALLBACK',dict(order_id=o['id'],
                    limit_order_id=o['limit_fallback_of']))
                o=self.store.state['live_orders'][o['id']]
            basket=self.store.state.get('event_orders',{}).get(o.get('event_id'),{})
            if basket and all(self.store.state['live_orders'].get(order_id,{}).get('acknowledged')
                              for order_id in basket.get('order_ids',[])):
                event_key=str(basket.get('event_key') or '')
                if event_key in self.store.state.get('deferred_cash_entries',{}):
                    self.store.commit('LIVE_CASH_DEFERRED_CLEAR',dict(eventKey=event_key,
                        reason='all basket orders acknowledged'))
            if o.get('maker') and o.get('side')=='BUY' and not o.get('limit_logged'):
                self.store.commit('LIVE_LIMIT_PLACED',dict(order_id=o['id']))
                runtime=getattr(self,'runtime',None)
                if runtime:runtime.info('LIMIT ORDER CREATED | %s | %.2f tokens @ %.3f | %s',
                    o['id'][-10:],o['quantity'],o['price'],o.get('row',{}).get('title') or o['condition'])
            return False
        fills,waiting,failed=matched_fills(o,self.gateway.trades(dict(o,associate_trades=remote.get('associate_trades',[]))))
        for f in fills:
            if f['key'] not in o.get('fills',[]):
                self.store.commit('LIVE_FILL',f)
                o=self.store.state['live_orders'][o['id']]
        matched=number(remote['size_matched'])
        if matched>o.get('accounted',0)+failed+1e-6 or waiting:
            diagnostic=dict(exchange_status=str(remote.get('status','')),exchange_matched=matched,
                            confirmation_pending=bool(waiting),unaccounted_matched=max(0.,matched-o.get('accounted',0)-failed))
            if any(o.get(k)!=v for k,v in diagnostic.items()):
                self.persist_order(o,**diagnostic)
            return False
        status=str(remote.get('status','')).upper()
        terminal=status in ('CANCELED','CANCELLED','MATCHED','FILLED','EXPIRED','UNMATCHED')
        if terminal:
            self.persist_order(o,done=True,exchange_status=status)
            if status in ('CANCELED','CANCELLED','EXPIRED','UNMATCHED'):
                self.log_limit_cancelled(o,o.get('cancel_reason') or status.lower())
            return True
        # Keep the current CLOB state, not just the initial POST response
        # (which may have said DELAYED during sports-market matching).
        if o.get('exchange_status')!=status:
            o=self.persist_order(o,exchange_status=status)
        if o.get('cancel_requested'):
            r=self.gateway.cancel(o['id'])
            cancelled=r.get('canceled',r.get('cancelled',[]))
            if o['id'] in cancelled:
                # Next poll fetches fills again after cancellation (fill/cancel race).
                self.persist_order(o,cancel_ack=True)
            return False
        if o.get('cancel_ack'):
            raise ValueError('Cancellation acknowledged but order still open')
        return False

    def cancel(self,cid,reason=None):
        for o in self.active(cid):
            updates=dict(cancel_requested=True)
            if reason:updates['cancel_reason']=str(reason)[:160]
            self.persist_order(o,**updates)
            self.sync_order(self.store.state['live_orders'][o['id']])
        return not self.active(cid)

    def stop_market_fallback(self,cid,p,reason,*,reason_code='event_unavailable',
                             reason_text='рынок временно недоступен',notify=True):
        """Permanently stop a terminal/expired fallback and latch this token off."""
        if self.active(cid) and not self.cancel(cid,reason='market fallback stopped: '+str(reason)[:120]):
            return False
        row=p.get('row',p) or {}
        token=str(p.get('token') or row.get('token') or row.get('asset') or '')
        event_key=row.get('event_key') or p.get('event_key') or cid
        title=row.get('title') or row.get('market_title') or str(event_key)
        self.store.commit('LIVE_ENTRY_STOPPED',dict(condition=cid,token=token,
            event_key=event_key,reason=str(reason)[:240]))
        runtime=getattr(self,'runtime',None)
        if runtime:runtime.info('MARKET BUY AFTER LIMIT stopped | %s | %s',reason,event_key)
        if notify and token:
            from .i18n import localize
            localized=localize(reason_text)
            self.store.record_skipped_buy(event_key,row,reason_code,localized)
            self.store.commit('ENTRY_WAIT',dict(event_key=str(event_key),reason=reason_code,
                market_title=title,market_slug=row.get('slug'),skip_reason=localized,
                condition=cid,token=token,sources=row.get('sources') or p.get('sources',[]),
                text=f'SKIP {title} reason: {localized}'))
        return True

    def defer_market_fallback(self,cid,p,reason):
        """Retry transient quote/transport failures briefly, then abandon safely."""
        previous=self.pending().get(cid,p);now=time.time()
        started=previous.get('market_fallback_started_at')
        if started is None:
            # Legacy pending records predate the retry window. Their original
            # deadline is the safest available fallback start time.
            try:started=min(now,float(previous.get('deadline') or now))
            except (TypeError,ValueError):started=now
        if now-float(started)>=MARKET_FALLBACK_MAX_WAIT_SECONDS:
            retry_reason=str(reason)
            message=('временная ошибка соединения' if any(x in retry_reason.lower()
                for x in ('requestexception','proxyerror','connection','timeout','network'))
                else 'рынок временно недоступен')
            self.stop_market_fallback(cid,previous,
                f'fallback retry window expired after {MARKET_FALLBACK_MAX_WAIT_SECONDS}s; last error: {retry_reason}',
                reason_code='event_unavailable',reason_text=message)
            return False
        retry_count=int(previous.get('market_retry_count',0))+1
        delay=min(30,5*(2**min(retry_count-1,3)))
        already_reported=previous.get('market_retry_error')==reason
        current=dict(previous,market_fallback=True,market_fallback_started_at=float(started),
                     market_retry_count=retry_count,market_retry_at=now+delay,
                     market_retry_error=str(reason)[:240])
        self.store.commit('PENDING',current)
        if not already_reported:
            runtime=getattr(self,'runtime',None)
            if runtime:runtime.info('MARKET BUY AFTER LIMIT retry in %ss | %s | %s',delay,reason,cid)
        return True

    def execute(self,kind,data):
        with self._trade_gate:
            if self._control_paused:return
            previous=self.busy;self.busy=True
            try:return self._execute(kind,data)
            finally:self.busy=previous

    def _execute(self,kind,data):
        guard=self.c.get('_license_guard')
        if guard:guard.assert_trade_allowed()
        cid=data.get('condition')
        if kind in ('BUY','ADD_BUY','SELL','PARTIAL_SELL','PENDING'):
            row=self.store.state['positions'].get(cid,data.get('row',data))
            from .market_event import matches_parent_event
            if matches_parent_event(row.get('event_key'),self.c.get('hold_until_resolution_events',[])):return
        if kind=='ADD_BUY':
            if self.active(cid) or cid in self.pending():return
            pos=self.store.state['positions'][cid]
            if pos['status']!='open' or pos['token']!=data['token']:return
            if not self.entry_row_allowed(pos):return
            try:self.account()
            except Exception as exc:
                self.account_ok=False
                self.execution_errors.append('LIVE account snapshot: '+str(exc)[:240])
                telemetry=getattr(self,'telemetry',None)
                if telemetry:telemetry.publish(snapshot_error='Exchange account snapshot failed: '+str(exc)[:180])
            if not self.account_ok:return
            actual=self.gateway.inventory(pos['token'])
            if abs(actual-pos['quantity'])>1e-8:
                actual=self.current_inventory(pos['token'])
                if not self.sync_position_inventory(pos,actual,'BUY ADD'):return
                pos=self.store.state['positions'][cid]
            book=self.api.book(pos['token']);asks=levels(book,'asks')
            if not asks:return
            ceiling=buy_spread_ceiling(book,self.c)
            if ceiling is None:return
            tick=float(book.get('tick_size','.01'))
            if asks[0][0]>ceiling:return
            price=down(min(ceiling,asks[0][0]+self.c.get('live_max_slippage',.02)),tick)
            target=data.get('target_quantity')
            if target is None:
                ratio=pos.get('copy_ratio')
                sizes=data.get('source_add_sizes',{})
                if ratio is None:
                    from .trader_scale import configured_multiplier
                    leader=self.c.get('assigned_trader',{}).get('name')
                    ratio=configured_multiplier(self,leader) if leader else None
                if ratio is None or not sizes:
                    self.ratio_wait(cid)
                    return
                from .copy import logical_position_quantity
                target=max(0.,float(ratio)*sum(float(v) for v in sizes.values())-
                           logical_position_quantity(self.store.state,pos))
            if target<=0:return
            target=minimum_add_quantity(target,book,asks[0][0])
            quote=market_buy_quote if target<float(book.get('min_order_size',5)) else exact_buy_quote
            price,qty=quote(target,asks[0][0],price,tick,rate=pos['rate'],exponent=pos['exponent'],asks=asks,min_quantity=target)
            if qty+1e-8<target:raise ValueError('Exchange rounding reduced the configured copy target')
            source_target=data.get('source_target_quantity',pos['quantity']+float(data.get('target_quantity') or target))
            prior_excess=accepted_buy_excess(self.store.state,pos)
            total_excess=max(0.,pos['quantity']+qty-source_target)
            excess=max(0.,total_excess-prior_excess)
            row=dict(pos,target_quantity=source_target+total_excess,
                     source_target_quantity=source_target,
                     minimum_buy_excess=excess,
                     minimum_order_applied=data.get('minimum_order_applied',False))
            required=qty*(price+fee_per_share(min(price,.5),pos['rate'],pos['exponent']))+.01
            available=self.available_cash()
            if available+1e-8<required:
                self.cash_wait(cid,available,required,pos.get('copy_ratio'), 'single-position add deferred')
                return
            self.submit(cid,pos['token'],'BUY',price,qty,False,row,exact_quantity=qty>=float(book.get('min_order_size',5)),source_add_sizes=data['source_add_sizes'])
            return
        if kind in ('BUY','PENDING') and cid in self.store.state.get('entry_no_retry',{}):return
        if kind=='PENDING':
            if cid in self.pending():return
            if not self.account_ok:return
            if data['token'] in self.foreign_tokens or self.gateway.inventory(data['token'])>.05:
                raise ValueError('Token already held outside this strategy; entry skipped')
            p=dict(data,total_budget=data['budget'],spent=0.)
            self.store.commit('PENDING',p)
            self.place_buy(p,maker=True)
        elif kind=='BUY':
            p=dict(condition=cid,token=data['token'],row=data,sources=data['sources'],budget=data.get('entry_budget',0.),
                   total_budget=data.get('entry_budget',0.),spent=0.,created_at=time.time(),deadline=time.time())
            if data['token'] in self.foreign_tokens or self.gateway.inventory(data['token'])>.05:
                raise ValueError('Token already held outside this strategy; entry skipped')
            self.store.commit('PENDING',p);self.place_buy(p,maker=False)
        elif kind=='CANCEL_PENDING':
            if self.cancel(cid,reason=data.get('reason') or 'pending entry cancelled'):self.store.commit(kind,data)
        elif kind in ('SELL','PARTIAL_SELL'):
            if getattr(self,'merger',None) and self.merger.busy(cid):return
            if self.active(cid):
                self.cancel(cid);return
            if cid in self.pending():self.store.commit('CANCEL_PENDING',dict(condition=cid))
            pos=self.store.state['positions'][cid]
            actual=self.current_inventory(pos['token'])
            if not self.sync_position_inventory(pos,actual,'SELL'):return
            pos=self.store.state['positions'][cid]
            if pos.get('status')!='open':return
            desired=data.get('quantity',pos['quantity'])
            from .reconcile import active_event_orders
            if (data.get('rebalance') and not data.get('direct_source_sell')
                    and active_event_orders(self.store.state,pos.get('event_key'))):return
            if data.get('rebalance'):
                # The caller has a target from either a complete owner snapshot
                # or a confirmed SELL transaction. Re-fetching the event here
                # delays execution and can reject a source that just exited.
                source_target=data.get('source_target')
                if source_target is None:
                    getattr(self,'error_logger',lambda _:None)(
                        f'SOURCE EXIT WAIT | {pos.get("title") or cid} | reason: source target missing')
                    return
                from .reconcile import quantity_delta
                desired=min(desired,quantity_delta(max(0.,float(source_target)),pos['quantity'],
                    accepted_buy_excess(self.store.state,pos)).sell)
                data=dict(data,source_target=max(0.,float(source_target)))
            desired=min(desired,pos['quantity'])
            qty=down(min(desired,pos['quantity']),.01)
            clear_inventory_wait(self.store,cid)
            available=self.gateway.balance(pos['token'])
            if available+1e-6<qty and hasattr(self.gateway,'refresh_token'):
                self.gateway.refresh_token(pos['token'])
                available=self.gateway.balance(pos['token'])
            payout=self.api.settlement(cid,pos['token'])
            if payout is not None:
                self.execute('SETTLE',dict(condition=cid,payout=payout));return
            if data.get('reason')=='event combination incomplete; unwind':
                # The event basket must be unwound even when CLOB serves an
                # aged book snapshot. event_book permits this live-only path;
                # the submitted FAK order and configured slippage floor still
                # determine whether the exchange can execute at current bids.
                book=self.event_book(pos['token'],pos.get('event_key'))
            else:
                book=self.api.book(pos['token'])
            bids=levels(book,'bids')
            if not bids:return
            if data['reason'].startswith('bid>=99.5c'):
                tick=Decimal(str(self.gateway.client.get_tick_size(pos['token'])))
                floor=float((Decimal('.995')/tick).to_integral_value(rounding=ROUND_CEILING)*tick)
                if floor>=1:return  # No valid sell limit at the required minimum.
            else:
                floor=.99 if data['reason'].startswith('bid>=99c') else max(float(book.get('tick_size','.01')),bids[0][0]-self.c.get('live_max_slippage',.02))
            if data.get('rebalance'):
                from .copy import material_rebalance
                if qty<.01-1e-8:return
                tick=float(book.get('tick_size','.01'))
                # A 2-cent allowance must not turn a 1.5-cent quote into a 0.1-cent sale.
                lower=bids[0][0]-min(self.c.get('live_max_slippage',.02),bids[0][0]*.1)
                step=Decimal(str(tick))
                floor=max(tick,float((Decimal(str(lower))/step).to_integral_value(rounding=ROUND_CEILING)*step))
            if data.get('rebalance'):
                qty=sell_quantity(qty,pos['quantity'])
            else:qty=down(minimum_sale_quantity(qty,pos['quantity'],book),.01)
            # The fresh exchange inventory is authoritative. If the book's
            # minimum-size adjustment exceeded it, cap the order at the real
            # available balance rather than waiting or overselling.
            if qty>available:qty=down(available,.01)
            if qty<.01:return
            sale={k:data[k] for k in ('reason','rotation_token','rotation_sources','rebalance','source_target',
                                      'source_name','source_remaining','direct_source_sell') if k in data}
            sale['close_all']=kind=='SELL'
            self.submit(cid,pos['token'],'SELL',floor,qty,False,pos,sale=sale)
        elif kind=='SETTLE':
            if not self.cancel(cid):return
            if cid in self.pending():self.store.commit('CANCEL_PENDING',dict(condition=cid))
            self.store.commit('LIVE_SETTLE',data)
        else:self.store.commit(kind,data)

    def submit(self,cid,token,side,price,qty,maker,row,*,exact_quantity=False,**extra):
        row=dict(row,source_wallets={n:dict(self.traders)[n] for n in row.get('sources',[])})
        market=self.api.market_fresh(cid)
        position_id=protocol_v2_position_id(market,token)
        o=self.gateway.prepare(token,side,price,qty,maker,
                               exact_quantity=exact_quantity,position_id=position_id)
        o.update(condition=cid,row=copy.deepcopy(row),created_at=time.time(),accounted=0.,fills=[],**extra)
        self.store.commit('LIVE_ORDER',o) # durable before the first network mutation
        self.sync_order(o,first_submission=True)

    def expire_deferred_cash_entry(self,event_key):
        """Allow one silent source, market, and balance recheck after 120s."""
        key=str(event_key or '')
        deferred=self.store.state.get('deferred_cash_entries',{}).get(key)
        if not deferred:return False
        if deferred.get('cashRetryAttempted'):return False
        first=number(deferred.get('firstDeferredAt') or deferred.get('updatedAt'))
        if first<=0 or time.time()-first<CASH_RETRY_WINDOW_SECONDS:return True
        # Keep the source signal eligible. The next normal preflight will buy
        # if the whole basket is now affordable, or silently stop if it is not.
        self.store.commit('LIVE_CASH_DEFERRED',dict(eventKey=key,cashRetryAttempted=True,
            cashRetryAt=time.time()))
        return False

    def cash_wait(self,key,available,required,ratio=None,context='basket purchase deferred'):
        from .i18n import localize,entry_wait_detail
        ratio_text='unknown' if ratio is None else f'{float(ratio):.8g}'
        detail=f'ratio={ratio_text} available=${available:.2f} required=${required:.2f}'
        pos=self.store.state.get('positions',{}).get(key) or {}
        self.store.record_skipped_buy(pos.get('event_key') or key,dict(condition=key,
            token=pos.get('token'),title=pos.get('title') or key,
            outcome=pos.get('outcome'),price=pos.get('avg_price'),
            target_quantity=pos.get('quantity')),'insufficient_balance',
            entry_wait_detail('insufficient_balance',ratio=ratio_text,cash=f'{available:.2f}',required=f'{required:.2f}'),
            available_cash=available,required_cash=required)
        cash_details=self.cash_reservation_details()
        getattr(self,'error_logger',lambda _:None)(
            f'ENTRY WAIT | {key} | insufficient cash; ratio unchanged; {context} | {detail} | '+
            json.dumps(cash_details,sort_keys=True,separators=(',',':'),default=str))
        reason=f'cash_wait:{available:.2f}:{required:.2f}'
        self.store.commit('ENTRY_WAIT',dict(event_key=str(key),reason=reason,
            market_title=pos.get('title') or str(key),market_slug=pos.get('slug'),
            skip_reason=localize('недостаточно свободного баланса'),
            sources=pos.get('sources') or ([pos['event_source']] if pos.get('event_source') else []),
            condition=pos.get('condition') or str(key),token=pos.get('token'),
            text=localize('недостаточно свободного баланса')))

    def ratio_wait(self,key):
        from .i18n import localize
        pos=self.store.state.get('positions',{}).get(key) or {}
        getattr(self,'error_logger',lambda _:None)(
            f'ENTRY WAIT | {key} | copy ratio unavailable; refusing to infer a target quantity')
        self.store.commit('ENTRY_WAIT',dict(event_key=str(key),reason='copy_ratio_unavailable',
            market_title=pos.get('title') or str(key),market_slug=pos.get('slug'),
            skip_reason=localize('не определён коэффициент копирования'),
            sources=pos.get('sources') or ([pos['event_source']] if pos.get('event_source') else []),
            condition=pos.get('condition') or str(key),token=pos.get('token'),
            text=localize('не определён коэффициент копирования')))

    def place_buy(self,p,maker):
        if not self.entry_row_allowed(p.get('row',p)):return
        if self.active(p['condition']):return
        gate=self.c.get('_fresh_entries');event=p.get('row',p).get('event_key')
        if gate and not self.active_event({'event_key':event}):
            if not any(gate.recheck(self.api,dict(self.traders).get(n),event) for n in p.get('sources',[])):return
        if eligible_market(self.api.market_fresh(p['condition']),time.time(),self.event_config(event)):return
        self.account()
        # Existing pending owns its reservation; other pending and rotation cash remain reserved.
        cash=self.available_cash(exclude=p['condition'])
        book=self.api.book(p['token']);asks=levels(book,'asks')
        if not asks:return
        row=p['row']
        pos=self.store.state['positions'].get(p['condition'])
        expected=pos['quantity'] if pos and pos['status']=='open' and pos['token']==p['token'] else 0.
        actual=self.gateway.inventory(p['token'])
        if pos and pos.get('status')=='open' and pos.get('token')==p['token'] and abs(actual-expected)>1e-8:
            actual=self.current_inventory(p['token'])
            if not self.sync_position_inventory(pos,actual,'BUY'):return
            expected=pos['quantity']
        elif abs(actual-expected)>1e-8:
            wait=InventoryWait(p['token'],expected,actual,'BUY',p['condition'])
            record_inventory_wait(self.store,row.get('event_key'),p['condition'],wait)
            return
        clear_inventory_wait(self.store,p['condition'])
        tick=float(book.get('tick_size','.01'))
        spread_ceiling=buy_spread_ceiling(book,self.c)
        if spread_ceiling is None:return
        ceiling=spread_ceiling
        if asks[0][0]>ceiling:return
        if maker:
            offset=self.c.get('limit_entry_price_offset_cents',2)/100
            price=down(min(ceiling,asks[0][0]-offset,p.get('limit',asks[0][0]-offset)),tick)
        else:
            price=down(min(ceiling,asks[0][0]+self.c.get('live_max_slippage',.02)),tick)
        if price<=0:return
        target=row.get('target_quantity')
        if target is None:
            ratio=row.get('copy_ratio')
            if ratio is None:
                from .trader_scale import configured_multiplier
                leader=self.c.get('assigned_trader',{}).get('name')
                ratio=configured_multiplier(self,leader) if leader else None
            sizes=row.get('source_sizes',{})
            if ratio is None or not sizes:
                self.ratio_wait(p['condition'])
                return
            target=float(ratio)*sum(float(v) for v in sizes.values())
        else:
            # A maker order may already have partial confirmed fills. The
            # timeout/price-move market remainder must preserve the original
            # ratio and buy only the still-missing shares.
            target=max(0.,float(target)-expected)
        if target<=1e-8:return
        source_target=row.get('source_target_quantity',target+expected)
        minimum=minimum_add_quantity(target,book,asks[0][0])
        target=minimum
        row=dict(row,target_quantity=target,source_target_quantity=source_target,
                 minimum_buy_excess=max(0.,expected+target-source_target))
        if maker:
            qty=max(target,float(book.get('min_order_size',5)))
            qty=math.ceil((qty-1e-10)*100)/100
            required=qty*price+.01
        else:
            quote=market_buy_quote if target<float(book.get('min_order_size',5)) else exact_buy_quote
            price,qty=quote(target,asks[0][0],price,tick,rate=row['rate'],exponent=row['exponent'],asks=asks,min_quantity=target)
            if qty+1e-8<target:raise ValueError('Exchange rounding reduced the configured copy target')
            required=qty*(price+fee_per_share(min(price,.5),row['rate'],row['exponent']))+.01
        prior_excess=accepted_buy_excess(self.store.state,pos) if expected and pos else 0.
        row=dict(row,target_quantity=qty,source_target_quantity=source_target,
                 minimum_buy_excess=max(0.,expected+qty-source_target-prior_excess))
        if not buy_minimum_met(qty,book,price):
            self.cash_wait(p['condition'],cash,required,row.get('copy_ratio'),'required order minimum is not executable')
            return
        if cash+1e-8<required:
            if p.get('budget',0)+1e-8<required:
                p=dict(p,budget=required,total_budget=max(required,p.get('total_budget',0)))
                self.store.commit('PENDING',p)
            self.cash_wait(p['condition'],cash,required,row.get('copy_ratio'))
            return
        if not maker:
            current=self.pending().get(p['condition'])
            if current:self.store.commit('PENDING',dict(current,market_attempted=True))
        self.submit(p['condition'],p['token'],'BUY',price,qty,maker,row,
                    exact_quantity=not maker and qty>=float(book.get('min_order_size',5)),
                    limit_fallback_of=(p.get('limit_fallback_of') if not maker else None))

    def entry_sources(self,groups):
        self.groups=copy.deepcopy(groups);self.groups_at=time.time()

    def process_pending(self,groups,counts,errors):
        self.entry_sources(groups)
        self.tick(force=True)

    def expire_pending(self,counts,reason):
        # Missing complete source data never authorizes a new market buy.
        self.groups_at=0
        self.tick(force=True)

    def refresh_entry_candidates(self):
        """Bounded quote refresh, independent of cash and event capacity."""
        rows=self.store.state.get('entry_candidates',[])
        for old in sorted(list(rows),key=lambda r:r.get('checked_at',0))[:3]:
            if time.time()-old.get('checked_at',0)<20:continue
            cid=old['condition'];at=self.groups_at;ps=self.groups.get(cid,[])
            fast_at,fast_ps=getattr(self,'fast_source_groups',{}).get(cid,(0,[]))
            if fast_at>at:at,ps=fast_at,fast_ps
            if time.time()-at>180 or self.active_event(old):
                rows.remove(old);continue
            try:
                market=self.api.market_fresh(cid);book=self.event_book(old['token'])
                config=self.c
                if old.get('target_quantity') is not None:
                    config=dict(self.c,_entry_quantity=old['target_quantity'])
                row,reason=candidate(market,ps,book,config,time.time()) if ps else (None,'source_missing')
                if row:
                    if old.get('signal_feed'):row['signal_feed']=True
                    rows[rows.index(old)]=row
                else:rows.remove(old)
            except Exception:
                # Expiration hides unverified quotes; do not extend their age.
                if time.time()-old.get('checked_at',0)>60:rows.remove(old)

    def tick(self,force=False):
        if self.busy or (not force and time.time()-self.last_tick<5):return
        self.busy=True;self.last_tick=time.time()
        try:
            if self._control_paused:
                # STOP keeps reconciliation alive, but does not scan sources or
                # create fresh orders. Cancel real orders and discard only
                # locally prepared, never-submitted event intents.
                for order in list(self.active()):
                    try:
                        if order.get('event_unsubmitted'):
                            self.persist_order(order,done=True,event_unsubmitted=False)
                            if order['condition'] in self.pending():
                                self.store.commit('CANCEL_PENDING',dict(condition=order['condition'],
                                    reason='instance stopped'))
                            continue
                        self.persist_order(order,cancel_requested=True,
                            cancel_reason='server STOP command')
                        self.sync_order(self.store.state['live_orders'][order['id']])
                    except Exception as exc:
                        self.execution_errors.append('LIVE stop reconcile: '+str(exc)[:180])
                try:self.account()
                except Exception as exc:
                    self.account_ok=False
                    self.execution_errors.append('LIVE stop account: '+str(exc)[:180])
                self.store.save()
                return
            # The license heartbeat can deliver a revised source assignment.
            # Apply it before any fresh-signal checks in this trading cycle.
            self.refresh_assigned_traders()
            # Heartbeat the assigned source claim on every trading tick so
            # another local bot cannot treat an idle copier as stale.
            self.refresh_copy_source_registry()
            # Reconcile submitted orders before signal processing can start slow preflight reads.
            self.recover_legacy_event_attempts()
            for o in list(self.active()):
                try:
                    if o.get('side')=='BUY' and not o.get('event_unsubmitted') and not self.entry_row_allowed(o['row']):
                        self.persist_order(o,cancel_requested=True)
                        o=self.store.state['live_orders'][o['id']]
                    if o.get('event_unsubmitted'):
                        self.submit_event_order(o)
                        continue
                    if o.get('source_add_sizes') and time.time()-o['created_at']>=60:
                        self.persist_order(o,cancel_requested=True)
                        o=self.store.state['live_orders'][o['id']]
                    self.sync_order(o)
                except InventoryWait as exc:
                    pos=self.store.state.get('positions',{}).get(exc.condition,{})
                    record_inventory_wait(self.store,pos.get('event_key'),exc.condition,exc)
                except Exception as exc:
                    self.execution_errors.append('LIVE reconcile '+o['id']+': '+str(exc))
                    self.account_ok=False
            self.audit_released_entries()
            self.manage_events()
            if getattr(self,'source_watch',None):self.source_watch.service()
            try:self.sync_manual_sales()
            except Exception as exc:self.execution_errors.append('LIVE manual sales: '+str(exc))
            try:self.close_manual_events()
            except Exception as exc:self.execution_errors.append('LIVE manual event exit: '+str(exc))
            if getattr(self,'merger',None):
                try:self.merger.poll()
                except Exception as exc:self.execution_errors.append('LIVE merge: '+str(exc)[:240])
            if getattr(self,'redeemer',None):
                try:
                    if self.redeemer.tick():self.gateway.refresh_collateral()
                except Exception as exc:self.execution_errors.append('LIVE redeem: '+str(exc))
            # Refresh a bounded batch during long source scans, not only at cycle start.
            due=mark_refresh_batch(self.store.opened(),time.time())
            if due:
                for p in due:p['live_refresh_attempt']=time.time()
                self.refresh_positions(due,collections.Counter(),self.execution_errors)
            self.account()
            self.refresh_entry_candidates()
            if getattr(self,'activity_watch',None):self.activity_watch.service()
            if getattr(self,'signal_watch',None):self.signal_watch.service()
            deadline_sources=None
            for cid,p in list(self.pending().items()):
                try:
                    active=self.active(cid)
                    pending_row=p.get('row',p) or {}
                    position=self.store.state.get('positions',{}).get(cid,{})
                    target=number(pending_row.get('source_target_quantity',
                        pending_row.get('target_quantity',0)))
                    if (target>0 and position.get('status')=='open'
                            and str(position.get('token') or '')==str(p.get('token') or '')):
                        from .copy import logical_position_quantity
                        if logical_position_quantity(self.store.state,position)>=target-.010001:
                            # The limit fill can be confirmed after a CLOB
                            # timeout, while the reservation still contains a
                            # few cents of unused budget. The source target is
                            # already fully held; never start a market fallback
                            # or report that the market is unavailable.
                            if active and not self.cancel(cid,reason='copy target already filled'):
                                continue
                            self.store.commit('CANCEL_PENDING',dict(
                                condition=cid,reason='copy target already filled'))
                            continue
                    fallback_already_started=bool(p.get('market_fallback') or p.get('market_attempted'))
                    if fallback_already_started and number(p.get('budget',0))<=0:
                        self.stop_market_fallback(cid,p,'no remaining buy budget',notify=False)
                        continue
                    if fallback_already_started and any(not order.get('maker') for order in active):
                        # A market order is already submitted; reconcile it before
                        # deciding whether the fallback can be stopped.
                        continue
                    gate=self.c.get('_fresh_entries');event=p.get('row',p).get('event_key')
                    if gate and not self.active_event({'event_key':event}):
                        if not any(gate.allowed(dict(self.traders).get(n),event) for n in p.get('sources',[])):
                            if self.cancel(cid):self.store.commit('CANCEL_PENDING',dict(condition=cid,reason='initial event entry not verified or expired'))
                            continue
                    rejected_orders=[o for o in self.store.state.get('live_orders',{}).values()
                        if o.get('rejected') and not self.retryable_cross(o) and o['condition']==cid
                        and o['created_at']>=p['created_at']]
                    rejected=bool(rejected_orders)
                    if rejected and not active:
                        latest_rejection=max(rejected_orders,key=lambda o:o.get('created_at',0))
                        rejection_text=str(latest_rejection.get('error') or '').lower()
                        insufficient_funds=any(term in rejection_text for term in (
                            'not enough balance','insufficient balance','balance is not enough',
                            'not enough allowance','allowance is insufficient'))
                        if p.get('market_fallback') and insufficient_funds:
                            # A definitive CLOB balance rejection is not a
                            # failed source signal. Keep the durable market
                            # fallback intent and retry after account collateral
                            # has had time to refresh; never recreate the maker.
                            rejection_id=latest_rejection.get('id')
                            if p.get('market_rejection_waiting_order')==rejection_id:
                                if time.time()<number(p.get('market_retry_at',0)):
                                    continue
                                # The wait elapsed; allow one fresh market
                                # attempt using the current account balance.
                                p=dict(p,market_rejection_waiting_order=None)
                                self.store.commit('PENDING',p)
                            else:
                                p=dict(p,market_retry_at=time.time()+15,
                                       market_rejection_waiting_order=rejection_id,
                                       market_retry_error='insufficient exchange balance')
                                self.store.commit('PENDING',p)
                                continue
                        else:
                            self.store.commit('CANCEL_PENDING',dict(condition=cid,retry_after=time.time()+300))
                            continue
                    # Legacy pendings with a disabled limit timeout are moved
                    # to a market entry once the source is freshly confirmed.
                    expired=(time.time()>=p['deadline'] or
                             self.c.get('limit_entry_seconds',0)<=0)
                    ps=self.groups.get(cid,[])
                    source_at=self.groups_at
                    fast_at,fast_ps=getattr(self,'fast_source_groups',{}).get(cid,(0,[]))
                    if fast_at>source_at:ps=fast_ps;source_at=fast_at
                    sources_fresh=time.time()-source_at<180
                    valid=bool(sources_fresh and ps and str(ps[0]['asset'])==p['token'])
                    if valid and p.get('rotation'):
                        original=self.store.state['positions'][cid].get('rotation_sources',[])
                        valid=any(x.get('source') in original for x in ps)
                    book=self.event_book(p['token'])
                    asks=levels(book,'asks')
                    if not asks:
                        if fallback_already_started or expired:
                            self.stop_market_fallback(cid,p,'no seller asks in the order book',
                                reason_code='event_empty_book',reason_text='нет предложений в книге ордеров')
                        continue
                    trigger_price=p.get('market_trigger_price')
                    price_triggered=(trigger_price is not None and
                        asks[0][0]+1e-9>=float(trigger_price))
                    market_fallback=bool(p.get('market_fallback') or p.get('market_attempted')
                                         or expired or price_triggered)
                    # A slow source scan is not evidence of an exit. Keep the
                    # limit order, but only cross after a fresh source recheck.
                    if not market_fallback and not sources_fresh and not p.get('market_attempted'):
                        continue
                    if market_fallback and any(not order.get('maker') for order in active):
                        # A market fallback is already working; leave it alone
                        # until exchange reconciliation confirms its outcome.
                        continue
                    if market_fallback or not valid or p.get('market_attempted'):
                        limit_candidates=[o for o in self.store.state.get('live_orders',{}).values()
                            if o.get('condition')==cid and o.get('token')==p['token']
                            and o.get('side')=='BUY' and o.get('maker') and o.get('limit_logged')
                            and o.get('created_at',0)>=p.get('created_at',0)
                            and not o.get('market_fallback_order_id')]
                        prior_limit=max(limit_candidates,key=lambda o:o.get('created_at',0),default=None)
                        if market_fallback and not p.get('market_fallback'):
                            fallback_reason=('price trigger' if price_triggered else
                                             'limit timeout' if expired else 'market fallback')
                            p=dict(p,market_fallback=True,
                                   market_fallback_started_at=time.time(),
                                   market_fallback_reason=fallback_reason,
                                   limit_fallback_of=prior_limit.get('id') if prior_limit else None)
                            self.store.commit('PENDING',p)
                        if market_fallback:
                            cancel_reason=('price trigger' if price_triggered else
                                'limit timeout' if expired else
                                p.get('market_fallback_reason') or 'market fallback')
                        else:
                            cancel_reason='source no longer verified' if not valid else 'market retry requested'
                        if not self.cancel(cid,reason=cancel_reason):continue
                        p=self.pending().get(cid,p)
                        if market_fallback and p['budget']>0:
                            if p.get('market_retry_at',0)>time.time():continue
                            # Recheck the complete watchlist before crossing the
                            # spread, including traders who could hold the other side.
                            if deadline_sources is None:
                                deadline_sources={}
                                self.groups_at=0
                                fresh=[(name,self.source_positions(name,w)) for name,w in self.traders
                                       if w not in self.store.state.get('excluded_sources',{})]
                                groups,_=self.entry_groups(self.filter_sources(fresh,collections.Counter()))
                                deadline_sources=self.stable_entry_groups(groups,collections.Counter())
                                self.entry_sources(deadline_sources)
                            ps=deadline_sources.get(cid,[])
                            valid=bool(ps and str(ps[0]['asset'])==p['token'])
                            if valid and p.get('rotation'):
                                original=self.store.state['positions'][cid].get('rotation_sources',[])
                                valid=any(x.get('source') in original for x in ps)
                            if not valid:
                                self.store.commit('CANCEL_PENDING',dict(condition=cid,
                                    reason='deadline source recheck: exited, conflicting or unconfirmed',
                                    retry_after=time.time()+300))
                                continue
                            pending_row=p.get('row',p)
                            event_key=pending_row.get('event_key')
                            saved_scale=(pending_row.get('event_scale_record') or
                                self.store.state.get('event_scales',{}).get(event_key)) if event_key else None
                            m=self.api.market_fresh(cid)
                            market_reason=eligible_market(m,time.time(),self.event_config(event_key))
                            if market_reason:
                                code='event_unavailable'
                                text='рынок временно недоступен'
                                self.stop_market_fallback(cid,p,market_reason,
                                    reason_code=('event_market_filter_disabled' if market_reason=='market_filter_disabled' else code),
                                    reason_text=text,notify=market_reason!='market_filter_disabled')
                                continue
                            if saved_scale:
                                # Event limit orders are owned by one source for
                                # the event. Rebuild the target from that same
                                # leader's fresh snapshot instead of aggregating
                                # every configured trader in the market.
                                refreshed=self.refresh_event_targets(event_key,[pending_row])
                                source_rows=getattr(self,'_basket_source_snapshot',('', '', 0, []))[3]
                                leader=saved_scale.get('source')
                                source_rows=[dict(x,source=leader) for x in source_rows
                                    if x.get('conditionId')==cid and str(x.get('asset'))==p['token']]
                                # refresh_event_targets writes the fresh source
                                # target to event_intents. event_source_targets
                                # is the basket composition cache and may not
                                # contain this single pending leg yet.
                                intent=self.store.state.get('event_intents',{}).get(cid,{})
                                intent_matches=(intent.get('event_key')==event_key and
                                    str(intent.get('token') or '')==p['token'] and
                                    intent.get('source')==leader)
                                desired=number(intent['target_quantity']) if intent_matches and intent.get('target_quantity') is not None else 0.
                                if refreshed is None:
                                    self.defer_market_fallback(cid,p,'source target refresh unavailable')
                                    continue
                                if not source_rows:
                                    self.store.commit('CANCEL_PENDING',dict(condition=cid,
                                        reason='source position no longer open'))
                                    continue
                                if not intent_matches or desired<=0:
                                    self.store.commit('CANCEL_PENDING',dict(condition=cid,
                                        reason='copy target already satisfied'))
                                    continue
                                else:
                                    from .copy import accepted_buy_excess
                                    position=self.store.state.get('positions',{}).get(cid)
                                    planned_total=desired+(accepted_buy_excess(self.store.state,position)
                                                           if position else 0.)
                                    event_c=self.event_config(event_key)
                                    event_c.update(_entry_quantity=planned_total,
                                                   _entry_ratio=saved_scale.get('factor'))
                                    row,reason=candidate(m,source_rows,book,event_c,time.time())
                                    if row:
                                        row.update(event_key=event_key,event_source=leader,
                                            event_scale_record=self.store.state.get('event_scales',{}).get(event_key,saved_scale),
                                            source_target_quantity=desired,
                                            minimum_buy_excess=max(0.,row.get('target_quantity',0)-desired))
                            else:
                                row,reason=candidate(m,ps,book,dict(self.event_config(event_key),_entry_budget=p['budget']),time.time())
                            if row:self.place_buy(dict(p,row=row,
                                limit_fallback_of=p.get('limit_fallback_of') or
                                (prior_limit.get('id') if prior_limit else None)),False)
                            else:
                                reason_codes={'empty_book':('event_empty_book','нет предложений в книге ордеров'),
                                    'insufficient_ask_depth':('event_no_executable_leg','рынок временно недоступен'),
                                    'spread':('event_spread','спред выше допустимого'),
                                    'not_open':('event_unavailable','рынок временно недоступен')}
                                code,text=reason_codes.get(reason,('event_unavailable','рынок временно недоступен'))
                                self.stop_market_fallback(cid,p,reason or 'entry preflight rejected',
                                    reason_code=code,reason_text=text)
                                continue
                            # Keep the original pending intent in market mode
                            # if preflight or a FAK attempt did not complete.
                            # It must never fall back to another maker order.
                            if cid in self.pending() and not self.active(cid):
                                current=self.pending()[cid]
                                self.store.commit('PENDING',dict(current,market_fallback=True,
                                    limit_fallback_of=current.get('limit_fallback_of') or
                                    (prior_limit.get('id') if prior_limit else None),
                                    market_retry_at=time.time()+5))
                        elif not market_fallback and not self.active(cid):
                            self.store.commit('CANCEL_PENDING',dict(condition=cid,retry_after=time.time()+300))
                        continue
                    if p['budget']<=0:
                        if self.cancel(cid):self.store.commit('CANCEL_PENDING',dict(condition=cid))
                        continue
                    if eligible_market(self.api.market(cid),time.time(),self.event_config(p.get('row',p).get('event_key'))):
                        if self.cancel(cid):self.store.commit('CANCEL_PENDING',dict(condition=cid))
                        continue
                    retry_at=max((o.get('retry_at',0) for o in self.store.state.get('live_orders',{}).values()
                                  if o['condition']==cid and self.retryable_cross(o)),default=0)
                    if not self.active(cid) and time.time()>=retry_at:self.place_buy(self.pending().get(cid,p),True)
                except StaleBook:
                    # No new execution on stale depth; retain a live maker order.
                    if p.get('market_fallback'):
                        self.defer_market_fallback(cid,p,'order book temporarily unavailable')
                        continue
                    if time.time()>=p['deadline'] and not self.active(cid):
                        self.store.commit('CANCEL_PENDING',dict(condition=cid,reason='deadline: fresh book unavailable',retry_after=time.time()+300))
                except MarketUnavailable as exc:
                    if p.get('market_fallback'):
                        # A missing Gamma market or CLOB book (404) is a terminal
                        # result, not a transient network outage. Keep the full
                        # exception in the log so those cases remain distinguishable.
                        self.stop_market_fallback(cid,p,
                            f'{type(exc).__name__}: {str(exc)[:180]}',
                            reason_code='event_unavailable',reason_text='рынок временно недоступен')
                        continue
                    if not self.active(cid):
                        self.stop_market_fallback(cid,p,
                            f'{type(exc).__name__}: {str(exc)[:180]}',
                            reason_code='event_unavailable',reason_text='рынок временно недоступен')
                except InventoryWait as exc:
                    pos=self.store.state.get('positions',{}).get(exc.condition or cid,{})
                    record_inventory_wait(self.store,pos.get('event_key') or event,exc.condition or cid,exc)
                except Exception as exc:
                    if p.get('market_fallback'):
                        # Preserve the real exception class/message and retry
                        # only for the bounded fallback window.
                        reason=f'{type(exc).__name__}: {str(exc)[:180]}'
                        self.defer_market_fallback(cid,p,reason)
                        continue
                    self.execution_errors.append('LIVE pending '+cid+': '+str(exc))
                    if time.time()>=p['deadline'] and not self.active(cid):
                        self.store.commit('CANCEL_PENDING',dict(condition=cid,retry_after=time.time()+300))
        except InventoryWait as exc:
            pos=self.store.state.get('positions',{}).get(exc.condition,{})
            record_inventory_wait(self.store,pos.get('event_key'),exc.condition,exc)
        except Exception as exc:
            self.account_ok=False
            stage=getattr(self,'account_stage',None)
            self.execution_errors.append('LIVE account'+(' ['+stage+']' if stage else '')+': '+str(exc))
            if isinstance(exc,AttributeError) and "object has no attribute 'get'" in str(exc):
                import traceback
                getattr(self,'error_logger',lambda _:None)(
                    'LIVE account traceback:\n'+traceback.format_exc())
        finally:
            # Leave source scanning time even when a slow reconciliation exceeds 5s.
            self.last_tick=time.time()
            # Keep the shared all-bot balance registry alive during CLOB/API
            # outages. Passing None refreshes only this process heartbeat and
            # preserves the last published balance and its original timestamp.
            # This is display bookkeeping only; account_ok remains false until
            # a complete balance + open-orders reconciliation succeeds.
            try:update_live_balance(
                self.c,
                self.store.state.get('account_portfolio_value'),
                self.store.state.get('account_portfolio_checked_at'),
            )
            except (OSError,TypeError,ValueError):pass
            self.busy=False

    def cycle(self):
        if self._control_paused:
            self.last['errors']=self.new_errors()
            self.tick(force=True)
            list.extend(self.last.setdefault('errors',[]),self.execution_errors)
            self.execution_errors=self.new_errors()
            return
        if getattr(self,'signal_watch',None):
            # Dedicated watches validate fresh entries and reconcile source
            # activity; a full-wallet census adds no trading information.
            self.active_event_balance_wait=False
            self.last['errors']=self.new_errors()
            self.tick(force=True)
            list.extend(self.last.setdefault('errors',[]),self.execution_errors)
            self.execution_errors=self.new_errors()
            return
        self.tick(force=True)
        super().cycle()
        self.tick(force=True)
        list.extend(self.last.setdefault('errors',[]),self.execution_errors)
        self.execution_errors=self.new_errors()


class ExpectedPostOnlyFilter(logging.Filter):
    """Keep handled SDK rejections and transport timeouts out of the dashboard."""
    def __init__(self,runtime,bot=None):
        super().__init__();self.runtime=runtime;self.bot=bot
    def filter(self,record):
        message=record.getMessage().lower()
        if 'request error' in message and any(marker in message for marker in (
                'server disconnected without sending a response','remoteprotocolerror',
                'remote end closed connection','connection reset','connection aborted',
                'proxyerror','proxy error')):
            # Replace the SDK's raw line with the same transient NETWORK
            # notification used for other transport failures. The live cycle
            # replaces this error list on its next clean pass.
            if self.bot is not None and hasattr(self.bot,'execution_errors'):
                if not any('server disconnected' in str(error).lower()
                           for error in self.bot.execution_errors):
                    list.append(self.bot.execution_errors,record.getMessage())
            self.runtime.warning('CLOB transport disconnected; request will be retried or reconciled')
            return False
        if 'request error' in message and 'connection refused' in message:
            self.runtime.warning('CLOB connection refused: %s',record.getMessage())
            return False
        import re
        status=re.search(r'\bstatus=(500|502|503|504)\b',message)
        if 'request error' in message and status:
            # Caller still receives the exception and reconciles any order.
            # Keep SDK output out of the dashboard's independently drawn frame.
            self.runtime.warning('CLOB HTTP %s: %s',status.group(1),record.getMessage())
            return False
        if 'request error' in message and ('timed out' in message or 'timeout' in message or 'deadlineexceeded' in message or 'context deadline exceeded' in message):
            self.runtime.warning('CLOB request timed out; outcome must be reconciled by the caller')
            return False
        if 'transient error, retrying once' in message:
            self.runtime.info('CLOB transient request error; SDK retrying once')
            return False
        if 'status=400' in message and ('no orders found to match with fak order' in message or "order couldn't be fully filled. fok orders are fully filled or killed" in message):
            self.runtime.info('FAK no match: no fill at the allowed price; order rejected; remaining source target will be rechecked')
            return False
        if 'status=400' in message and 'invalid post-only order' in message and 'crosses book' in message:
            self.runtime.info('Post-only crossed book; rejected without fill; entry will be re-evaluated')
            return False
        return True


def redeem_preflight(backend):
    try:return backend.preflight(),None
    except requests.RequestException as exc:
        # Do not log an RPC URL: it may contain the provider's API key.
        response=getattr(exc,'response',None)
        status=getattr(response,'status_code',None)
        return None,('Auto redeem RPC unavailable'+(f' (HTTP {status})' if status else '')+
                     '; set POLYGON_RPC_URL. Claims will retry; CLOB trading can continue.')


def run_live(c,once=False,check=False):
    os.umask(0o077) # persisted signatures must not be world-readable
    print('CARTEL: connecting to CLOB and restoring saved data...',flush=True)
    try:
        gateway=Gateway()
    except Exception as exc:
        from .clob import ClobConnectionError
        if isinstance(exc,ClobConnectionError):
            print(f'CLOB connection unavailable: {exc}',flush=True)
            return 1
        raise
    gateway.license_guard=c.get('_license_guard')
    backend=None;redeem_warning=None
    if c.get('auto_redeem'):
        from .redeem import ChainRedeemer,RedemptionManager
        backend=ChainRedeemer(gateway.wallet,gateway.client.get_neg_risk,c)
        info,redeem_warning=redeem_preflight(backend)
        if redeem_warning:
            print(redeem_warning,flush=True)
            if check:return 1
        if check and info:print(f"Auto redeem: signer {info['signer']}; gas {info['gas_pol']:.6f} POL; Polygon validated")
    if check:
        cash=gateway.balance();orders=gateway.open_orders()
        print(f'COPY LIVE check: wallet {gateway.wallet}; collateral balance ${gateway.collateral_balance:.2f}; allowance ${gateway.collateral_allowance:.2f}; available ${cash:.2f}; signature type {os.environ.get("POLYMARKET_SIGNATURE_TYPE","0")}; open orders {len(orders)}; no orders submitted')
        return 0
    from .paths import BOT_ROOT,LOGS_DIR
    with instance_lock(LOGS_DIR):
        store=LiveStore(LOGS_DIR,0)
        api=PublicAPI();bot=LiveCopier(c,api,store,gateway)
        from .funder_reporter import FunderAddressReporter
        funder_reporter=FunderAddressReporter(c.get('_license_guard'))
        funder_reporter.start()
        if c.get('_license_guard'):
            from .telemetry import TelemetryPublisher
            bot.telemetry=TelemetryPublisher(store,c['_license_guard'],gateway)
        from .source_watch import SourceWatch
        from .signal_watch import SignalWatch
        from .activity_watch import ActivityWatch
        def start_watchers(*,run=True):
            bot.source_watch=SourceWatch(bot,c.get('source_watch_seconds',120))
            bot.signal_watch=SignalWatch(bot)
            bot.activity_watch=ActivityWatch(bot)
            if run:
                bot.activity_watch.service()
                bot.source_watch.service() # Start targeted reads before the full scan.
        def close_watchers(*,wait=False):
            for name in ('activity_watch','source_watch','signal_watch'):
                watcher=getattr(bot,name,None)
                if watcher:
                    try:watcher.close(wait=wait)
                    except TypeError:watcher.close()
                    setattr(bot,name,None)
        start_watchers()
        if redeem_warning:bot.execution_errors.append(redeem_warning)
        if backend:
            bot.redeemer=RedemptionManager(store,backend,c)
            # Refresh exchange cache even if the process stopped after a confirmed claim.
            try:gateway.refresh_collateral()
            except Exception as exc:bot.execution_errors.append('LIVE collateral refresh: '+str(exc))
        # Source scans can take minutes: service order deadlines between HTTP requests.
        get=api.get
        progress=dict(start=time.monotonic(),last=0.,requests=0)
        dashboard=Dashboard()
        def dashboard_status():
            # The command worker and the source scanner can replace `last`;
            # lifecycle state belongs to the instance and is reapplied before
            # each frame is rendered.
            bot.last["instance_status"] = getattr(bot, "instance_status", "LIVE")
            return bot.last
        def show_progress(force=False):
            now=time.monotonic()
            if not force and now-progress['last']<5:return
            progress['last']=now
            size=shutil.get_terminal_size((180,44));tty=sys.stdout.isatty()
            if tty:
                print(dashboard.frame(render(store,c,dashboard_status(),0,size.lines,size.columns,
                      color=True,hyperlinks=True),size.columns,size.lines),end='',flush=True)
        def servicing_get(*args,**kwargs):
            progress['requests']+=1
            show_progress()
            bot.tick()
            result=get(*args,**kwargs)
            show_progress()
            return result
        api.get=servicing_get
        log=logging.getLogger('cartel.live');log.setLevel(logging.INFO)
        runtime_path=store.root/'runtime.log'
        prune_runtime_log_archives(runtime_path)
        handler=RotatingFileHandler(runtime_path,maxBytes=2_000_000,backupCount=1)
        handler.setFormatter(logging.Formatter('%(asctime)s %(message)s'));log.addHandler(handler)
        from .i18n import localize
        bot.error_logger=lambda message:log.warning(localize(message))
        bot.runtime=log
        if getattr(bot,'telemetry',None):bot.telemetry.error_logger=bot.error_logger
        for error in bot.execution_errors:log.warning(localize(error))
        sdk_logger=logging.getLogger('py_clob_client_v2.http_helpers.helpers')
        post_only_filter=ExpectedPostOnlyFilter(log,bot);sdk_logger.addFilter(post_only_filter)
        control=None
        control_thread=None
        control_stop=threading.Event()
        if getattr(bot,'telemetry',None) and c.get('_license_guard'):
            from .control import InstanceControl
            def prepare_reset():
                close_watchers(wait=True)
            def reset_runtime():
                nonlocal store,handler
                store=LiveStore(LOGS_DIR,0)
                store.commit('LIVE_BIND',dict(wallet=gateway.wallet))
                bot.store=store
                bot.last=dict(counts={},scanned_at=0)
                bot.busy=False;bot.last_tick=0;bot.account_ok=False
                # RESET replaces the cached account snapshot along with the
                # trading journal. Force the next account pass to recompute
                # portfolio value instead of inheriting the old 60s poll gate.
                bot.portfolio_check_attempt=0
                bot.execution_errors=bot.new_errors()
                bot.groups={};bot.groups_at=0;bot.fast_source_groups={}
                bot.trader_source_snapshots={}
                bot.foreign_tokens=set();bot.foreign_reserve=0.
                bot.foreign_buy_order_count=0;bot.remote_orders={}
                bot.missing_order_ids=set();bot.active_event_balance_wait=False
                bot._source_registry_checked_at=0
                bot._active_copy_source_wallets={}
                if getattr(bot,'redeemer',None):bot.redeemer.store=store
                bot.telemetry.store=store
                bot.telemetry.ack_pending=[]
                bot.telemetry._inventory_cache={}
                bot.telemetry.last_sent=0.
                store.telemetry_due=True
                log.removeHandler(handler);handler.close()
                runtime_path=store.root/'runtime.log'
                handler=RotatingFileHandler(runtime_path,maxBytes=2_000_000,backupCount=1)
                handler.setFormatter(logging.Formatter('%(asctime)s %(message)s'))
                log.addHandler(handler)
                start_watchers(run=False)
                return bot
            def reload_settings():
                from .license import apply_instance_config
                remote=c['_license_guard'].refresh_instance_config(
                    preserve_history_generation=True)
                apply_instance_config(c,remote)
                bot.refresh_assigned_traders()
                return remote
            def after_resume():
                bot.activity_watch.service()
                bot.source_watch.service()
            control=InstanceControl(bot,c['_license_guard'],bot.telemetry,LOGS_DIR,
                reset_runtime=reset_runtime,reload_settings=reload_settings,
                prepare_reset=prepare_reset,after_resume=after_resume)
            bot.telemetry.on_generation=control._set_generation
            def control_worker():
                while not control_stop.wait(0.5):
                    try:
                        control.process_one()
                    except Exception as exc:
                        log.error("CONTROL worker_error | stage=dispatch | httpStatus=not_applicable | errorCode=%s | instanceNo=%s | historyGeneration=%s",
                                  type(exc).__name__,c['_license_guard'].instance_no,
                                  c['_license_guard'].history_generation)
            control_thread=threading.Thread(target=control_worker,
                name=f"instance-control-{c['_license_guard'].instance_no}",daemon=True)
            control_thread.start()
        try:
            while True:
                progress.update(start=time.monotonic(),requests=0)
                show_progress(force=True)
                try:
                    with bot._control_cycle_lock:
                        bot.cycle()
                except Exception as exc:
                    bot.last=dict(errors=bot.new_errors(),counts={},scanned_at=time.time())
                    bot.last['errors'].append('LIVE cycle: '+str(exc))
                size=shutil.get_terminal_size((180,44));tty=sys.stdout.isatty()
                output=render(store,c,dashboard_status(),0,size.lines if tty else None,size.columns,color=tty,hyperlinks=tty)
                print(dashboard.frame(output,size.columns,size.lines) if tty else output,end='' if tty else '\n',flush=True)
                if once:break
                wake=time.monotonic()+c['poll_seconds']
                while time.monotonic()<wake:
                    with bot._control_cycle_lock:
                        bot.tick()
                    show_progress()
                    time.sleep(min(1,max(0,wake-time.monotonic())))
        except KeyboardInterrupt:
            print('\nStopping: cancelling this copy bot\'s outstanding orders...')
        finally:
            control_stop.set()
            if control_thread and control_thread.is_alive():
                control_thread.join(timeout=2)
            funder_reporter.stop()
            print(dashboard.close(),end='',flush=True)
            close_watchers(wait=False)
            for o in list(bot.active()):
                try:bot.cancel(o['condition'])
                except Exception as exc:log.error('Shutdown cancellation pending: %s',localize(exc))
            sdk_logger.removeFilter(post_only_filter)
            store.save();handler.close();log.removeHandler(handler)
            print('\nLIVE state saved. Any unconfirmed cancellation will be reconciled on restart.')
    return 0
