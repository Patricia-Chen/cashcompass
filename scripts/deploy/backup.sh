#!/usr/bin/env bash
# CashCompass backup — cron daily 03:10 on the host; also run by hand before any
# deploy that touches the schema (NFR-17). Stack root: /opt/cashcompass.
# Usage: bash /opt/cashcompass/scripts/deploy/backup.sh
set -euo pipefail

STACK=/opt/cashcompass
DEST=/var/backups/cashcompass
STAMP=$(date +%Y%m%d-%H%M%S)
RETENTION_DAYS=7
mkdir -p "${DEST}"

cd "${STACK}"
docker compose exec -T db pg_dump -U cashcompass cashcompass | gzip > "${DEST}/db-${STAMP}.sql.gz"

# Volume snapshot: receipts + import originals (DATA_DIR). The compose project
# name is fixed in docker-compose.yml, so the volume name is deterministic.
docker run --rm -v cashcompass_appdata:/src:ro -v "${DEST}":/dst alpine \
  tar -czf "/dst/appdata-${STAMP}.tar.gz" -C /src .

find "${DEST}" -name '*.gz' -mtime "+${RETENTION_DAYS}" -delete
ls -lh "${DEST}" | tail -5
echo "backup OK: db-${STAMP}.sql.gz appdata-${STAMP}.tar.gz"
