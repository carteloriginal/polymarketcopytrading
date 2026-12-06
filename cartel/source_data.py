"""Classify market metadata returned by Polymarket."""


def category(market):
    tags={str(tag.get(key,'')).strip().lower().replace('_','-')
          for tag in market.get('_tags',[]) for key in ('slug','label')}
    families=(('crypto',{'crypto','cryptocurrency','bitcoin','ethereum','solana'}),
              ('politics',{'politics','political','election','elections','us-election','us-elections',
                           'us-politics','world-politics','geopolitics','us-presidential-election',
                           'presidential-election','presidential-elections','midterm','midterms',
                           'congress','senate','house-of-representatives','white-house','government',
                           'military-strikes','military-strike'}),
              ('sports',{'sports','esports','soccer','football','tennis','basketball','baseball',
                         'hockey','ice-hockey','nhl','kbo','cricket','rugby','volleyball','mma','ufc',
                         'nba','nfl','mlb'}),
              ('economy',{'economy','economics','finance','business','fed','stocks'}),
              ('technology',{'tech','technology','ai','science'}),
              ('weather',{'weather','climate'}),
              ('culture',{'culture','entertainment','pop-culture'}))
    hits=[name for name,keys in families if tags & keys]
    political_markers=('politic','election','presidential','midterm','congress',
                       'senate','geopolitic','white-house','government','military-strike')
    if 'politics' not in hits and any(marker in tag for marker in political_markers for tag in tags):
        hits.append('politics')
    return hits[0] if len(hits)==1 else 'unknown'
