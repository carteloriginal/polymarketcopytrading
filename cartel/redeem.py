"""Crash-recoverable Polygon redemption for the copy bot's resolved CTF positions.

Direct EOA transactions also support owner-controlled single-owner Safe/proxy
wallets. Gas is paid in POL by the signer. Only fixed official adapters are used.
"""
from __future__ import annotations
from decimal import Decimal
import os
import time
from .http import http_session, configured_proxies
from .requests import RequestControl
from web3 import Web3
from web3.middleware import ExtraDataToPOAMiddleware
from web3.exceptions import TransactionNotFound

CTF='0x4D97DCd97eC945f40cF65F87097ACe5EA0476045'
PUSD='0xC011a7E12a19f7B1f670d46F03B03f3342E82DFB'
STANDARD='0xAdA100Db00Ca00073811820692005400218FcE1f'
NEGATIVE='0xadA2005600Dec949baf300f4C6120000bDB6eAab'
PROXY_FACTORY='0xaB45c5A4B0c941a2F231C04C3f49182e1A254052'
PROXY_CODE_HASH='d21df8dc65880a8606f09fe0ce3df9b8869287ab0b058be05aa9e8af6330a00b'
ZERO='0x'+'00'*20


def abi(name,inputs,outputs=(),view=True):
    return dict(type='function',name=name,stateMutability='view' if view else 'nonpayable',
        inputs=[dict(name='a'+str(i),type=t) for i,t in enumerate(inputs)],
        outputs=[dict(name='r'+str(i),type=t) for i,t in enumerate(outputs)])

CTF_ABI=[abi('balanceOf',['address','uint256'],['uint256']),
    abi('isApprovedForAll',['address','address'],['bool']),
    abi('setApprovalForAll',['address','bool'],view=False),
    abi('payoutDenominator',['bytes32'],['uint256']),abi('payoutNumerators',['bytes32','uint256'],['uint256']),
    abi('getCollectionId',['bytes32','bytes32','uint256'],['bytes32']),
    abi('getPositionId',['address','bytes32'],['uint256'])]
ADAPTER_ABI=[abi('CONDITIONAL_TOKENS',[],['address']),abi('COLLATERAL_TOKEN',[],['address']),
    abi('USDCE',[],['address']),abi('WRAPPED_COLLATERAL',[],['address']),
    abi('redeemPositions',['address','bytes32','bytes32','uint256[]'],view=False)]
SAFE_ABI=[abi('getThreshold',[],['uint256']),abi('isOwner',['address'],['bool']),
    abi('execTransaction',['address','uint256','bytes','uint8','uint256','uint256','uint256','address','address','bytes'],['bool'],False)]
PROXY_ABI=[dict(type='function',name='proxy',stateMutability='payable',outputs=[dict(name='result',type='bytes[]')],
    inputs=[dict(name='calls',type='tuple[]',components=[dict(name='typeCode',type='uint8'),dict(name='to',type='address'),
        dict(name='value',type='uint256'),dict(name='data',type='bytes')])])]


def proxy_address(signer):
    salt=Web3.keccak(bytes.fromhex(signer[2:]))
    return Web3.to_checksum_address(Web3.keccak(b'\xff'+bytes.fromhex(PROXY_FACTORY[2:])+salt+bytes.fromhex(PROXY_CODE_HASH))[-20:])


