#!/bin/sh
# Restores DbButler's store from a backup made by scripts/backup-store.sh
# (Sprint 14). REPLACES everything in the current store.
#
#   sh scripts/restore-store.sh <file> --yes
#
# Run it from the repository directory with the store container running.
# The backend is stopped during the restore and started again afterwards;
# on start it applies any newer schema migrations, so a backup from an older
# DbButler version is upgraded automatically. .env must have the same
# APP_SECRET_KEY as when the backup was made, or the saved database
# passwords can't be decrypted (re-enter them on the Connections screen).
set -eu

cd "$(dirname "$0")/.."
FILE="${1:-}"
if [ -z "$FILE" ] || [ ! -s "$FILE" ]; then
  echo "Usage: sh scripts/restore-store.sh <backup file> --yes" >&2
  exit 1
fi
if [ "${2:-}" != "--yes" ]; then
  echo "This replaces everything in DbButler's store with $FILE." >&2
  echo "Run again with --yes to go ahead: sh scripts/restore-store.sh $FILE --yes" >&2
  exit 1
fi

echo "Stopping the backend…"
docker compose stop pgdba-backend

echo "Recreating the store database…"
docker compose exec -T pgdba-store sh -c \
  'dropdb -U "$POSTGRES_USER" --if-exists "$POSTGRES_DB" && createdb -U "$POSTGRES_USER" "$POSTGRES_DB"'

echo "Restoring $FILE…"
if ! docker compose exec -T pgdba-store sh -c \
  'pg_restore -U "$POSTGRES_USER" -d "$POSTGRES_DB" --no-owner --exit-on-error' < "$FILE"; then
  echo "Restore failed. The backend stays stopped; fix the problem and run this again." >&2
  exit 1
fi

echo "Starting the backend (it applies any newer migrations)…"
docker compose start pgdba-backend
echo "Done."
