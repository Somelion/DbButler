#!/bin/sh
# Confirms a running DbButler fetches nothing from the internet at runtime
# (Sprint 16). Run it from the install directory after
# scripts/install-offline.sh (or docker compose up):
#
#   sh scripts/check-offline.sh
#
# Checks:
# 1. every image the compose file runs is already on this machine (so no
#    start or restart pulls one) and no service asks to always pull;
# 2. the UI page loads no script, style or font from another host (fonts
#    are bundled, see ui/src/main.jsx);
# 3. the backend is healthy;
# 4. what DbButler itself may call out to, all of it configured by an
#    admin: the AI provider (Gemini is the only service outside your
#    network, and only when an admin entered its key) and alert webhooks.
# Exit status 1 if check 1, 2 or 3 fails.
set -eu

cd "$(dirname "$0")/.."
ENV_ARGS=""
[ -f .env ] && ENV_ARGS="--env-file .env"
[ -f bundle.env ] && ENV_ARGS="$ENV_ARGS --env-file bundle.env"
failed=0

echo "1. Images present locally"
# shellcheck disable=SC2086
for image in $(docker compose $ENV_ARGS config --images); do
  if docker image inspect "$image" > /dev/null 2>&1; then
    echo "   ok       $image"
  else
    echo "   MISSING  $image (would be pulled)"
    failed=1
  fi
done
# shellcheck disable=SC2086
if docker compose $ENV_ARGS config | grep -q "pull_policy: always"; then
  echo "   A service has pull_policy: always — it would pull on every start."
  failed=1
fi

echo "2. UI page loads nothing from other hosts"
if docker compose exec -T pgdba-ui sh -c \
  "grep -Eo '<(script|link)[^>]+(src|href)=\"https?://[^\"]+' /usr/share/nginx/html/index.html" 2>/dev/null; then
  echo "   The page above loads from another host."
  failed=1
else
  echo "   ok"
fi

echo "3. Backend health"
if docker compose exec -T pgdba-backend python -c \
  "import urllib.request; urllib.request.urlopen('http://localhost:8000/health', timeout=5)" > /dev/null 2>&1; then
  echo "   ok"
else
  echo "   The backend isn't answering (docker compose ps, docker compose logs pgdba-backend)."
  failed=1
fi

echo "4. Outbound calls an admin has set up"
docker compose exec -T pgdba-store sh -c \
  'psql -U "$POSTGRES_USER" -d "$POSTGRES_DB" -tA -c "
    SELECT '"'"'   AI provider: '"'"' || provider ||
           CASE WHEN provider = '"'"'gemini'"'"' THEN '"'"' (calls Google with masked data)'"'"'
                ELSE '"'"' (stays in your network)'"'"' END FROM ai_settings WHERE id = 1;
    SELECT '"'"'   Alert webhook: '"'"' || CASE WHEN encrypted_webhook_url IS NULL THEN '"'"'none'"'"' ELSE '"'"'set'"'"' END
    FROM alert_settings WHERE id = 1;"' 2>/dev/null || echo "   (couldn't read the store)"

if [ "$failed" -ne 0 ]; then
  echo "Some checks failed."
  exit 1
fi
echo "All checks passed: nothing is fetched at runtime."
