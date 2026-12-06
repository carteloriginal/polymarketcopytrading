"""Combo activity parsing, safe tracking rules, and official RFQ execution."""
from __future__ import annotations

import hashlib
import json
import math
import os
import time
from datetime import datetime, timezone
from .i18n import localized_combo_reason as localized_reason


def _finite(value, name):
    result = float(value)
    if not math.isfinite(result):
        raise ValueError('Combo activity has invalid ' + name)
    return result


def _epoch(value):
    result = _finite(value, 'timestamp')
    return result / 1000 if result > 10_000_000_000 else result


def combo_identity(wallet, condition_id, position_id):
    if not wallet or not condition_id or not position_id:
        raise ValueError('Combo activity has incomplete identity')
    return '|'.join((str(wallet).lower(), str(condition_id).lower(), str(position_id)))


def activity_key(wallet, row):
    activity_id = row.get('activity_id') or row.get('id')
    if activity_id not in (None, ''):
        raw = f"{str(wallet).lower()}|{activity_id}"
    else:
        raw = json.dumps(row, sort_keys=True, separators=(',', ':'), default=str)
        raw = str(wallet).lower() + '|' + raw
    return hashlib.sha256(raw.encode()).hexdigest()


def parse_combo_activity(wallet, row):
    """Normalize only explicit combo trade rows from the public activity feed."""
    if not isinstance(row, dict) or row.get('type') != 'TRADE':
        return None
    if row.get('is_combo') is not True and row.get('isCombo') is not True:
        return None
    source = str(row.get('proxy_wallet') or row.get('wallet') or '').lower()
    if source != str(wallet).lower():
        raise ValueError('Combo activity wallet mismatch')
    side = str(row.get('side') or '').upper()
    if side not in ('BUY', 'SELL'):
        return None
    condition = str(row.get('condition_id') or row.get('conditionId') or '')
    position_id = str(row.get('token_id') or row.get('combo_position_id') or row.get('position_id') or '')
    key = combo_identity(wallet, condition, position_id)
    size = _finite(row.get('size', row.get('shares')), 'size')
    price = _finite(row.get('price'), 'price')
    amount = _finite(row.get('usdc_size', row.get('amount', size * price)), 'amount')
    at = _epoch(row.get('timestamp'))
    if size <= 0 or not 0 <= price <= 1 or amount < 0:
        raise ValueError('Combo activity has invalid side, size, or price')
    return dict(key=key, activity_id=str(row.get('activity_id') or row.get('id') or '')[:160],
                dedupe_key=activity_key(wallet, row), wallet=source, condition_id=condition,
                position_id=position_id, side=side, size=size, price=price, amount=amount,
                timestamp=at, transaction_hash=str(row.get('transaction_hash') or '')[:128],
                block_number=int(row.get('block_number') or 0),
                transaction_index=int(row.get('transaction_index') or 0),
                log_index=int(row.get('log_index') or 0),
                outcome_index=row.get('outcome_index'),
                outcome=str(row.get('outcome') or ''),
                title=str(row.get('title') or 'Combo position')[:500],
                source_row=dict(row))


def order_combo_activity(rows):
    """Chronological order with deterministic chain/log tie breaks.

    BUY sorts before SELL only when a provider omitted every within-timestamp
    chain ordering field. This preserves a safe open-before-close sequence.
    """
    indexed=list(enumerate(rows))
    def sort_key(pair):
        index,row=pair
        has_chain=bool(row.get('block_number') or row.get('transaction_index') or row.get('log_index'))
        side_rank=0 if row.get('side')=='BUY' else 1
        return (float(row.get('timestamp') or 0), int(row.get('block_number') or 0),
                int(row.get('transaction_index') or 0), int(row.get('log_index') or 0),
                0 if has_chain else side_rank, index)
    return [row for _,row in sorted(indexed,key=sort_key)]


def first_entry_timestamp(row):
    if not isinstance(row, dict):
        return None
    value=row.get('first_entry_at')
    if value is None:return None
    if isinstance(value, (int,float)):
        return _epoch(value)
    try:
        parsed=datetime.fromisoformat(str(value).replace('Z','+00:00'))
        if parsed.tzinfo is None:parsed=parsed.replace(tzinfo=timezone.utc)
        return parsed.timestamp()
    except (TypeError,ValueError,OverflowError):
        return None


def tracking_decision(first_entry_at, tracking_started_at):
    first=float(first_entry_at)
    started=float(tracking_started_at)
    if first < started - 1.0:
        return 'preexisting'
    return 'eligible'


def combo_leg_position_ids(combo_position):
    legs=combo_position.get('legs') if isinstance(combo_position,dict) else None
    if not isinstance(legs,list) or len(legs)<2:
        raise ValueError('Combo position has no complete authoritative leg list')
    ids=[]
    for leg in legs:
        position_id=str(leg.get('leg_position_id') or leg.get('position_id') or '')
        if not position_id.isdecimal():
            raise ValueError('Combo position has an invalid leg position ID')
        ids.append(position_id)
    if len(set(ids))!=len(ids):
        raise ValueError('Combo position has duplicate legs')
    return ids


