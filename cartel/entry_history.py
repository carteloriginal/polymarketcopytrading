"""Validate BUY/MERGE entry history against current source inventory."""
import json
import math
from collections import defaultdict

IGNORED={'REWARD','MAKER_REBATE','TAKER_REBATE','YIELD'}


def entry_history_allowed(history, markets, positions=None):
    rows=[r for r in history if r['type'] not in IGNORED]
    if not rows or any(r['type']!='MERGE' and
                      not (r['type']=='TRADE' and r.get('side') in ('BUY','SELL')) for r in rows):return False
    needs_inventory=any(r['type']=='MERGE' or r.get('side')=='SELL' for r in rows)
    if not needs_inventory:return True
    if positions is None:return False
    try:
        pairs={}
        for market in markets:
            tokens=market['clobTokenIds']
            if isinstance(tokens,str):tokens=json.loads(tokens)
            if len(tokens)!=2 or len(set(tokens))!=2:return False
            pairs[market['conditionId']]=tuple(map(str,tokens))
        inventory=defaultdict(float)
        for row in sorted(rows,key=lambda r:float(r['timestamp'])):
            cid=row['condition_id'];pair=pairs[cid];qty=float(row['size'])
            if not math.isfinite(qty) or qty<=0:return False
            if row['type']=='MERGE':
                if any(inventory[(cid,t)]+.000001<qty for t in pair):return False
                for t in pair:inventory[(cid,t)]=max(0,inventory[(cid,t)]-qty)
            elif row.get('side')=='BUY':
                token=str(row['token_id'])
                if token not in pair:return False
                inventory[(cid,token)]+=qty
            else:
                token=str(row['token_id'])
                if token not in pair:return False
                if inventory[(cid,token)]+.000001<qty:return False
                inventory[(cid,token)]=max(0,inventory[(cid,token)]-qty)
        actual={}
        for p in positions:
            cid=p['conditionId'].split('|',1)[0];token=str(p['asset']);qty=float(p['size'])
            if cid not in pairs or token not in pairs[cid] or not math.isfinite(qty) or qty<0:return False
            key=(cid,token)
            if key in actual:return False
            actual[key]=qty
        return all(abs(inventory[k]-actual.get(k,0))<=.010001 for k in set(inventory)|set(actual))
    except (KeyError,TypeError,ValueError,OverflowError):return False
