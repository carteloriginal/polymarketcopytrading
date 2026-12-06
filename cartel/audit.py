"""Read-only audit of downloaded runtime logs and saved reconciliation targets.

Run: python -m cartel.audit --logs /path/to/logs
Never constructs a gateway, reads .env, or sends orders.
"""
import argparse
from collections import Counter
import json
from pathlib import Path
from .reconcile import event_diagnostics

PATTERNS={
    'local_request_budget_busy':'Local public API request budget busy',
    'ratio_mismatch':'event_ratio_mismatch',
    'event_incomplete':'event_incomplete',
    'balance_block':'event_balance',
    'source_snapshot_differs':'source_snapshot_differs',
    'inventory_wait':'event_inventory_wait',
    'connection_refused':'Connection refused',
    'depth_changed':'depth changed',
    'read_timeout':'timed out',
    'signer_mismatch':'the order signer address has to be',
}


def audit(root):
    result={}
    for folder in sorted(Path(root).iterdir()):
        if not folder.is_dir():continue
        files=sorted(folder.glob('runtime.log*'))
        if not files:continue
        counts=Counter();lines=0;first=None;last=None
        for path in files:
            with path.open(errors='replace') as stream:
                for line in stream:
                    lines+=1
                    if len(line)>23 and line[:4].isdigit() and line[4]=='-':
                        stamp=line[:23]
                        first=min(first,stamp) if first else stamp
                        last=max(last,stamp) if last else stamp
                    for name,pattern in PATTERNS.items():
                        if pattern.lower() in line.lower():counts[name]+=1
        entry=dict(files=len(files),lines=lines,first=first,last=last,
                   occurrences=dict(counts))
        journal_counts=Counter();bad_lines=0
        for journal in sorted(folder.glob('trades.jsonl*')):
            with journal.open(errors='replace') as stream:
                for line in stream:
                    try: journal_counts[json.loads(line).get('type','unknown')]+=1
                    except (ValueError,AttributeError):bad_lines+=1
        entry['journal_records']=dict(journal_counts)
        entry['journal_invalid_lines']=bad_lines
        state_path=folder/'state.json'
        if state_path.exists():
            try:
                state=json.loads(state_path.read_text())
                entry['events']=event_diagnostics(state)
                entry['cash']=state.get('cash')
            except (ValueError,KeyError,TypeError) as exc:
                entry['state_error']=str(exc)
        result[folder.name]=entry
    return result


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--logs',required=True)
    args=parser.parse_args()
    print(json.dumps(audit(args.logs),indent=2,ensure_ascii=False))


if __name__=='__main__':main()