class ComboRFQExecutor:
    """Official Polymarket RFQ lifecycle; never uses the ordinary CLOB order route."""
    def __init__(self, client=None):
        self.client=client

    def _client(self):
        if self.client is not None:return self.client
        names=('POLYMARKET_BUILDER_API_KEY','POLYMARKET_BUILDER_SECRET',
               'POLYMARKET_BUILDER_PASSPHRASE')
        values=[os.environ.get(name,'').strip() for name in names]
        if not all(values):
            raise RuntimeError(localized_reason('execution_unavailable'))
        try:
            from polymarket.auth import BuilderApiKey
            from polymarket.clients.secure import SecureClient
            funder=os.environ.get('POLYMARKET_FUNDER','').strip()
            if not funder:
                raise RuntimeError(localized_reason('execution_unavailable'))
            self.client=SecureClient.create(
                private_key=os.environ.get('POLYMARKET_PRIVATE_KEY','').strip(),
                wallet=funder,
                api_key=BuilderApiKey(key=values[0],secret=values[1],passphrase=values[2]),
            )
        except Exception as exc:
            if isinstance(exc, RuntimeError):raise
            raise RuntimeError('Could not initialize the official combo RFQ client ('+
                               type(exc).__name__+')') from None
        return self.client

    def request_quote(self, combo_position, activity, *, available_cash):
        client=self._client()
        side=activity['side']
        source_index=activity.get('outcome_index')
        combo_index=combo_position.get('outcome_index')
        if source_index is None:source_index=combo_index
        if source_index is not None and int(source_index)!=0:
            raise RuntimeError('Official RFQ client cannot request this combo outcome side')
        leg_ids=combo_leg_position_ids(combo_position)
        if side=='BUY':
            requested=activity['amount']*float(activity['multiplier'])
            if requested<=0 or requested>available_cash+1e-8:
                raise RuntimeError('Insufficient available balance for combo RFQ BUY')
            result=client.request_combo_quote(leg_position_ids=leg_ids,direction='BUY',
                                              amount=requested,side='YES')
        else:
            requested=activity['size']*float(activity['multiplier'])
            if requested<=0:
                raise RuntimeError('Invalid combo RFQ SELL size')
            result=client.request_combo_quote(leg_position_ids=leg_ids,direction='SELL',
                                              size=requested,side='YES')
        quote=getattr(result,'quote',None)
        if quote is None:
            raise RuntimeError(localized_reason('quote_unavailable'))
        if str(quote.position_id)!=str(activity['position_id']):
            raise RuntimeError('RFQ quote outcome does not match the trader combo position')
        price=float(quote.blended_price)
        if not math.isfinite(price) or not 0<=price<=1:
            raise RuntimeError('RFQ quote returned an invalid combo price')
        data=quote.model_dump(mode='json')
        if side=='BUY':
            cash_required=float(data.get('total_required') or data.get('maker_amount') or 0)
            if not math.isfinite(cash_required) or cash_required<=0 or cash_required>available_cash+1e-8:
                raise RuntimeError('Combo RFQ quote exceeds the available balance')
        else:
            shares_required=float(data.get('maker_amount') or 0)
            if not math.isfinite(shares_required) or shares_required<=0 or shares_required>requested+1e-8:
                raise RuntimeError('Combo RFQ quote requests more shares than the copied sale')
        return data

    def status(self, rfq_id):
        return self._client().fetch_rfq_status(rfq_id=rfq_id)

    def accept_and_wait(self, quote_data):
        client=self._client()
        from polymarket.rfq import ComboQuote, RfqStatus
        quote=ComboQuote.model_validate(quote_data)
        try:
            current=client.fetch_rfq_status(rfq_id=quote.rfq_id)
        except Exception as exc:
            code=str(getattr(exc,'code','')).upper()
            if code not in ('UNKNOWN_RFQ','INVALID_RFQ_STATE'):
                raise RuntimeError('RFQ status lookup failed ('+type(exc).__name__+')') from None
            current=None
        if current is not None:
            if str(current.status) in ('FILLED','RfqStatus.FILLED'):
                return dict(status='FILLED',tx_hash=str(current.tx_hash or ''),
                            taker_order_hash=str(current.taker_order_hash or ''))
            if str(current.status) in ('FAILED','EXPIRED','CANCELED','RfqStatus.FAILED',
                                        'RfqStatus.EXPIRED','RfqStatus.CANCELED'):
                return dict(status=str(current.status).split('.')[-1],error=type(getattr(current,'error',None)).__name__)
        status=str(current.status).split('.')[-1] if current is not None else ''
        if status in ('EXECUTING','ACCEPTED','PENDING'):
            fill=client.wait_for_combo_fill(rfq_id=quote.rfq_id,timeout=30,polling_interval=1)
            return dict(status=str(fill.status).split('.')[-1],tx_hash=str(fill.tx_hash or ''),
                        taker_order_hash=str(current.taker_order_hash or ''))
        acceptance=client.accept_combo_quote(quote)
        if acceptance.status!='executing':
            return dict(status='FAILED',reason=str(acceptance.reason or 'execution_failed'))
        fill=client.wait_for_combo_fill(rfq_id=quote.rfq_id,timeout=30,polling_interval=1)
        return dict(status=str(fill.status).split('.')[-1],tx_hash=str(fill.tx_hash or ''),
                    taker_order_hash=str(acceptance.taker_order_hash or ''))
