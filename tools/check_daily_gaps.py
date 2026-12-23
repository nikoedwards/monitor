"""Read-only completeness checks. Emit counts of gaps only, never business content or identifiers."""
from datetime import datetime, timedelta, timezone
from pathlib import Path
import sqlite3
from collections import Counter

root = Path('/opt/monitor')
day = '2026-12-23'
prev = '2026-12-22'
cut = day+' 03:00:00'
now = datetime.now(timezone.utc).replace(tzinfo=None)
def emit(*args):
    print('audit', *args)
def opened(path):
    db = sqlite3.connect(path.as_uri()+'?mode=ro', uri=True, timeout=1)
    db.execute('pragma query_only=on')
    db.execute('pragma cache_size=-1536')
    db.row_factory=sqlite3.Row
    return db
db=opened(root/'data/monitor.db')
def n(sql,args=()):
    return db.execute(sql,args).fetchone()[0]
def when(s):
    if not s: return datetime.min
    return datetime.fromisoformat(s.replace("Z","+00:00")).replace(tzinfo=None)
def category(s):
    t=(s or '').lower()
    for k, words in {
        'resource':['browser collector','memory','pressure','resource','资源紧张','浏览器繁忙'],
        'limit':['429','rate limit','too many','限流','频率'],
        'credential':['credential','cookie','token','未配置','登录','授权'],
        'blocked':['403','blocked','拦截','验证码','反爬'],
        'network':['timeout','timed out','连接','超时','network','502','503'],
        'empty':['no data','没有','未返回','无新','未发现','未找到','暂无'],
        'db':['database is locked','disk i/o'],
    }.items():
        if any(word in t for word in words):return k
    return 'other' if s else 'none'
def job_state(r):
    if not r: return "missing"
    st=r['last_status']
    return 'ok' if st=='ok' else ('partial' if st=='partial' else 'fail')+'-'+category(r['last_error'])
allowed='google_news reddit_search community_site social_accounts amazon_reviews dtc_reviews app_store_reviews google_play_reviews meta_ads google_ads youtube_search instagram_listening tiktok_listening x_search'.split()
def runs(conn):
    return {(r['source_id'],r['brand_id']):r for r in conn.execute("select * from source_brand_runs") if r['source_id'] in allowed}
history=[]
for p in sorted((root/'.deploy-state').glob('release-20261223T*/before-deploy.db'))[-2:]:
    with opened(p) as h:
        history.append(runs(h))
    h.close()
emit('backups_checked',len(history))
live=runs(db)
brands=[r[0] for r in db.execute("select id from brands")]
for s in allowed:
    bucket=Counter()
    for b in brands:
        key=s,b
        r=live.get(key)
        if not r:
            bucket['no_run']+=1
            continue
        last=when(r['last_collect_at'])
        span=timedelta(hours=1 if s in ('google_news','reddit_search') else 24)
        if last+span<now: bucket['past_cadence']+=1
        if last<datetime.fromisoformat(cut): bucket['pre_recovery']+=1
        if job_state(r)!='ok': bucket[job_state(r)]+=1
        if history and last>when((history[0].get(key) or {'last_collect_at':None})['last_collect_at']):
            bucket['ran_since_first_backup']+=1
        for ix,h in enumerate(history):
            if key in h and job_state(h[key])!='ok': bucket['prior'+str(ix)+'_'+job_state(h[key])]+=1
    emit('source',s,dict(bucket) or 'current')
