"""Token-scoped copier identities, separated from exchange condition IDs.

Keep legacy position keys intact. New positions use condition|token; the
exchange only ever receives the real condition or the token ID.
"""
import copy


def market_condition(key):
    return key.split('|',1)[0]


class TokenPortfolioAPI:
    def __init__(self,api,store):
        self.raw=api
        self.store=store

    def __getattr__(self,name):
        return getattr(self.raw,name)

    def key(self,condition,token):
        cid=market_condition(condition);token=str(token)
        legacy=self.store.state['positions'].get(cid)
        if legacy and legacy['token']==token:return cid
        pending=self.store.state.get('pending',{}).get(cid,{})
        if pending.get('token')==token:return cid
        if any(o['condition']==cid and o['token']==token for o in self.store.state.get('live_orders',{}).values()):return cid
        return cid+'|'+token

    def normalize(self,rows):
        result=copy.deepcopy(rows)
        for p in result:
            cid=market_condition(p['conditionId'])
            p['market_condition']=cid
            p['conditionId']=self.key(cid,p['asset'])
            p.setdefault('_event_key',p.get('event_slug') or p.get('eventSlug') or 'market:'+cid)
            legs=p.get('_event_legs') or [dict(condition=q['conditionId'],token=str(q['asset']))
                for q in rows if market_condition(q['conditionId'])==cid and float(q['size'])>.05]
            p['_event_legs']=[dict(condition=self.key(r['condition'],r['token']),token=str(r['token'])) for r in legs]
        return result

    def positions(self,wallet,conditions=None):
        if conditions is None:rows=self.raw.positions(wallet)
        else:rows=self.raw.positions(wallet,conditions=sorted({market_condition(c) for c in conditions}))
        return self.normalize(rows)

    def market_fresh(self,key):
        m=dict(self.raw.market_fresh(market_condition(key)))
        m['market_condition']=market_condition(key)
        m['conditionId']=key
        return m

    def market(self,key):
        m=dict(self.raw.market(market_condition(key)))
        m['market_condition']=market_condition(key)
        m['conditionId']=key
        return m

    def settlement(self,key,token):
        return self.raw.settlement(market_condition(key),token)
