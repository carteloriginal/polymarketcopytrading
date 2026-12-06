"""Read and validate paginated Polymarket activity for one wallet and market."""
import json

from .api import DATA, number


def fetch_activity(api, wallet, condition, end, max_pages):
    # Identical fills can be separate executions within a transaction. Never
    # deduplicate cash flows. Retry a boundary collision with a shifted page size.
    try:return _fetch_activity(api,wallet,condition,end,max_pages,500)
    except ValueError as exc:
        if 'Duplicate activity across pages' not in str(exc):raise
        return _fetch_activity(api,wallet,condition,end,max_pages,499)


def _fetch_activity(api, wallet, condition, end, max_pages, page_size):
    rows=[];cursor=None;seen=set();records=set()
    for _ in range(max_pages):
        params=dict(user=wallet,condition=condition,start=1,end=int(end),limit=page_size)
        if cursor:params['cursor']=cursor
        response=api.get(DATA,'/v2/activity',**params)
        if not isinstance(response,dict) or not isinstance(response.get('data'),list):
            raise ValueError('Invalid activity response: expected object with data list')
        page_records=set()
        for row in response['data']:
            if not isinstance(row,dict):raise ValueError('Invalid activity row: expected object')
            if str(row.get('proxy_wallet','')).lower()!=wallet.lower() or row.get('condition_id')!=condition:
                raise ValueError('Activity identity mismatch')
            key=json.dumps(row,sort_keys=True)
            if key in records:raise ValueError('Duplicate activity across pages; retry')
            page_records.add(key);rows.append(row)
        records.update(page_records)
        paging=response['pagination']
        if not paging['has_more']:return rows
        cursor=paging.get('next_cursor')
        if not cursor or cursor in seen:raise ValueError('Invalid activity cursor')
        seen.add(cursor)
    raise ValueError('Incomplete activity history')
