"""Create dedicated builder credentials, store locally, never print their values."""
from pathlib import Path
import os
from dotenv import load_dotenv,set_key


def main():
    path=Path.cwd()/'.env'
    if not path.is_file():raise SystemExit('Run from bot directory containing .env')
    load_dotenv(path,override=True)
    import argparse
    parser=argparse.ArgumentParser()
    parser.add_argument('--check',action='store_true')
    args=parser.parse_args()
    if args.check:
        from .live import Gateway
        from .merge import ChainMerger
        gateway=Gateway()
        backend=ChainMerger(gateway.wallet,gateway.client.get_neg_risk,{'redeem_max_gas_pol':.1,'redeem_confirmations':12})
        info=backend.preflight()
        if backend.signature_type==3:backend.deposit_executor().request('GET','/transactions')
        print('MERGE preflight OK; executor='+str(info.get('executor','onchain'))+'; no transaction submitted')
        return
    if (path.parent/'.builder-credentials.env').exists():
        raise SystemExit('Backup credentials already exist; recover them locally instead of creating another key')
    names=('POLYMARKET_BUILDER_API_KEY','POLYMARKET_BUILDER_SECRET','POLYMARKET_BUILDER_PASSPHRASE')
    if any(os.environ.get(k) for k in names):
        raise SystemExit('Builder settings already present; not overwriting. Check all three fields locally.')
    from .live import Gateway
    gateway=Gateway()
    result=gateway.client.create_builder_api_key()
    values=[result.get(k) for k in ('key','secret','passphrase')]
    if not all(isinstance(v,str) and v for v in values):raise SystemExit('Builder response incomplete; values not printed')
    # Save a recoverable credential file before editing .env. Never send these to chat.
    backup=path.parent/'.builder-credentials.env'
    fd=os.open(backup,os.O_WRONLY|os.O_CREAT|os.O_EXCL,0o600)
    with os.fdopen(fd,'w') as out:
        for name,value in zip(names,values):out.write(name+'='+value+'\n')
        out.flush();os.fsync(out.fileno())
    os.chmod(path,0o600)
    for name,value in zip(names,values):set_key(str(path),name,value)
    print('Builder credentials created and saved in .env (backup: .builder-credentials.env). No orders submitted.')


if __name__=='__main__':main()
