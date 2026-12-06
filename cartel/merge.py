"""Copy confirmed source merges, with durable signed transaction recovery.

Only complementary YES/NO tokens of ONE condition can merge. A bundle of YES
positions across an event is not a mergeable pair.
"""
import collections
import hashlib
import json
import math
import time
from decimal import Decimal
from .identity import market_condition
from .sequence import fetch_activity
from .reconcile import InventoryWait,record_inventory_wait,clear_inventory_wait
from .redeem import ChainRedeemer,Web3,CTF,PUSD,STANDARD,NEGATIVE,ADAPTER_ABI,abi

MERGE_ABI=ADAPTER_ABI+[abi('mergePositions',['address','bytes32','bytes32','uint256[]','uint256'],view=False)]
# The negative-risk collateral adapter routes CTF operations through this
# official adapter, which emits the final CTF token burns.
NEG_RISK_ADAPTER='0xd91e80cf2e7be2e162c6513ced06f1dd0da35296'

class MergeReceiptMismatch(ValueError):
    """A mined merge receipt could not be matched to the expected inventory."""
    def __init__(self,check):
        self.check=check
        super().__init__('Merge receipt amounts do not match; retaining reservation for reconciliation')

class ChainMerger(ChainRedeemer):
    def preflight(self):
        try:return super().preflight()
        except ValueError as exc:raise ValueError(str(exc).replace('Auto redeem','Merge').replace('redeem','merge')) from exc

    def prepare(self,positions,quantity):
        if not self.validated:self.preflight()
        cid=market_condition(positions[0]['condition'])
        raw=bytes.fromhex(cid.removeprefix('0x'))
        if len(raw)!=32 or any(market_condition(p['condition'])!=cid for p in positions):raise ValueError('Merge condition mismatch')
        neg=self.negative_risk(positions[0]['token'])
        if not isinstance(neg,bool):raise ValueError('Unknown merge adapter')
        target=NEGATIVE if neg else STANDARD
        adapter=self.w3.eth.contract(address=Web3.to_checksum_address(target),abi=MERGE_ABI)
        if adapter.functions.CONDITIONAL_TOKENS().call().lower()!=CTF.lower() or adapter.functions.COLLATERAL_TOKEN().call().lower()!=PUSD.lower():raise ValueError('Unexpected merge deployment')
        underlying=(adapter.functions.WRAPPED_COLLATERAL() if neg else adapter.functions.USDCE()).call()
        ids=[self.ctf.functions.getPositionId(underlying,self.ctf.functions.getCollectionId(bytes(32),raw,i).call()).call() for i in (1,2)]
        if {int(p['token']) for p in positions}!=set(ids):raise ValueError('Not complementary CTF tokens')
        amount=int(Decimal(str(quantity))*1_000_000)
        for p in positions:
            balance=self.ctf.functions.balanceOf(self.wallet,int(p['token'])).call()
            expected=float(p['quantity'])
            actual=balance/1_000_000
            if abs(balance-int(Decimal(str(p['quantity']))*1_000_000))>2 or balance<amount:
                raise InventoryWait(p['token'],expected,actual,'MERGE',p['condition'])
        approved=self.ctf.functions.isApprovedForAll(self.wallet,Web3.to_checksum_address(target)).call()
        if not approved:
            return self.sign_call(CTF,self.ctf.encode_abi('setApprovalForAll',args=[target,True]),'merge_approve')
        data=adapter.encode_abi('mergePositions',args=[PUSD,bytes(32),raw,[1,2],amount])
        tx=self.sign_call(target,data,'merge')
        tx.update(merge_tokens=[str(x) for x in ids],merge_amount=amount,merge_adapter=target)
        return tx

    def status(self,tx):
        status=super().status(tx)
        if status!='confirmed' or tx['stage']!='merge':return status
        from eth_abi import decode
        # ChainRedeemer.status already fetched this confirmed receipt. Reuse it
        # instead of making another RPC request for every merge poll.
        receipt=self._last_receipt or self.w3.eth.get_transaction_receipt(tx['hash'])
        single=Web3.keccak(text='TransferSingle(address,address,address,uint256,uint256)')
        batch=Web3.keccak(text='TransferBatch(address,address,address,uint256[],uint256[])')
        transfer=Web3.keccak(text='Transfer(address,address,uint256)')
        burns=collections.Counter();credit=0
        routed=collections.defaultdict(collections.Counter)
        forwarded=collections.defaultdict(collections.Counter)
        adapter_burns=collections.defaultdict(collections.Counter)
        # Old persisted transactions lack merge_adapter: only trusted deployments
        # may bridge wallet transfers to burns, never an arbitrary recipient.
        adapters={bytes.fromhex(a[2:]).rjust(32,b'\0') for a in (STANDARD,NEGATIVE)
                  if not tx.get('merge_adapter') or a.lower()==tx['merge_adapter'].lower()}
        neg_risk=bytes.fromhex(NEG_RISK_ADAPTER[2:]).rjust(32,b'\0')
        negative_adapter=bytes.fromhex(NEGATIVE[2:]).rjust(32,b'\0')
        allow_nested=not tx.get('merge_adapter') or tx['merge_adapter'].lower()==NEGATIVE.lower()
        owner=bytes.fromhex(self.wallet[2:]).rjust(32,b'\0')
        for log in receipt['logs']:
            topics=[bytes(t) for t in log['topics']];data=bytes(log['data'])
            if log['address'].lower()==CTF.lower() and len(topics)==4:
                amounts=[]
                if topics[0]==single:
                    token,qty=decode(['uint256','uint256'],data);amounts=[(token,qty)]
                elif topics[0]==batch:
                    tokens,qtys=decode(['uint256[]','uint256[]'],data)
                    amounts=list(zip(tokens,qtys))
                for token,qty in amounts:
                    token=str(token)
                    if topics[2]==owner and topics[3]==bytes(32):burns[token]+=qty
                    if topics[2]==owner and topics[3] in adapters:routed[topics[3]][token]+=qty
                    if topics[3]==owner and topics[2] in adapters:routed[topics[2]][token]-=qty
                    if topics[2] in adapters and topics[3]==bytes(32):adapter_burns[topics[2]][token]+=qty
                    if allow_nested and topics[2]==negative_adapter and topics[3]==neg_risk:
                        forwarded[token]+=qty
                    if allow_nested and topics[2]==neg_risk and topics[3]==bytes(32):
                        adapter_burns[neg_risk][token]+=qty
            if log['address'].lower()==PUSD.lower() and len(topics)==3 and topics[0]==transfer and topics[2]==owner:
                credit+=int.from_bytes(data,'big')
        for adapter,amounts in routed.items():
            for token,qty in amounts.items():
                if qty>0 and adapter_burns[adapter][token]==qty:
                    burns[token]+=qty
                elif (qty>0 and allow_nested and adapter==negative_adapter
                      and forwarded[token]==qty and adapter_burns[neg_risk][token]==qty):
                    burns[token]+=qty
        check=dict(expected=tx['merge_amount'],burns={t:burns[t] for t in tx['merge_tokens']},
                   forwarded={t:forwarded[t] for t in tx['merge_tokens']},credit=credit)
        tx['merge_receipt_check']=check
        if any(burns[t]!=tx['merge_amount'] for t in tx['merge_tokens']) or credit!=tx['merge_amount']:
            raise MergeReceiptMismatch(check)
        tx['gas_pol']=float(Decimal(receipt['gasUsed'])*Decimal(receipt['effectiveGasPrice'])/Decimal(10**18))
        return status