emit('hourly_ok_after_recovery',all((s,b) in live and job_state(live[s,b])=='ok' and when(live[s,b]['last_collect_at'])>=datetime.fromisoformat(cut) for s in ('google_news','reddit_search') for b in brands))
emit('reddit_backoff',n("select count(*) from reddit_collection_schedule where datetime(retry_at)>datetime('now') or datetime(lease_until)>datetime('now')"))
for start,end in [('01:00','03:00'),('03:43','03:49'),('04:05','04:07')]:
    # Use the indexed prefix; filter by actual timestamps in UTC.
    q="""select source_id, created_at,occurred_at from records indexed by idx_records_occurred where occurred_at>=? and occurred_at<? and datetime(occurred_at)>=? and datetime(occurred_at)<?"""
    rows=db.execute(q,(day,'2026-12-24',day+' '+start+':00',day+' '+end+':00'))
    evidence=Counter()
    for r in rows:
        if when(r['created_at'])>=datetime.fromisoformat(day+' '+end):
            evidence[r['source_id'] if r['source_id'] in allowed else 'other']+=1
    emit('late_arrivals',start,dict(evidence))
sales="""from sales_listings l join links a on a.id=l.link_id where l.monitor=1 and l.status='active' and a.status='active' and a.dimension='sales' and a.channel in ('amazon','dtc','other_ecom') and coalesce(a.url,'')!=''"""
for d in (prev,day):
    missing=" and not exists(select 1 from sales_metrics s where s.link_id=l.id and s.snapshot_date=?)"
    emit('sales_missing', d, n('select count(*) '+sales+' and date(l.created_at)<=?'+missing,(d,d)))
    empty=" and exists(select 1 from sales_metrics s where s.link_id=l.id and s.snapshot_date=? and coalesce(s.price,s.rating,s.review_count,s.rank,s.bsr,s.units_est,s.revenue_est,s.in_stock,s.category_rank,s.subcategory_rank) is null)"
    emit('sales_empty',d,n('select count(*) '+sales+empty,(d,)))
emit('sales_overdue',n("""select count(*) from links where status='active' and dimension='sales' and channel in ('amazon','dtc','other_ecom') and coalesce(url,'')!='' and coalesce(date(last_collect_at),'')<?""",(day,)))
emit('market_missing_global',n("select count(*) from brands b where not exists(select 1 from market_share_snapshots m where m.brand_id=b.id and m.country='all' and m.snapshot_date=?)",(day,)))
emit('market_missing_scopes',n("select count(*) from (select brand_id,country from market_share_snapshots where snapshot_date=? except select brand_id,country from market_share_snapshots where snapshot_date=?)",(prev,day)))
emit('hiring_overdue',n("""select count(*) from links where status='active' and dimension='hiring' and lower(coalesce(platform,''))!='boss' and coalesce(url,'')!='' and lower(url) not like '%zhipin.com%' and coalesce(date(last_collect_at),'')<?""",(day,)))
emit('people_overdue',n("select count(*) from linkedin_profiles where status='active' and monitor=1 and coalesce(date(last_attempt_at),'')<?",(day,)))
emit('hiring_non_ok',dict(Counter(job_state(r) for r in db.execute("select last_status,last_error from links where status='active' and dimension='hiring' and lower(coalesce(platform,''))!='boss' and date(last_collect_at)=? and last_status!='ok'",(day,)))))
web=Counter()
for m in db.execute("select * from web_monitors where status='active'"):
    for k in ('check','snapshot'):
        last=when(m['last_'+k+'_at'] or m['last_snapshot_at'] or m['created_at'])
        if last+timedelta(minutes=m[k+'_interval_minutes'] or 1440)<=now:web[k+'_overdue']+=1
    if when(m['last_snapshot_at']).date().isoformat()!=day:continue
    paths=list(db.execute('select screenshot_path,html_path from web_snapshots where monitor_id=? and snapshot_date=?',(m['id'],day)))
    if not paths:web['missing_row']+=1
    for row in paths:
        for path in row:
            if not path or not (root/'data/snapshots'/Path(path).name).is_file():web['missing_file']+=1
emit('snapshot_gaps',dict(web))
def period(ts):
    if not ts:return 'never'
    val=when(ts)+timedelta(hours=8)
    if val.date().isoformat()!=day:return val.date().isoformat()
    return val.strftime('%H:%M')
