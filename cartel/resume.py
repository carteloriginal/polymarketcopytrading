"""Explicitly resume one manually stopped event. Run while the copier is stopped."""
import argparse
from .copy import instance_lock
from .live import LiveStore
from .paths import LOGS_DIR


def resume(store,event):
    if event not in store.state.get('manual_event_exits',{}):raise ValueError('No manual event stop found')
    if event not in store.state.get('event_scales',{}):raise ValueError('No source sizing for event')
    if any(not o.get('done') and o.get('row',{}).get('event_key')==event for o in store.state.get('live_orders',{}).values()):
        raise ValueError('Unresolved event order; reconcile it before resuming')
    store.commit('RESUME_EVENT',dict(event_key=event))
    store.save()

if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('event')
    args=parser.parse_args()
    with instance_lock(LOGS_DIR):resume(LiveStore(LOGS_DIR,0),args.event)
    print('Event resumed for 15 minutes; live source, price and budget checks still required.')
