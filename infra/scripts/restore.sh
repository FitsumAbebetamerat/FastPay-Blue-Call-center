#!/bin/sh
# Restore a backup:  ./scripts/restore.sh backups/cc-20261130-0215.dump
# Stops the platform, restores into the cc database, starts the platform again.
set -eu
cd "$(dirname "$0")/.."
FILE=${1:?give the backup file, e.g. backups/cc-20261130-0215.dump}
printf "This replaces ALL data in the cc database with %s. Type RESTORE to continue: " "$FILE"
read ANSWER; [ "$ANSWER" = "RESTORE" ] || { echo "Cancelled"; exit 1; }
docker compose stop platform
docker compose exec -T db pg_restore -U postgres -d cc --clean --if-exists --no-owner --role=cc_owner "/backups/$(basename "$FILE")"
docker compose run --rm migrate
docker compose start platform
echo "Restored $FILE"
