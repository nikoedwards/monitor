#!/usr/bin/env bash
set -euo pipefail
case "${1:-}" in manifest|apply|import-verified) ;; *) exit 2 ;; esac
umask 077
tmp=$(mktemp -d)
trap 'rm -rf -- "$tmp"' EXIT
printf '%s\n' "$SSH_KEY" > "$tmp/key"
printf '%s\n' "$KNOWN_HOSTS" > "$tmp/hosts"
unset SSH_KEY KNOWN_HOSTS
# Serialize only the short database exchange with production release swaps.
ssh -T -i "$tmp/key" -o IdentitiesOnly=yes -o BatchMode=yes -o StrictHostKeyChecking=yes \
  -o UserKnownHostsFile="$tmp/hosts" -o ConnectTimeout=15 -o ConnectionAttempts=3 \
  "root@$SSH_HOST" "flock -s -w 120 /run/lock/monitor-source-deploy.lock docker compose --project-directory /opt/monitor -f /opt/monitor/docker-compose.yml -f /opt/monitor/deploy/aliyun/docker-compose.monitor-ljei.yml exec -T monitor python -m server.instagram_worker $1"
