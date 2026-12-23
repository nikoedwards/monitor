"""Read-only window comparison with the official public Reddit listing if available."""
import os
os.nice(12)
import re, time, logging, sqlite3
from datetime import datetime, timezone, timedelta
from collections import Counter
from urllib.parse import urlencode
from server.config import DB_PATH
from server.connectors import collectors as c
from server.browser_jobs import available_memory_mb
from server.background_pressure import _overloaded
from server.relevance import marketing_payload_relevance

logging.disable(logging.CRITICAL)
db=sqlite3.connect(DB_PATH.as_uri()+'?mode=ro',uri=True,timeout=1)
db.execute("pragma query_only=1")
db.row_factory=sqlite3.Row
begin=datetime.fromisoformat("2026-12-23T00:45:00+00:00")
end=datetime.fromisoformat("2026-12-23T04:07:00+00:00")
def emit(*args):
    print('audit',*args,flush=True)
def dt(s):
    return datetime.fromisoformat(s.replace('Z','+00:00')).astimezone(timezone.utc)
due=Counter()
for r in db.execute("""select r.source_id,r.last_collect_at from source_brand_runs r join sources s on s.id=r.source_id join brands b on b.id=r.brand_id where s.cadence='daily' and s.status='ready'"""):
    if r['source_id'] in ('google_news','reddit_search','meta_ads'):continue
    if begin<=dt(r['last_collect_at'])+timedelta(days=1)<end:
        due['in_window']+=1
emit('daily_outstanding_in_window',due['in_window'])
def verify():
    if c.CREDENTIALS.get('reddit_bearer_token') or db.execute("select 1 from reddit_collection_schedule where datetime(retry_at)>datetime('now') or datetime(lease_until)>datetime('now')").fetchone():
        emit('not_public_or_deferred')
        return
    scopes=[]
    brands=[dict(x) for x in db.execute("select id,name from brands")]
    for brand in brands:
        for link in c.community_links(db,brand['id'],platform='reddit'):
            sub=c._extract_subreddit(link['url'])
            if sub and re.fullmatch('[a-zA-Z0-9_]+',sub):
                scopes.append((brand,sub,''))
    scopes += [(b,None,c._reddit_brand_query(b)) for b in brands]
    stats=Counter()
    candidates=set()
    for b,sub,query in scopes:
        if _overloaded() or (available_memory_mb() or 0)<195:
            emit('pressure_deferred')
            break
        try:
            stats['attempted']+=1
            if sub:
                data=c._reddit_get(f'/r/{sub}/new.json',{'limit':100})
                posts=c._reddit_listing_payloads(data,b,'',sub,'subreddit:'+sub)
            else:
                data=c._reddit_get('/search.json',{'q':c._reddit_search_term(query),'sort':'new','type':'link','limit':100,'t':'day'})
                posts=c._reddit_listing_payloads(data,b,query)
        except (c.FetchError,ValueError) as exc:
            code=getattr(exc.__cause__,'code',None)
            emit('official_unavailable',code if isinstance(code,int) else 'no-valid-feed')
            break
        stats['valid']+=1
        for p in posts:
            if p.get('occurred_at') and begin<=dt(p['occurred_at'])<end and marketing_payload_relevance(p,b)[0]:
                if not db.execute("select 1 from records where source_id='reddit_search' and external_id=? limit 1",(p['external_id'],)).fetchone():
                    candidates.add(p['external_id'])
        time.sleep(2)
    emit('official_checked',dict(stats),'unmatched',len(candidates))
verify()
emit('done')
