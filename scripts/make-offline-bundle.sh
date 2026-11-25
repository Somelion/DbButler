#!/bin/sh
# Builds DbButler's offline install bundle (Sprint 16): the prebuilt images
# (docker save), the compose file and what it mounts, the scripts and the
# guides, with SHA-256 checksums. The bundle installs on a machine with no
# internet access (scripts/install-offline.sh, inside the bundle).
#
#   sh scripts/make-offline-bundle.sh [--with-demo]
#
# Run it from a checkout, on a machine that can build the images (it needs
# the internet for the base images and packages, once). Output:
#   dist/dbbutler-<version>-offline.tar.gz
#   dist/dbbutler-<version>-offline.tar.gz.sha256
# --with-demo also bundles the demo database and the node_exporter of the
# "host" profile, for a trial without a database of your own.
#
# Never copies .env, tls/, backups/ or logs/: secrets and data stay where
# they are.
set -eu

cd "$(dirname "$0")/.."
WITH_DEMO=false
[ "${1:-}" = "--with-demo" ] && WITH_DEMO=true

VERSION="$(tr -d '[:space:]' < .version)"
NAME="dbbutler-${VERSION}-offline"
WORK="dist/${NAME}"
export DBBUTLER_IMAGE_TAG="$VERSION"

if [ -e "dist/${NAME}.tar.gz" ]; then
  echo "dist/${NAME}.tar.gz already exists." >&2
  exit 1
fi
rm -rf "$WORK"
mkdir -p "$WORK/images" "$WORK/backend/app/db" "$WORK/scripts" "$WORK/docs"

# The images the compose file runs. Building pulls the base images now, so
# nothing has to be fetched on the target machine.
PROFILES=""
if [ "$WITH_DEMO" = true ]; then
  PROFILES="--profile demo --profile host"
fi
# shellcheck disable=SC2086
docker compose $PROFILES build --pull
# shellcheck disable=SC2086
docker compose $PROFILES pull --ignore-buildable
# shellcheck disable=SC2086
IMAGES="$(docker compose $PROFILES config --images | sort -u)"

echo "Saving images:"
echo "$IMAGES" | sed 's/^/  /'
# shellcheck disable=SC2086
docker save -o "$WORK/images/dbbutler-images.tar" $IMAGES
echo "$IMAGES" > "$WORK/images/IMAGES"

# What the compose file mounts or reads, and the docs to install by.
cp docker-compose.yml example.env .version README.md "$WORK/"
cp backend/app/db/schema.sql "$WORK/backend/app/db/schema.sql"
cp scripts/backup-store.sh scripts/restore-store.sh scripts/make-local-cert.sh scripts/install-offline.sh \
  scripts/check-offline.sh "$WORK/scripts/"
for doc in HARDENING.md USER_MANUAL.md; do
  [ -f "docs/$doc" ] && cp "docs/$doc" "$WORK/docs/"
done
# The compose file builds when it can; in the bundle there is nothing to
# build from, so the images are used as loaded.
printf 'DBBUTLER_IMAGE_TAG=%s\n' "$VERSION" > "$WORK/bundle.env"

(cd "$WORK" && find . -type f ! -name SHA256SUMS -print | sort | xargs sha256sum > SHA256SUMS)
tar -C dist -czf "dist/${NAME}.tar.gz" "$NAME"
(cd dist && sha256sum "${NAME}.tar.gz" > "${NAME}.tar.gz.sha256")
rm -rf "$WORK"
echo "Bundle: dist/${NAME}.tar.gz"
echo "Check it on the target with: sha256sum -c ${NAME}.tar.gz.sha256"
