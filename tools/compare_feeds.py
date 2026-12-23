"""Read only. Compare public feed entries to stored keys without advancing a live cursor."""
import os
os.nice(12)
import time, sqlite3, logging
from collections import Counter
from datetime import datetime, timezone
from functools import partial
from server.config import DB_PATH
from server.db import SCHEMA
from server.background_pressure import _overloaded
from server.connectors import collectors as c
from server.relevance import marketing_payload_relevance
from server.browser_jobs import available_memory_mb

logging.disable(logging.CRITICAL)
begin = datetime.fromisoformat('2026-12-23T00:45:00+00:00')
end = datetime.fromisoformat('2026-12-23T04:07:00+00:00')
def stamp(t):
    return datetime.fromisoformat(t.replace('Z','+00:00')).astimezone(timezone.utc)

def emit(*args):
    print("audit", *args,flush=True)
def gate():
    if _overloaded() or (available_memory_mb() or 0)<195:
        emit('deferred')
        raise SystemExit(2)
    time.sleep(0.4)
gate()
read = sqlite3.connect(DB_PATH.as_uri()+'?mode=ro', uri=True,timeout=1)
read.row_factory=sqlite3.Row
read.execute('pragma query_only=1')
read.execute('pragma cache_size=-1024')
tmp=sqlite3.connect(':memory:')
tmp.row_factory=sqlite3.Row
tmp.executescript(SCHEMA)
for row in read.execute("select * from links where channel='community' and lower(platform)='reddit' and status='active'").fetchall():
    cols=[k for k in row.keys() if k in {x[1] for x in tmp.execute('pragma table_info(links)')}]
    tmp.execute(f"insert into links({','.join(cols)}) values ({','.join('?' for _ in cols)})",[row[k] for k in cols])
c.enrich_publication=partial(c.enrich_publication,allow_network=False)
c._google_news_url=partial(c._google_news_url,lookback_days=1)
stats=Counter()
orig=c.fetch_bytes
def rss(*a,**kw):
    gate()
    stats['news_requests']+=1
    kw['timeout']=9
    data=orig(*a,**kw)
    if b'<rss' in data[:2000]:
        stats['news_feeds']+=1
    return data
c.fetch_bytes=rss
orig_preview=c.preview_listing
def preview(*args):
    gate()
    stats['previews_requested']+=1
    data=orig_preview(*args)
    stats['previews_ok']+=1
    if stamp(data['preview_updated_at']) < end:
        stats['preview_older_than_window_end']+=1
    times=[i['data']['created_utc'] for i in data['data']['children']]
    if len(times)>=10 and min(times)>begin.timestamp():
        stats['truncated_before_window_start']+=1
    return data
c.preview_listing=preview
missing={}
seen=set()
for b in read.execute("select id,name,monitoring_keywords_json from brands").fetchall():
    brand=dict(b)
    for src,fn in [('google_news',c.collect_google_news),('reddit_search',c.collect_reddit)]:
        if src=='reddit_search' and (c.CREDENTIALS.get('reddit_bearer_token') or read.execute(
            "select 1 from reddit_collection_schedule where brand_id=? and (datetime(retry_at)>datetime('now') or datetime(lease_until)>datetime('now'))",(b['id'],)
        ).fetchone()):
            stats['reddit_skipped']+=1
            continue
        batch=fn(tmp,brand)
        if getattr(batch,'status','ok')!='ok':stats[src+'_warning']+=1
        for item in batch:
            if not item.get('external_id') or not item.get('occurred_at'):continue
            if not begin<=stamp(item['occurred_at'])<end:continue
            k=src,item['external_id']
            if k in seen:continue
            if not marketing_payload_relevance(item,brand)[0]:continue
            seen.add(k)
            stats[src+'_in_window']+=1
            if not read.execute('select 1 from records where source_id=? and external_id=? limit 1',k).fetchone():
                missing[k]=item
                stats[src+'_missing']+=1
emit('comparison',dict(stats))
emit('unmatched',len(missing))
emit('done')