class ChainRedeemer:
    def __init__(self,wallet,negative_risk,config,w3=None,key=None,signature_type=None):
        self.c=config
        self._last_receipt=None
        request_control=RequestControl()
        self.w3=w3 or Web3(Web3.HTTPProvider(os.environ.get('POLYGON_RPC_URL') or os.environ.get('RPC_URL') or
                                           'https://polygon.drpc.org',request_kwargs=dict(timeout=15,**({'proxies':configured_proxies()} if configured_proxies() else {})),
                                           session=http_session(request_control)))
        # Polygon blocks may carry validator data longer than Ethereum's 32 bytes.
        # Apply before validation, including receipt and deposit-expiry block reads.
        if isinstance(self.w3,Web3) and ExtraDataToPOAMiddleware not in self.w3.middleware_onion:
            self.w3.middleware_onion.inject(ExtraDataToPOAMiddleware,layer=0)
        self.key=key or os.environ['POLYMARKET_PRIVATE_KEY']
        self.signer=self.w3.eth.account.from_key(self.key).address
        self.wallet=Web3.to_checksum_address(wallet)
        self.signature_type=int(os.environ.get('POLYMARKET_SIGNATURE_TYPE','0') if signature_type is None else signature_type)
        self.negative_risk=negative_risk
        self.ctf=self.w3.eth.contract(address=CTF,abi=CTF_ABI)
        self.validated=False

    def preflight(self):
        if self.w3.eth.chain_id!=137:raise ValueError('Auto redeem requires Polygon chain 137')
        if self.signature_type==0:
            if self.signer.lower()!=self.wallet.lower():raise ValueError('EOA funder must equal signer for redeem')
        elif self.signature_type==1:
            if proxy_address(self.signer).lower()!=self.wallet.lower():raise ValueError('Proxy funder does not match signer-derived wallet')
            if not self.w3.eth.get_code(self.wallet):raise ValueError('Proxy wallet is not deployed')
        elif self.signature_type==2:
            safe=self.w3.eth.contract(address=self.wallet,abi=SAFE_ABI)
            if safe.functions.getThreshold().call()!=1 or not safe.functions.isOwner(self.signer).call():
                raise ValueError('Auto redeem requires a Safe with threshold 1 and this signer as owner')
        elif self.signature_type==3:
            result=self.deposit_executor().preflight()
            self.validated=True
            return result
        else:raise ValueError('Unsupported signature type')
        native=self.w3.eth.get_balance(self.signer)
        if native<=0:raise ValueError('Auto redeem: fund signer '+self.signer+' with POL for gas (not the proxy/Safe address)')
        self.validated=True
        return dict(signer=self.signer,wallet=self.wallet,gas_pol=float(Decimal(native)/Decimal(10**18)))

    def inspect(self,pos):
        if not self.validated:self.preflight()
        from .identity import market_condition
        cid=bytes.fromhex(market_condition(pos['condition']).removeprefix('0x'))
        if len(cid)!=32:raise ValueError('Auto redeem supports 32-byte CTF condition IDs only')
        neg=self.negative_risk(pos['token'])
        if not isinstance(neg,bool):raise ValueError('Unknown negative-risk market type')
        target=NEGATIVE if neg else STANDARD
        adapter=self.w3.eth.contract(address=Web3.to_checksum_address(target),abi=ADAPTER_ABI)
        if adapter.functions.CONDITIONAL_TOKENS().call().lower()!=CTF.lower() or adapter.functions.COLLATERAL_TOKEN().call().lower()!=PUSD.lower():
            raise ValueError('Unexpected redemption adapter deployment')
        underlying=(adapter.functions.WRAPPED_COLLATERAL() if neg else adapter.functions.USDCE()).call()
        ids=[]
        for i in (1,2):
            collection=self.ctf.functions.getCollectionId(bytes(32),cid,i).call()
            ids.append(self.ctf.functions.getPositionId(underlying,collection).call())
        if int(pos['token']) not in ids:raise ValueError('Token does not match adapter/condition; refusing redemption')
        balances=[self.ctf.functions.balanceOf(self.wallet,i).call() for i in ids]
        index=ids.index(int(pos['token']))
        # Adapters pull BOTH sides; do not touch another strategy's inventory.
        if balances[1-index]>0:raise ValueError('Opposite token held outside this position; redeem skipped')
        expected=int(Decimal(str(pos['quantity']))*1_000_000)
        if balances[index]>expected+2:raise ValueError('Additional external token balance; redeem skipped')
        denom=self.ctf.functions.payoutDenominator(cid).call()
        numerator=self.ctf.functions.payoutNumerators(cid,index).call() if denom else 0
        if balances[index] and (not denom or not numerator):raise ValueError('Winning payout not finalized on chain')
        approved=self.ctf.functions.isApprovedForAll(self.wallet,Web3.to_checksum_address(target)).call()
        return dict(adapter=target,approved=approved,balance=balances[index],
                    expected_payout=balances[index]*numerator//denom if denom else 0)

    def build(self,pos,info,stage):
        adapter=Web3.to_checksum_address(info['adapter'])
        if adapter.lower() not in (STANDARD.lower(),NEGATIVE.lower()):raise ValueError('Unapproved redeem target')
        if stage in ('approve','revoke'):
            target=CTF;data=self.ctf.encode_abi('setApprovalForAll',args=[adapter,stage=='approve'])
        elif stage=='redeem':
            target=adapter
            contract=self.w3.eth.contract(address=adapter,abi=ADAPTER_ABI)
            from .identity import market_condition
            data=contract.encode_abi('redeemPositions',args=[PUSD,bytes(32),bytes.fromhex(market_condition(pos['condition'])[2:]),[1,2]])
        else:raise ValueError('Invalid redemption stage')
        return self.sign_call(target,data,stage)

    def deposit_executor(self):
        if not hasattr(self,'_deposit'):
            from .deposit import DepositExecutor
            self._deposit=DepositExecutor(self)
        return self._deposit

    def sign_call(self,target,data,stage):
        if self.signature_type==3:return self.deposit_executor().prepare(target,data,stage)
        if self.signature_type==1:
            proxy=self.w3.eth.contract(address=PROXY_FACTORY,abi=PROXY_ABI)
            data=proxy.encode_abi('proxy',args=[[(1,target,0,data)]])
            target=PROXY_FACTORY
        elif self.signature_type==2:
            safe=self.w3.eth.contract(address=self.wallet,abi=SAFE_ABI)
            # Safe approved-hash signature: accepted only because tx sender is this owner.
            signature=bytes.fromhex(self.signer[2:]).rjust(32,b'\0')+bytes(32)+b'\x01'
            data=safe.encode_abi('execTransaction',args=[target,0,data,0,0,0,0,ZERO,ZERO,signature])
            target=self.wallet
        tx={'from':self.signer,'to':Web3.to_checksum_address(target),'data':data,'value':0,'chainId':137}
        # Safe can return false despite a successful outer transaction. Preflight the inner call too.
        result=self.w3.eth.call(tx)
        if self.signature_type==2 and int.from_bytes(result,'big')!=1:raise ValueError('Safe redeem call would fail')
        latest=self.w3.eth.get_transaction_count(self.signer,'latest')
        nonce=self.w3.eth.get_transaction_count(self.signer,'pending')
        if nonce!=latest:raise ValueError('Signer has another pending transaction; redeem waits to avoid nonce races')
        gas=int(self.w3.eth.estimate_gas(tx)*1.2)+10000
        price=int(self.w3.eth.gas_price*1.2)
        cap=int(Decimal(str(self.c['redeem_max_gas_pol']))*10**18)
        if gas*price>cap:raise ValueError('Redeem gas estimate exceeds redeem_max_gas_pol; waiting')
        if self.w3.eth.get_balance(self.signer)<gas*price:raise ValueError('Insufficient signer POL for redeem gas')
        tx.update(nonce=nonce,gas=gas,gasPrice=price)
        signed=self.w3.eth.account.sign_transaction(tx,self.key)
        return dict(hash=Web3.to_hex(signed.hash),raw=Web3.to_hex(signed.raw_transaction),nonce=nonce,
                    stage=stage,gas=gas,gas_price=price,created_at=time.time(),signer=self.signer)

    def broadcast(self,tx):
        if tx.get('executor')=='deposit':return self.deposit_executor().broadcast(tx)
        try:
            result=self.w3.eth.send_raw_transaction(tx['raw'])
            if Web3.to_hex(result).lower()!=tx['hash'].lower():raise ValueError('Redeem transaction hash mismatch')
        except ValueError as exc:
            # Already-known / mined after a lost response is reconciled by receipt, never a new nonce.
            if not any(x in str(exc).lower() for x in ('already known','nonce too low')):raise

    def status(self,tx):
        self._last_receipt=None
        deposit=tx.get('executor')=='deposit'
        if deposit:
            status=self.deposit_executor().status(tx)
            if status!='chain':return status
        try:receipt=self.w3.eth.get_transaction_receipt(tx['hash'])
        except TransactionNotFound:
            if deposit:return 'pending'
            if self.w3.eth.get_transaction_count(self.signer,'latest')>tx['nonce']:
                raise ValueError('Redeem nonce consumed by another transaction; manual reconciliation required')
            return 'pending'
        block=self.w3.eth.get_block(receipt['blockNumber'])
        if block['hash']!=receipt['blockHash']:return 'pending'
        if self.w3.eth.block_number-receipt['blockNumber']+1<self.c['redeem_confirmations']:return 'pending'
        if receipt['status']!=1:return 'failed'
        if self.signature_type==2:
            failed=Web3.keccak(text='ExecutionFailure(bytes32,uint256)')
            if any(x['address'].lower()==self.wallet.lower() and x['topics'] and x['topics'][0]==failed for x in receipt['logs']):
                return 'failed'
        self._last_receipt=receipt
        return 'confirmed'


class RedemptionManager:
    def __init__(self,store,backend,config):
        self.store=store;self.backend=backend;self.c=config;self.last=0

    def save(self,job,**updates):
        job=dict(job,**updates);self.store.commit('LIVE_REDEEM',job);return job

    def tick(self):
        if time.time()-self.last<self.c['redeem_interval_seconds']:return
        self.last=time.time()
        if getattr(self.backend,'validated',True) is False:
            self.backend.preflight()
        jobs=self.store.state.get('redemptions',{})
        # A single signed transaction at a time protects the signer's nonce across markets.
        pending=next((j for j in jobs.values() if j.get('tx') and j['status']=='pending'),None)
        if pending:
            tx=pending['tx'];status=self.backend.status(tx)
            if status=='pending':self.backend.broadcast(tx);return
            history=pending.get('transactions',[])+[dict(tx,status=status)]
            failed=pending.get('failures',0)+(status=='failed')
            updates=dict(tx=None,transactions=history,failures=failed,status='waiting',retry_at=0)
            if status=='failed':
                updates.update(status='blocked' if failed>=self.c['redeem_max_failures'] else 'waiting',
                               retry_at=time.time()+300,error='Redemption transaction reverted')
            elif tx['stage']=='revoke':updates['needs_revoke']=False
            elif tx['stage']=='redeem':updates['redeem_confirmed']=True
            self.save(pending,**updates)
            return status=='confirmed' and tx['stage']=='redeem'
        for pos in self.store.state['positions'].values():
            if pos.get('status')!='settled' or not pos.get('redemption_required'):continue
            cid=pos['condition'];job=jobs.get(cid,dict(condition=cid,status='waiting',failures=0))
            if job['status'] in ('done','blocked') or job.get('retry_at',0)>time.time():continue
            try:
                info=self.backend.inspect(pos)
                if info['balance']==0:
                    if job.get('needs_revoke') and info['approved']:stage='revoke'
                    else:
                        self.save(job,status='done',completed_at=time.time(),tx=None)
                        continue
                elif job.get('redeem_confirmed'):
                    raise ValueError('Confirmed redeem but inventory remains; waiting for RPC reconciliation')
                elif not info['approved']:stage='approve'
                else:stage='redeem'
                tx=self.backend.build(pos,info,stage)
                job=self.save(job,status='pending',tx=tx,adapter=info['adapter'],
                              needs_revoke=job.get('needs_revoke',False) or stage=='approve')
                self.backend.broadcast(tx)
                return
            except Exception as exc:
                # If broadcasting failed, the saved signed tx MUST remain pending.
                current=self.store.state.get('redemptions',{}).get(cid,job)
                self.save(current,error=str(exc)[:240],retry_at=time.time()+300)
                raise
