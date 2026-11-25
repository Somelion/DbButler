#!/bin/sh
# Backs up DbButler's own store database (connections, findings history,
# metrics, settings) with pg_dump, from the running pgdba-store container
# (Sprint 14).
#
#   sh scripts/backup-store.sh [file]     default: backups/dbbutler-store-<timestamp>.dump
#
# Run it from the repository directory (where docker-compose.yml is). The
# dump is in pg_dump's custom format, restorable with
# scripts/restore-store.sh.
#
# Keep APP_SECRET_KEY (from .env) with the backup, stored separately and
# safely: the saved database passwords, AI key and webhook URL are encrypted
# with it, and a restore without the same key can't use them. This script
# never reads or copies .env.
set -eu

cd "$(dirname "$0")/.."
OUT="${1:-backups/dbbutler-store-$(date +%Y%m%d-%H%M%S).dump}"
mkdir -p "$(dirname "$OUT")"

if [ -e "$OUT" ]; then
  echo "$OUT already exists." >&2
  exit 1
fi

umask 077
# The container's own POSTGRES_USER/POSTGRES_DB, so no credentials pass
# through this script.
if ! docker compose exec -T pgdba-store sh -c 'pg_dump -U "$POSTGRES_USER" -d "$POSTGRES_DB" --format=custom' > "$OUT"; then
  rm -f "$OUT"
  echo "Backup failed — is the store running (docker compose ps pgdba-store)?" >&2
  exit 1
fi
if [ ! -s "$OUT" ]; then
  rm -f "$OUT"
  echo "Backup failed: the dump is empty." >&2
  exit 1
fi

echo "Store backed up to $OUT ($(wc -c < "$OUT") bytes)."
echo "Keep APP_SECRET_KEY from .env with it (separately): encrypted passwords can't be read back without it."