for src in ['google_news','reddit_search','meta_ads','google_ads','app_store_reviews','google_play_reviews','amazon_reviews','x_search']:
    def summary(h):
        ts=sorted(period(v['last_collect_at']) for k,v in h.items() if k[0]==src)
        return (ts[0],ts[-1]) if ts else None
    emit('timing',src,[summary(h) for h in history+[live]])
emit('meta_history',[(r[0],r[1]) for r in db.execute("""select s.observed_date,count(distinct s.brand_id) from ad_snapshots s join ad_entities e on e.id=s.entity_id where e.source_id='meta_ads' and s.observed_date>='2026-12-16' group by s.observed_date order by 1 desc limit 5""")])
emit('meta_error_types',dict(Counter(next((tag for tag in ('available memory','stopped','cooling down','busy','pressure','interrupted','exceeded') if tag in (v['last_error'] or '')),'other') for k,v in live.items() if k[0]=='meta_ads')))
empty_cond="coalesce(s.price,s.rating,s.review_count,s.rank,s.bsr,s.units_est,s.revenue_est,s.in_stock,s.category_rank,s.subcategory_rank) is null"
for key,cond in [('all','1=1'),('empty',empty_cond)]:
    dates=list(db.execute("select s.created_at, l.last_status,l.last_error,l.channel,s.link_id from sales_metrics s join sales_listings l on l.id=s.link_id join links a on a.id=l.link_id where s.snapshot_date=? and l.status='active' and l.monitor=1 and a.status='active' and "+cond,(day,)))
    if dates:
        emit('sales_timing',key,period(min(r[0] for r in dates)),period(max(r[0] for r in dates)))
        if key=='empty':
            emit('empty_reason',dict(Counter((job_state(r),r['channel'] if r['channel'] in ('dtc','amazon') else 'other') for r in dates)))
            emit('empty_with_value_yesterday',sum(n('select exists(select 1 from sales_metrics s where s.link_id=? and s.snapshot_date=? and not ('+empty_cond+'))',(r['link_id'],prev)) for r in dates))
for src in ['google_news','reddit_search']:
    emit('content_spans_gap',src,sum(n("""select exists(select 1 from records where brand_id=? and source_id=? and occurred_at>=? and occurred_at<? and datetime(created_at)>=?)""",(b,src,prev,day+'T01:00:00',cut)) for b in brands))
for src in ('google_news','reddit_search','meta_ads'):
    current=[v for k,v in live.items() if k[0]==src]
    emit('after_schedule',src,dict(Counter(job_state(r) for r in current if when(r['last_collect_at'])>=datetime.fromisoformat(day+' 05:11:00'))))
    emit('new_in_window',src,n("select count(*) from records where source_id=? and occurred_at>=? and occurred_at<? and datetime(occurred_at)>=? and datetime(occurred_at)<? and datetime(created_at)>=?",(src,day,'2026-12-24',day+' 00:45:00',day+' 04:07:00',day+' 03:00:00')))
matched=Counter()
keys=set()
for r in db.execute("select source_id,external_id,datetime(occurred_at) as pub,datetime(created_at) as stored from records indexed by idx_records_occurred where occurred_at>=? and occurred_at<? and source_id in ('google_news','reddit_search') and datetime(occurred_at)>=? and datetime(occurred_at)<?",(day,'2026-12-24',day+' 00:45:00',day+' 04:07:00')):
    pub=r['pub'][11:19]
    section='before' if pub<'01:00:00' else 'offline' if pub<'03:00:00' else 'before_first_retry' if pub<'03:41:00' else 'short_stall' if '03:43:00'<=pub<'03:49:00' or '04:05:00'<=pub<'04:07:00' else 'between'
    matched[r['source_id'],section,period(r['stored'])]+=1
    keys.add((r['source_id'],r['external_id']))
emit('intervals',dict(matched),'distinct',len(keys))
emit('done')
