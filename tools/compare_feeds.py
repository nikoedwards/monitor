"""Verify source timestamps in a disposable process. No live updates or schedule changes."""
import os
os.nice(12)
import time, sqlite3, logging
from datetime import datetime, timezone
from functools import partial
from email.utils import parsedate_to_datetime
from collections import Counter
from server import fetchers
from server.config import DB_PATH
from server.db import SCHEMA
from server.background_pressure import _overloaded
from server.connectors import collectors as c
from server.relevance import marketing_payload_relevance
from server.browser_jobs import available_memory_mb
logging.disable(logging.CRITICAL)

def emit(*args):
    print('audit',*args,flush=True)
stats=Counter()
def parse(t):
    try:
        try:
            d=parsedate_to_datetime(t)
        except (ValueError,TypeError):
            d=datetime.fromisoformat(t.replace('Z','+00:00'))
        if d.tzinfo is None: raise ValueError()
        return d.astimezone(timezone.utc).replace(microsecond=0).isoformat()
    except (TypeError,ValueError,AttributeError,OverflowError):
        stats['no_date']+=1
        return None
fetchers.parse_rss_datetime=parse
read=sqlite3.connect(DB_PATH.as_uri()+'?mode=ro',uri=True,timeout=1)
read.row_factory=sqlite3.Row
read.execute('pragma query_only=1')
read.execute('pragma cache_size=-1024')
tmp=sqlite3.connect(':memory:')
tmp.row_factory=sqlite3.Row
tmp.executescript(SCHEMA)
c.enrich_publication=partial(c.enrich_publication,allow_network=False)
orig=c.fetch_bytes
def rss(*a,**kw):
    if _overloaded() or (available_memory_mb() or 0)<195:
        emit('deferred')
        raise SystemExit(2)
    time.sleep(0.4)
    kw['timeout']=10
    stats['requests']+=1
    data=orig(*a,**kw)
    if b'<rss' in data[:2000]:stats['feeds']+=1
    return data
c.fetch_bytes=rss
original_url=c._google_news_url
expected={r[0] for r in read.execute("""select external_id from records indexed by idx_records_occurred where source_id='google_news' and occurred_at>='2026-12-23' and occurred_at<'2026-12-24' and datetime(created_at) between '2026-12-23 03:41:00' and '2026-12-23 03:41:59'""")}
matched=set()
seen=set()
for b in read.execute('select id,name,monitoring_keywords_json from brands').fetchall():
    brand=dict(b)
    for days in (1,7):
        c._google_news_url=partial(original_url,lookback_days=days)
        for p in c.collect_google_news(tmp,brand):
            key=p['external_id']
            if key in seen or not marketing_payload_relevance(p,brand)[0]:continue
            seen.add(key)
            pub=p['occurred_at']
            date=pub[:10]
            t=pub[11:19]
            scope='outside'
            if date=='2026-12-23' and '00:45:00'<=t<'04:07:00':
                scope='offline' if '01:00:00'<=t<'03:00:00' or '03:43:00'<=t<'03:49:00' or '04:05:00'<=t<'04:07:00' else 'adjacent'
            if key in expected:
                matched.add(key)
                stats['prior_'+scope]+=1
            if scope=='outside':continue
            row=read.execute("select occurred_at from records where source_id='google_news' and external_id=? limit 1",(key,)).fetchone()
            stats[scope+('_missing' if not row else '_stored')]+=1
            if row and row[0]!=pub:stats[scope+'_time_different']+=1
emit('source_time',dict(stats),'unverified_prior',len(expected-matched))
emit('done')
