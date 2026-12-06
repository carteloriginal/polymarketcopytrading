"""Instance market filters using category definitions from the control plane."""
from __future__ import annotations

import re


SHORT_CRYPTO_INTERVALS = ('5m', '15m', '1h', '4h')

_SHORT_INTERVALS = (
    ('5m', re.compile(r'(?:^|[^a-z0-9])5\s*(?:m|min|mins|minute|minutes)(?:$|[^a-z0-9])|(?:^|-)5m(?:-|$)', re.I)),
    ('15m', re.compile(r'(?:^|[^a-z0-9])15\s*(?:m|min|mins|minute|minutes)(?:$|[^a-z0-9])|(?:^|-)15m(?:-|$)', re.I)),
    ('1h', re.compile(r'(?:^|[^a-z0-9])(?:1\s*(?:h|hr|hour|hours)|60\s*(?:m|min|minute|minutes))(?:$|[^a-z0-9])|(?:^|-)1h(?:-|$)', re.I)),
    ('4h', re.compile(r'(?:^|[^a-z0-9])(?:4\s*(?:h|hr|hour|hours)|240\s*(?:m|min|minute|minutes))(?:$|[^a-z0-9])|(?:^|-)4h(?:-|$)', re.I)),
)
_CLOCK_RANGE = re.compile(r'(\d{1,2})(?::(\d{2}))?\s*(AM|PM)\s*[-–]\s*(\d{1,2})(?::(\d{2}))?\s*(AM|PM)', re.I)


def _normalize(value):
    return str(value or '').strip().lower().replace('_', '-')


def _tag_matches(tag, term):
    normalized = re.sub(r'[^a-z0-9]+', '-', tag).strip('-')
    return tag == term or f'-{term}-' in f'-{normalized}-'


def _short_interval(text):
    for interval, pattern in _SHORT_INTERVALS:
        if pattern.search(str(text)):
            return interval
    match = _CLOCK_RANGE.search(str(text))
    if not match:
        return None

    def minute_of(hour_text, minute_text, meridiem):
        hour = int(hour_text) % 12
        if meridiem.upper() == 'PM':
            hour += 12
        return hour * 60 + int(minute_text or 0)

    start = minute_of(match.group(1), match.group(2), match.group(3))
    end = minute_of(match.group(4), match.group(5), match.group(6))
    if end <= start:
        end += 24 * 60
    return {5: '5m', 15: '15m', 60: '1h', 240: '4h'}.get(end - start)


def market_filter_keys(market, categories=None):
    """Classify with the authoritative category definitions supplied by the control plane."""
    if not isinstance(market, dict):
        return ('other',)
    if not isinstance(categories, list) or not categories:
        return ('other',)
    tags = []
    for item in market.get('_tags') or market.get('tags') or []:
        if isinstance(item, str):
            tags.append(_normalize(item))
        elif isinstance(item, dict):
            tags.extend(_normalize(item.get(key)) for key in ('slug', 'label', 'name'))
    tag_set = {tag for tag in tags if tag}
    text = ' '.join(str(market.get(key) or '') for key in
                    ('question', 'title', 'slug', 'eventSlug', 'event_slug', 'category', 'subcategory'))
    combined = f"{text} {' '.join(sorted(tag_set))}"
    normalized = re.sub(r'[^\w]+', ' ', combined.lower(), flags=re.UNICODE)

    def matches(term):
        value = re.sub(r'[^\w]+', ' ', str(term or '').lower(), flags=re.UNICODE).strip()
        return len(value) >= 2 and (f' {value} ' in f' {normalized} ' or
                any(_tag_matches(tag, value) for tag in tag_set))

    topics = set()
    for category in categories:
        if not isinstance(category, dict):
            continue
        code = category.get('code')
        if not isinstance(code, str) or not re.fullmatch(r'[a-z][a-z0-9_]{1,39}', code) or code == 'other' or code.startswith('crypto_'):
            continue
        terms = list(category.get('keywords') or []) + list(category.get('tagTerms') or [])
        if any(matches(term) for term in terms):
            topics.add(code)

    crypto_categories = [item for item in categories if isinstance(item, dict) and
                         re.fullmatch(r'crypto_(?:long|5m|15m|1h|4h)', str(item.get('code') or ''))]
    is_crypto = any(matches(term) for item in crypto_categories
                    for term in list(item.get('keywords') or []) + list(item.get('tagTerms') or []))
    interval = _short_interval(combined) if is_crypto else None
    if is_crypto:
        code = 'crypto_' + interval if interval else 'crypto_long'
        if any(item.get('code') == code for item in crypto_categories):
            topics.add(code)

    for category in categories:
        if isinstance(category, dict) and category.get('code') in topics:
            if any(matches(term) for term in category.get('excludeKeywords') or []):
                topics.discard(category['code'])
    enabled = {item['code'] for item in categories if isinstance(item, dict) and
               item.get('enabled') is True and isinstance(item.get('code'), str)}
    topics.intersection_update(enabled)
    return tuple(sorted(topics or {'other'}))


def market_filter_key(market, categories=None):
    """Return a category code from the shared catalog, for legacy log fields."""
    keys = market_filter_keys(market, categories)
    return keys[0] if keys else 'other'


def market_filter_enabled(market, config):
    filters = config.get('market_filters') if isinstance(config, dict) else None
    if not isinstance(filters, dict):
        return True
    categories = config.get('market_categories') if isinstance(config, dict) else None
    if not isinstance(categories, list) or not categories:
        # Category filters cannot be applied safely without the latest catalog.
        return False
    keys = market_filter_keys(market, categories)
    return any(bool(filters.get(key, False)) for key in keys)
