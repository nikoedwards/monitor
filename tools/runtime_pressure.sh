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
