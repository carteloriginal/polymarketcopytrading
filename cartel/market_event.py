"""Market-scoped event basket identities shared with the paper copier."""
import re

_KEY_PREFIX='basket:'
_SEP='|market:'


def market_group_slug(slug):
    value=str(slug or '').strip().lower()
    if not value:return ''
    # Numbered games in one match form one intentional event basket.
    return re.sub(r'(?i)-game-\d+(?=-|$)','',value)


def basket_key(parent_slug,market_slug='',condition=''):
    parent=str(parent_slug or '').strip()
    if parent.startswith('market:') or parent.startswith('combo:'):
        return parent
    group=market_group_slug(market_slug)
    if parent and group:return f'{_KEY_PREFIX}{parent}{_SEP}{group}'
    if condition:return 'market:'+str(condition).split('|',1)[0]
    return parent


def split_basket_key(key):
    value=str(key or '')
    if value.startswith(_KEY_PREFIX) and _SEP in value:
        parent,group=value[len(_KEY_PREFIX):].split(_SEP,1)
        return parent,group
    return value,''


def market_in_basket(market,key):
    _,group=split_basket_key(key)
    if not group:return True
    slug=market.get('slug') or market.get('marketSlug') or ''
    return market_group_slug(slug)==group


def event_markets(metadata,key):
    markets=metadata.get('markets') or []
    _,group=split_basket_key(key)
    if not group:return markets
    return [market for market in markets if market_in_basket(market,key)]


def matches_parent_event(key,configured):
    parent,_=split_basket_key(key)
    return key in configured or parent in configured


def event_is_stopped(key,stops):
    return any(matches_parent_event(key,(stop,)) for stop in stops)
