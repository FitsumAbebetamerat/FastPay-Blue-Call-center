#!/bin/sh
# Nightly database backup. Cron example (02:15 every night):
#   15 2 * * * cd /opt/fastpay-cc/infra && ./scripts/backup.sh >> backups/backup.log 2>&1
# Keeps 14 days locally. Copy backups/ off the server (other site or object storage) as well.
set -eu
cd "$(dirname "$0")/.."
STAMP=$(date +%Y%m%d-%H%M)
docker compose exec -T db pg_dump -U postgres -d cc -Fc -f /backups/cc-$STAMP.dump
docker compose exec -T db pg_restore --list /backups/cc-$STAMP.dump > /dev/null   # proves the file is readable
docker run --rm -v fastpay-cc_kycdocs:/data:ro -v "$PWD/backups":/backups alpine tar czf /backups/kycdocs-$STAMP.tgz -C /data .
find backups -name 'cc-*.dump' -mtime +14 -delete
find backups -name 'kycdocs-*.tgz' -mtime +14 -delete
echo "$(date -Is) backup ok: backups/cc-$STAMP.dump"
