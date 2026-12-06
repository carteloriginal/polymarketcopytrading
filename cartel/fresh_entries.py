"""Fail-closed checks for newly observed source market baskets."""
import time

from .api import GAMMA
from .sequence import fetch_activity


class FreshEntries:
    def __init__(self,max_age=3600):
        self.max_age=max_age
        self.activity_proofs=lambda:{}
        self.deferred_events=lambda:{}
        self.last_recheck={}

    def is_deferred(self,wallet,event):
        records=self.deferred_events()
        record=records.get(str(event)) if isinstance(records,dict) else None
        if not record:return False
        wallets={str(value).lower() for value in record.get('sourceWallets',[])}
        return not wallets or str(wallet or '').lower() in wallets

    def allowed(self,wallet,event,now=None):
        now=time.time() if now is None else now
        if not wallet or not event:return False
        first=self.activity_proofs().get(wallet.lower()+'|'+event)
        return first is not None and 0<=now-first and (self.is_deferred(wallet,event) or
            not self.max_age or now-first<=self.max_age)

    def recheck(self,api,wallet,event):
        """Audit one basket; never let sibling markets satisfy its entry proof."""
        now=time.time();key=(str(wallet or '').lower(),str(event or ''))
        def reject(reason):
            self.last_recheck[key]=str(reason)[:400]
            return False
        if not self.allowed(wallet,event,now):return reject('missing_or_expired_entry_proof')
        try:
            first=self.activity_proofs()[wallet.lower()+'|'+event]
            from .market_event import event_markets,split_basket_key
            parent,_=split_basket_key(event)
            if str(event).startswith('market:'):
                ids={str(event).split(':',1)[1]};markets=[]
            else:
                metadata=api.get(GAMMA,'/events/slug/'+parent)
                markets=event_markets(metadata,event)
                ids={m['conditionId'] for m in markets}
            if not ids:return reject('event_metadata_has_no_markets')
            history=[]
            for cid in sorted(ids):history.extend(fetch_activity(api,wallet,cid,now,200))
            relevant=[r for r in history if r['type'] not in ('REWARD','MAKER_REBATE','TAKER_REBATE','YIELD')]
            if not relevant:return reject('event_history_empty')
            fresh_buys=[r for r in relevant if r['type']=='TRADE' and r.get('side')=='BUY'
                        and float(r['timestamp'])>=first]
            if not fresh_buys:return reject('no_buy_at_or_after_entry_proof')
            # Entry permission is proved by the fresh activity trade, not by
            # a lagging positions index. Validate activity identities and
            # quantities; owner snapshots reconcile fills and exits later.
            import json,math
            market_tokens={}
            for market in markets:
                condition=str(market.get('conditionId') or '')
                tokens=market.get('clobTokenIds') or market.get('clob_token_ids') or []
                if isinstance(tokens,str):tokens=json.loads(tokens)
                if not isinstance(tokens,list) or len(tokens)!=2 or len(set(map(str,tokens)))!=2:
                    matches=api.get(GAMMA,'/markets',condition_ids=condition) if condition else []
                    found=next((item for item in matches
                                if str(item.get('conditionId') or '').lower()==condition.lower()),{})
                    tokens=found.get('clobTokenIds') or found.get('clob_token_ids') or []
                    if isinstance(tokens,str):tokens=json.loads(tokens)
                if not isinstance(tokens,list) or len(tokens)!=2 or len(set(map(str,tokens)))!=2:
                    return reject('event_market_tokens_invalid')
                market_tokens[condition]=set(map(str,tokens))
            for row in relevant:
                kind=row.get('type');condition=str(row.get('condition_id') or '')
                if condition not in ids:return reject('event_activity_market_mismatch')
                if kind=='MERGE':
                    if markets and condition not in market_tokens:return reject('event_merge_market_mismatch')
                    quantity=float(row.get('size'))
                elif kind=='TRADE' and row.get('side') in ('BUY','SELL'):
                    token=str(row.get('token_id') or row.get('asset') or '')
                    if not token:return reject('event_trade_token_missing')
                    if markets and (condition not in market_tokens or token not in market_tokens[condition]):
                        return reject('event_trade_token_mismatch')
                    quantity=float(row.get('size'))
                else:return reject('event_history_contains_unsupported_activity')
                if not math.isfinite(quantity) or quantity<=0:
                    return reject('event_history_quantity_invalid')
            if not self.allowed(wallet,event):return reject('entry_proof_expired_during_recheck')
            self.last_recheck[key]='accepted'
            return True
        except Exception as exc:
            return reject(f'{type(exc).__name__}: {str(exc)[:300]}')
