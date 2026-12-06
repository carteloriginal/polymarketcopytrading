"""Explicitly rebind a never-traded LIVE state after correcting FUNDER."""
import argparse
import os
import shutil
import time
from pathlib import Path
from .cli import _load_project_env
from .copy import load_settings, instance_lock
from .live import Gateway, LiveStore
from .api import PublicAPI
from .paths import LOGS_DIR


def validate_empty(state, old_wallet):
    if state.get('live_wallet')!=old_wallet.lower():
        raise ValueError('Saved wallet does not match --from-wallet')
    if state.get('positions') or state.get('pending') or state.get('realized',0):
        raise ValueError('State has positions, pending trades or realized results; migration refused')
    for order in state.get('live_orders',{}).values():
        if (not order.get('done') or not order.get('rejected') or order.get('fills')
                or order.get('accounted') or order.get('confirmation_pending')
                or 'maker address not allowed' not in order.get('error','')):
            raise ValueError('Order is not a confirmed unfilled maker-address rejection')
    if any(e.get('status')!='aborted' for e in state.get('event_orders',{}).values()):
        raise ValueError('Unfinished event exists; migration refused')


def validate_execution_history(state, trades):
    """Historical unrelated executions do not belong to this empty journal."""
    order_ids={str(k).lower() for k in state.get('live_orders',{})}
    for trade in trades:
        if not isinstance(trade,dict):raise ValueError('Invalid execution response')
        ids={str(trade.get('taker_order_id','')).lower()}
        makers=trade.get('maker_orders',[])
        if not isinstance(makers,list) or any(not isinstance(m,dict) for m in makers):
            raise ValueError('Invalid maker execution response')
        ids.update(str(m.get('order_id','')).lower() for m in makers)
        if not ids-{""}:raise ValueError('Execution has no order identity; migration refused')
        status=str(trade.get('status','')).upper().removeprefix('TRADE_STATUS_')
        if status not in ('CONFIRMED','FAILED'):
            raise ValueError('Unsettled exchange execution; retry after settlement')
        if order_ids.intersection(ids) and status!='FAILED':
            raise ValueError('Execution matches a bot order; migration refused')


def main():
    _load_project_env();os.umask(0o077)
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--config',required=True)
    parser.add_argument('--from-wallet',required=True)
    args=parser.parse_args()
    c=load_settings(Path(args.config))
    with instance_lock(LOGS_DIR):
        store=LiveStore(LOGS_DIR,0)
        validate_empty(store.state,args.from_wallet)
        gateway=Gateway()
        if gateway.wallet==args.from_wallet.lower():raise ValueError('FUNDER has not changed')
        if gateway.client.get_address().lower()!=args.from_wallet.lower():
            raise ValueError('Previous wallet is not this signer; migration refused')
        if gateway.open_orders():raise ValueError('Exchange has open orders; migration refused')
        trades=gateway.account_trades(0)
        validate_execution_history(store.state,trades)
        for oid in store.state.get('live_orders',{}):
            if gateway.order(oid) is not None:
                raise ValueError('Rejected bot order exists on exchange; reconciliation required: '+oid)
        api=PublicAPI()
        try:
            for wallet in (args.from_wallet.lower(),gateway.wallet):
                if api.positions(wallet):raise ValueError('Wallet has positions; migration refused')
        finally:api.session.close()
        root=LOGS_DIR;backup=root.with_name(root.name+'.before-rebind-'+str(time.time_ns()))
        shutil.copytree(root,backup)
        store.commit('LIVE_BIND',dict(wallet=gateway.wallet))
        store.save()
        print(f'Checked {len(trades)} historical executions; no successful bot executions found.')
        print(f'State rebound: {args.from_wallet.lower()} -> {gateway.wallet}')
        print(f'Backup: {backup}. No orders submitted. Signature type compatibility is not verified.')

if __name__=='__main__':main()