class MergeManager:
    def __init__(self,bot,backend=None):
        self.bot=bot;self.backend=backend;self.last_poll=0.

    def save(self,job):
        self.bot.store.commit('MERGE_JOB',job)

    def busy(self,cid):
        return any(cid in j.get('conditions',[]) and (j['status'] in ('pending','reconciliation') or (j['status']=='waiting' and not j.get('retry_at'))) for j in self.bot.store.state.get('merge_jobs',{}).values())

    def poll(self):
        # Receipts need multiple confirmations, while polling every trading
        # cycle only amplifies Polygon RPC load. A 15 second cadence is enough.
        if time.time()-self.last_poll<15:return
        self.last_poll=time.time()
        for old in list(self.bot.store.state.get('merge_jobs',{}).values()):
            if old['status']!='pending':continue
            job=dict(old);tx=dict(job['tx']);job['tx']=tx
            try:status=self.backend.status(tx)
            except MergeReceiptMismatch as exc:
                job.update(status='reconciliation',tx=tx,error=str(exc),
                           reconciliation_check=exc.check,reconciliation_at=time.time())
                self.save(job)
                raise
            except Exception as exc:
                self.save(job)
                if '429' in str(exc) or 'too many requests' in str(exc).lower():
                    # Honor the host cooldown and avoid another status poll on
                    # each short trading cycle after an RPC rate limit.
                    self.last_poll=time.time()+45
                raise
            else:self.save(job)
            if status=='pending':
                try:self.backend.broadcast(tx)
                finally:self.save(job)
                return
            if status=='failed':job.update(status='failed',tx=None);self.save(job);return
            if tx['stage']=='merge':
                self.bot.store.commit('MERGE_DONE',dict(job,at=time.time()))
                self.bot.gateway.refresh_collateral()
            else:job.update(status='waiting',tx=None);self.save(job)
            return

    def follow(self,holdings,snapshot_at):
        bot=self.bot
        previous=getattr(bot,'busy',False);suspended=getattr(bot,'_source_watch_suspended',False)
        bot.busy=True;bot._source_watch_suspended=True
        try:return self._follow(holdings,snapshot_at)
        finally:bot.busy=previous;bot._source_watch_suspended=suspended

    def _follow(self,holdings,snapshot_at):
        bot=self.bot;now=time.time()
        if snapshot_at is None or not 0<=now-snapshot_at<=180:return
        # Pending transactions are polled by the live cycle. Polling here too
        # races that path and logs the same receipt failure twice.
        # Only one onchain transaction (including redeem) may be signed at once.
        if any(j['status']=='pending' for j in bot.store.state.get('merge_jobs',{}).values()):return
        if any(j.get('tx') and j.get('status')=='pending' for j in bot.store.state.get('redemptions',{}).values()):return
        # Unsigned plans are rebuilt from current holdings after an approval.
        for old in list(bot.store.state.get('merge_jobs',{}).values()):
            if old['status']=='waiting':self.save(dict(old,status='cancelled'))
        by_name=dict(holdings);pairs=collections.defaultdict(list)
        for p in bot.store.opened():pairs[(p.get('event_key'),market_condition(p['condition']))].append(p)
        for (event,cid),ps in pairs.items():
            scale=bot.store.state.get('event_scales',{}).get(event)
            if len(ps)!=2 or not scale or event in bot.store.state.get('manual_event_exits',{}):continue
            metadata=bot.api.market_fresh(ps[0]['condition'])
            ids=metadata.get('clobTokenIds',[])
            if isinstance(ids,str):ids=json.loads(ids)
            if len(ids)!=2 or {p['token'] for p in ps}!=set(map(str,ids)):continue
            leader=scale['source'];factor=scale['factor']
            if leader not in by_name:continue
            if any(getattr(bot,'active',lambda _:[])(p['condition']) or p['condition'] in bot.pending() for p in ps):continue
            if any(b.get('event_key')==event and b['status'] not in ('complete','aborted') for b in bot.store.state.get('event_orders',{}).values()):continue
            sizes={str(p['asset']):float(p['size']) for p in by_name[leader] if market_condition(p['conditionId'])==cid}
            excess=min(p['quantity']-factor*sizes.get(p['token'],0) for p in ps)
            if excess<.01:continue
            wallet=dict(bot.traders)[leader]
            since=max(max(p['opened_at'],p.get('source_check_at',0)) for p in ps)
            # Restrict this query to recent source merges for this market. The
            # API applies both filters before cursor pagination, avoiding a
            # full-history scan every time a live bot reconciles a paired leg.
            events=fetch_activity(bot.api,wallet,cid,snapshot_at,20,
                                  start=max(1,int(since)),activity_type='MERGE')
            merges=[e for e in events if e['type']=='MERGE' and float(e['timestamp'])>=since]
            for e in sorted(merges,key=lambda e:float(e['timestamp'])):
                ident=hashlib.sha256((wallet+cid+json.dumps(e,sort_keys=True)).encode()).hexdigest()
                old=bot.store.state.get('merge_jobs',{}).get(ident)
                if old and (old['status'] in ('done','failed','reconciliation') or old.get('retry_at',0)>now):continue
                qty=math.floor(min(float(e['size'])*factor,excess,min(p['quantity'] for p in ps))*1e6)/1e6
                if qty<.01:continue
                job=dict(id=ident,event_key=event,conditions=[p['condition'] for p in ps],quantity=qty,status='waiting',source=leader)
                self.save(job)
                if self.backend:
                    try:
                        tx=self.backend.prepare(ps,qty)
                        for position in ps:clear_inventory_wait(bot.store,position['condition'])
                        job.update(status='pending',tx=tx);self.save(job)
                        try:self.backend.broadcast(tx)
                        finally:self.save(job)
                    except InventoryWait as exc:
                        # A balance mismatch is a retryable reconciliation state,
                        # not a failed transaction. Keep the source merge task and
                        # its amount so the next fresh chain read can prepare it.
                        retry=dict(job,status='waiting',tx=None,retry_at=time.time()+10,
                                   reason='inventory_wait',inventory=dict(token=exc.token,
                                   expected=exc.expected,actual=exc.actual,operation=exc.operation))
                        self.save(retry)
                        if exc.condition:
                            record_inventory_wait(bot.store,event,exc.condition,exc)
                        continue
                    except Exception:
                        # A saved signed tx is never abandoned or rebuilt.
                        if bot.store.state['merge_jobs'][ident]['status']!='pending':
                            self.save(dict(job,status='waiting',retry_at=now+60))
                        raise
                else:bot.store.commit('MERGE_DONE',job)
                return
