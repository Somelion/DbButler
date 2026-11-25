#!/bin/sh
# Installs DbButler from the offline bundle (Sprint 16), with no internet
# access: checks the files against SHA256SUMS, loads the images, and starts
# the stack without pulling or building anything.
#
#   tar -xzf dbbutler-<version>-offline.tar.gz
#   cd dbbutler-<version>-offline
#   cp example.env .env     # then set APP_SECRET_KEY and the first admin
#   sh scripts/install-offline.sh [--with-demo]
#
# Needs Docker with the compose plugin. See docs/HARDENING.md before
# opening it to anyone else.
set -eu

cd "$(dirname "$0")/.."
PROFILES=""
[ "${1:-}" = "--with-demo" ] && PROFILES="--profile demo --profile host"

echo "Checking the bundle's files…"
sha256sum -c --quiet SHA256SUMS

if [ ! -f .env ]; then
  echo "No .env yet: cp example.env .env, set APP_SECRET_KEY and the first admin, then run this again." >&2
  exit 1
fi

echo "Loading images…"
docker load -i images/dbbutler-images.tar

# Every image the compose file needs must now be on this machine.
# shellcheck disable=SC2086
missing=""
# shellcheck disable=SC2086
for image in $(docker compose --env-file .env --env-file bundle.env $PROFILES config --images); do
  docker image inspect "$image" > /dev/null 2>&1 || missing="$missing $image"
done
if [ -n "$missing" ]; then
  echo "Images missing from the bundle:$missing" >&2
  exit 1
fi

mkdir -p logs tls
# --pull never and --no-build: nothing is fetched or built here.
# shellcheck disable=SC2086
docker compose --env-file .env --env-file bundle.env $PROFILES up -d --pull never --no-build
echo "DbButler is starting. Check with: sh scripts/check-offline.sh"
