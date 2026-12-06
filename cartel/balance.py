"""Small shared registry for balances of currently running LIVE instances."""
import fcntl
import json
import os
import time
from .paths import LOGS_DIR


ACTIVE_SECONDS=300
SOURCE_ACTIVE_SECONDS=300


def _registry_path(config):
    return LOGS_DIR/'live-balances.json'


def _source_registry_path(config):
    return LOGS_DIR/'active-copy-sources.json'


def _load(path):
    try:
        value=json.loads(path.read_text())
        return value if isinstance(value,dict) and isinstance(value.get('instances'),dict) else {'instances':{}}
    except (OSError,ValueError,TypeError):
        return {'instances':{}}


def update_live_balance(config, balance, balance_at=None):
    """Publish this LIVE process heartbeat and its latest known account value.

    ``balance=None`` is a heartbeat only and preserves the last published value.
    Callers restoring a cached value can pass its original ``balance_at`` so a
    process heartbeat never makes an old valuation look newly reconciled.
    """
    path=_registry_path(config)
    if path is None:return
    now=time.time()
    label=f"INSTANCE-{config.get('instance_no',1)}"
    path.parent.mkdir(parents=True,exist_ok=True)
    lock_path=path.with_suffix(path.suffix+'.lock')
    with lock_path.open('a+') as lock:
        fcntl.flock(lock,fcntl.LOCK_EX)
        data=_load(path);instances=data['instances']
        previous=instances.get(label,{})
        if balance is None:
            value=previous.get('balance')
            value_at=previous.get('balance_at')
        else:
            value=float(balance)
            try:value_at=float(balance_at) if balance_at is not None else now
            except (TypeError,ValueError):value_at=now
        instances[label]={'balance':value,'balance_at':value_at,'seen_at':now}
        retained={}
        for key,item in instances.items():
            try:
                if isinstance(item,dict) and now-float(item.get('seen_at',0))<86400:
                    retained[key]=item
            except (TypeError,ValueError):
                continue
        instances=retained
        data={'version':1,'instances':instances}
        temp=path.with_name(path.name+f'.{os.getpid()}.tmp')
        with temp.open('w') as output:
            json.dump(data,output,separators=(',',':'))
            output.flush();os.fsync(output.fileno())
        os.replace(temp,path)
        fcntl.flock(lock,fcntl.LOCK_UN)


def total_live_balance(config, now=None):
    """Return total for active LIVE instances, or None while any is unknown."""
    path=_registry_path(config)
    if path is None or not path.exists():return None
    now=time.time() if now is None else now
    lock_path=path.with_suffix(path.suffix+'.lock')
    try:
        with lock_path.open('a+') as lock:
            fcntl.flock(lock,fcntl.LOCK_SH)
            instances=_load(path)['instances']
            active=[]
            for item in instances.values():
                try:
                    if isinstance(item,dict) and 0<=now-float(item.get('seen_at',0))<=ACTIVE_SECONDS:
                        active.append(item)
                except (TypeError,ValueError):
                    continue
            fcntl.flock(lock,fcntl.LOCK_UN)
    except (OSError,TypeError,ValueError):
        return None
    if not active:return None
    try:
        # A live bot refreshes seen_at even while its account endpoint is
        # temporarily unavailable. Keep the last known value visible during
        # that outage; only the heartbeat determines whether the bot is active.
        # Trading still requires a fresh successful account reconciliation.
        if any(item.get('balance') is None or item.get('balance_at') is None for item in active):return None
        return sum(float(item['balance']) for item in active)
    except (TypeError,ValueError):
        return None


def _load_source_registry(path):
    if not path.exists():return {'instances':{}}
    try:
        value=json.loads(path.read_text())
        return value if isinstance(value,dict) and isinstance(value.get('instances'),dict) else None
    except (OSError,ValueError,TypeError):
        return None


def source_instance_key(config):
    """Stable key that distinguishes each licensed bot instance."""
    return f"INSTANCE-{config.get('instance_no',1)}:live"


def update_active_copy_sources(config, sources):
    """Publish wallets exclusively assigned to this bot, with a process heartbeat.

    The live copier publishes only the source assigned to this instance.
    """
    path=_source_registry_path(config)
    if path is None:return
    now=time.time();key=source_instance_key(config)
    records=[]
    for name,wallet in sources:
        wallet=str(wallet or '').strip().lower()
        if len(wallet)==42 and wallet.startswith('0x'):
            records.append({'name':str(name),'wallet':wallet})
    path.parent.mkdir(parents=True,exist_ok=True)
    lock_path=path.with_suffix(path.suffix+'.lock')
    with lock_path.open('a+') as lock:
        fcntl.flock(lock,fcntl.LOCK_EX)
        registry=_load_source_registry(path)
        if registry is None:raise ValueError('active copy source registry is unreadable')
        instances=registry['instances']
        instances[key]={'seen_at':now,'mode':'live',
                        'sources':records}
        retained={}
        for instance,value in instances.items():
            try:
                if isinstance(value,dict) and now-float(value.get('seen_at',0))<86400:
                    retained[instance]=value
            except (TypeError,ValueError):
                continue
        instances=retained
        temp=path.with_name(path.name+f'.{os.getpid()}.tmp')
        with temp.open('w') as output:
            json.dump({'version':1,'instances':instances},output,separators=(',',':'))
            output.flush();os.fsync(output.fileno())
        os.replace(temp,path)
        fcntl.flock(lock,fcntl.LOCK_UN)


def active_copy_source_wallets(config, now=None):
    """Return actively claimed wallets owned by other bot instances."""
    path=_source_registry_path(config)
    if path is None or not path.exists():return {}
    now=time.time() if now is None else now
    own=source_instance_key(config);lock_path=path.with_suffix(path.suffix+'.lock')
    try:
        with lock_path.open('a+') as lock:
            fcntl.flock(lock,fcntl.LOCK_SH)
            registry=_load_source_registry(path)
            if registry is None:return None
            instances=registry['instances']
            claims={}
            for key,item in instances.items():
                if key==own or not isinstance(item,dict):continue
                try:
                    if not 0<=now-float(item.get('seen_at',0))<=SOURCE_ACTIVE_SECONDS:continue
                except (TypeError,ValueError):continue
                for record in item.get('sources',[]):
                    if isinstance(record,dict):
                        wallet=str(record.get('wallet','')).lower()
                        if wallet:claims[wallet]=key
            fcntl.flock(lock,fcntl.LOCK_UN)
            return claims
    except (OSError,TypeError,ValueError):
        # Signal an unavailable registry so callers can pause new entries;
        # otherwise two bots could silently claim the same trader.
        return None
