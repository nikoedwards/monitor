#!/usr/bin/env bash
# Read only aggregate resource usage. No request bodies, command lines or URLs.
set -eu
date -u
free -m
df -h /opt/monitor
uptime
cat /proc/pressure/{memory,io}
ps -eo comm,rss,stat,pcpu --sort=-rss | head -16
cid=$(timeout 12 docker ps -q --filter label=com.docker.compose.service=monitor)
test -n "$cid"
timeout 12 docker inspect --format 'started={{.State.StartedAt}} status={{.State.Status}} health={{.State.Health.Status}} OOM={{.State.OOMKilled}} restarts={{.RestartCount}}' "$cid"
pid=$(docker inspect --format '{{.State.Pid}}' "$cid")
cg="/sys/fs/cgroup$(cut -d: -f3 /proc/$pid/cgroup)"
for item in memory.max memory.current memory.swap.max memory.events memory.pressure io.pressure pids.current io.stat; do
  echo "$item"
  cat "$cg/$item" || true
done
grep -E '^(anon |file |kernel |workingset_refault_file|pgmajfault|pgscan |pgsteal )' "$cg/memory.stat"
timeout 10 docker logs --tail 400 --since 30m "$cid" 2>&1 | grep -Eo 'Pausing scheduled work|Resuming scheduled work|[a-zA-Z]+Error:|/api/health HTTP/1.1" [0-9]{3}|Application startup complete|Scheduler monitor-[a-z-]+ held|Snapshot deferred|Browser collector start|Snapshot capture|out of memory|database is locked' | sort | uniq -c || true
vmstat 1 3
curl --max-time 4 -s -o /dev/null -w 'local=%{http_code} time=%{time_total}\n' http://127.0.0.1:8790/api/health || true
timeout 10 docker logs --timestamps --tail 2500 --since 45m "$cid" 2>&1 | python3 -c '
import sys,re
for line in sys.stdin:
    m=re.search(r"Browser collector (?:stopped: (?:sustained I/O or memory pressure|memory reserve below [0-9]+ MiB)|start kind=(?:instagram|meta_ads|hiring) available_mb=[0-9]+ timeout=[0-9]+|finish kind=(?:instagram|meta_ads|hiring) pid=[0-9]+ elapsed=[.0-9]+s peak_group_rss_mb=[0-9]+ exit=[0-9-]+)|Snapshot (?:start |finish |deferred )|Pausing scheduled work|Resuming scheduled work after [.0-9]+s|Application startup complete|Scheduler monitor-[a-z-]+ held for [0-9]+s|AI background (submitted|finished)|(?:Browser collector )?(?:[a-zA-Z]+Error:|database is locked|memory reserve below [0-9]+ MiB)",line)
    if m: print(line[:19],m.group(0))
'
cat "$cg/memory.peak" || true
stat -c '%s' /opt/monitor/data/monitor.db
# Correlate the two stalls with render completion without exposing any rows.
timeout 5 python3 - <<'PY'
import sqlite3
with sqlite3.connect('file:/opt/monitor/data/monitor.db?mode=ro', uri=True, timeout=1) as db:
    db.execute("PRAGMA query_only=1")
    for start, end in [('03:43:00','03:45:55'), ('03:46:00','03:49:40')]:
        matched = db.execute("""
            select exists(select 1 from (
                select last_attempt_at as t from linkedin_profiles
                union all select last_collect_at from links where dimension='hiring'
                union all select last_seen from job_postings where platform='linkedin'
            ) where datetime(t) between datetime(?) and datetime(?))
        """, ('2026-12-23 '+start,'2026-12-23 '+end)).fetchone()[0]
        print("hiring timing overlap", start, bool(matched))
PY
