"""Deposit wallet batch transport, following Polymarket builder-relayer-client.
Signed requests are journalled by the caller before POST; retries reuse nonce/signature.
Sources: src/builder/deposit-wallet.ts, src/builder/derive.ts, src/config/index.ts.
"""
import json
import os
import time
from eth_abi import encode
from eth_account.messages import encode_typed_data
from web3 import Web3
from .http import http_session

FACTORY='0x00000000000Fb5C9ADea0298D729A0CB3823Cc07'
IMPLEMENTATION='0x58CA52ebe0DadfdF531Cde7062e76746de4Db1eB'
URL='https://relayer-v2.polymarket.com'


def derive(owner, implementation=IMPLEMENTATION, beacon=False):
    args=encode(['address','bytes32'],[FACTORY,bytes.fromhex(owner[2:]).rjust(32,b'\0')])
    if beacon:
        prefix=0x6100523d8160233d3973
        chunks=['60195155f3363d3d373d3d363d602036600436635c60da',
                '1b60e01b36527fa3f0ad74e5423aebfd80d3ef4346578335a9a72aeaee59ff6c',
                'b3582b35133d50545afa5036515af43d6000803e604d573d6000fd5b3d6000f3']
    else:
        prefix=0x61003d3d8160233d3973
        chunks=['6009','5155f3363d3d373d3d363d7f360894a13ba1a3210667c828492db98dca3e2076',
                'cc3735a920a3ca505d382bbc545af43d6000803e6038573d6000fd5b3d6000f3']
    code=(prefix+(len(args)<<56)).to_bytes(10,'big')+bytes.fromhex(implementation[2:])+bytes.fromhex(''.join(chunks))+args
    return Web3.to_checksum_address(Web3.keccak(b'\xff'+bytes.fromhex(FACTORY[2:])+Web3.keccak(args)+Web3.keccak(code))[-20:])


class DepositRejected(ValueError):
    pass


class DepositExecutor:
    def __init__(self,chain):
        self.chain=chain;self.session=http_session()

    def credentials(self):
        names=('POLYMARKET_BUILDER_API_KEY','POLYMARKET_BUILDER_SECRET','POLYMARKET_BUILDER_PASSPHRASE')
        creds=[os.environ.get(k,'') for k in names]
        if not all(creds):raise ValueError('Deposit MERGE requires Builder credentials; run python -m cartel.builder_setup')
        return creds

    def preflight(self):
        self.credentials();c=self.chain
        if not c.w3.eth.get_code(c.wallet):raise ValueError('Deposit wallet is not deployed')
        expected=derive(c.signer)
        if expected.lower()!=c.wallet.lower():
            # Official factory beacon selector; only accept its deterministic wallet.
            raw=c.w3.eth.call({'to':FACTORY,'data':bytes.fromhex('49493a4d')})
            if len(raw)!=32 or not any(raw):raise ValueError('Deposit funder does not match signer-derived wallet')
            expected=derive(c.signer,Web3.to_checksum_address(bytes(raw)[-20:]),beacon=True)
            if expected.lower()!=c.wallet.lower():raise ValueError('Deposit funder does not match signer-derived wallet')
        return dict(signer=c.signer,wallet=c.wallet,gas_pol=0.,executor='deposit-relayer')

    def request(self,method,path,*,params=None,body=None):
        from py_clob_client_v2.signing.hmac import build_hmac_signature
        key,secret,phrase=self.credentials();stamp=str(int(time.time()))
        headers={'POLY_BUILDER_API_KEY':key,'POLY_BUILDER_PASSPHRASE':phrase,
                 'POLY_BUILDER_TIMESTAMP':stamp,
                 'POLY_BUILDER_SIGNATURE':build_hmac_signature(secret,stamp,method,path,body)}
        if body is not None:headers['Content-Type']='application/json'
        response=self.session.request(method,URL+path,params=params,data=body,headers=headers,timeout=15)
        if response.status_code>=400:
            error=DepositRejected if response.status_code in (400,401,403,422) else ValueError
            raise error('Deposit relayer HTTP '+str(response.status_code)+'; check Builder access and runtime status')
        return response.json()

    def prepare(self,target,data,stage):
        c=self.chain
        nonce=str(self.request('GET','/nonce',params={'address':c.signer,'type':'WALLET'})['nonce'])
        deadline=str(int(time.time())+600)
        calls=[dict(target=Web3.to_checksum_address(target),value='0',data=data)]
        types={'Call':[dict(name='target',type='address'),dict(name='value',type='uint256'),dict(name='data',type='bytes')],
               'Batch':[dict(name='wallet',type='address'),dict(name='nonce',type='uint256'),dict(name='deadline',type='uint256'),dict(name='calls',type='Call[]')]}
        message=encode_typed_data(full_message={'types':dict(types,EIP712Domain=[dict(name='name',type='string'),dict(name='version',type='string'),dict(name='chainId',type='uint256'),dict(name='verifyingContract',type='address')]),
            'primaryType':'Batch','domain':dict(name='DepositWallet',version='1',chainId=137,verifyingContract=c.wallet),
            'message':dict(wallet=c.wallet,nonce=int(nonce),deadline=int(deadline),calls=calls)})
        sig=c.w3.eth.account.sign_message(message,c.key).signature
        payload=dict(type='WALLET',**{'from':c.signer},to=FACTORY,nonce=nonce,signature=Web3.to_hex(sig),
                     depositWalletParams=dict(depositWallet=c.wallet,deadline=deadline,calls=calls))
        return dict(executor='deposit',stage=stage,nonce=int(nonce),deadline=int(deadline),signer=c.signer,
                    wallet=c.wallet,created_at=time.time(),request=payload)

    def find(self,tx):
        rows=self.request('GET','/transaction',params={'id':tx['relayer_id']}) if tx.get('relayer_id') else self.request('GET','/transactions')
        if not isinstance(rows,list):raise ValueError('Invalid deposit relayer history response')
        matches=[r for r in rows if str(r.get('nonce'))==str(tx['nonce']) and r.get('from','').lower()==tx['signer'].lower()
                 and r.get('proxyAddress','').lower()==tx['wallet'].lower() and r.get('type')=='WALLET']
        if len(matches)>1:raise ValueError('Ambiguous deposit relayer nonce; retaining reservation')
        if matches:
            row=matches[0];tx['relayer_id']=row['transactionID']
            if row.get('transactionHash'):tx['hash']=row['transactionHash']
            return row

    def broadcast(self,tx):
        if self.find(tx):return
        if time.time()>tx['deadline']:return
        body=json.dumps(tx['request'],separators=(',',':'))
        try:result=self.request('POST','/submit',body=body)
        except DepositRejected:
            tx['relay_rejected']=True
            raise
        tx['relayer_id']=result['transactionID']
        if result.get('transactionHash'):tx['hash']=result['transactionHash']

    def status(self,tx):
        if tx.get('relay_rejected'):return 'failed'
        row=self.find(tx)
        if row and row.get('state') in ('STATE_FAILED','STATE_INVALID'):return 'failed'
        if tx.get('hash'):return 'chain' # Caller verifies confirmations and receipt amounts.
        if not row and time.time()>tx['deadline']+120:
            from .redeem import abi
            wallet=self.chain.w3.eth.contract(address=tx['wallet'],abi=[abi('nonce',[],['uint256'])])
            nonce=wallet.functions.nonce().call()
            block=self.chain.w3.eth.get_block('latest')
            if nonce==tx['nonce'] and block['timestamp']>tx['deadline']+120:return 'failed'
            raise ValueError('Deposit request expired without confirmed status; retaining reservation')
        return 'pending'
