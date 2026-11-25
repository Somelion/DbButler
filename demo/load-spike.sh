#!/bin/sh
# A connection spike on the demo database, for the Sprint 13 anomaly
# findings ("Connections far above normal for this time of week").
#
# The anomaly check compares the last 15 minutes with the same hour on the
# same weekday over the last four weeks, and stays silent until it has at
# least three weeks of history. A fresh demo has none, so:
#
#   demo/load-spike.sh --seed-baseline [SESSIONS] [MINUTES]
#
# first writes four weeks of synthetic connection_count history for the demo
# connection into DbButler's own store (a quiet 3-6 connections at night and
# a daily 8-12 peak during weekday office hours, UTC), marked
# labels = {"source": "demo-baseline"}. Then, with or without the seed, it
# opens SESSIONS (default 30) sessions named "load-spike" on the demo
# database that sleep for MINUTES (default 20).
#
# Within a minute or two the Dashboard shows the anomaly finding, and the
# Connections chart on Trends shows the line far above its shaded normal
# range. A run during the seeded office-hours peak with only a few sessions
# (e.g. `demo/load-spike.sh 4`) shows the other half of the test: a normal
# peak raises nothing. Ctrl-C ends the sessions early.
#
# Remove the synthetic history again with:
#   docker compose exec pgdba-store psql -U pgdba -d pgdba_store \
#     -c "DELETE FROM metric_points WHERE labels->>'source' = 'demo-baseline'"
#
# Run from the repository root while `docker compose --profile demo up` is
# running.
set -eu

SEED=false
if [ "${1:-}" = "--seed-baseline" ]; then
    SEED=true
    shift
fi
SESSIONS=${1:-30}
MINUTES=${2:-20}

# The same users/databases docker compose gave the containers: from the
# shell, else from .env (only these four keys are read), else the defaults.
env_value() {
    [ -f .env ] && grep -E "^$1=" .env | tail -n 1 | cut -d= -f2- | tr -d '"'"'"
}
DEMO_USER=${DEMO_POSTGRES_USER:-$(env_value DEMO_POSTGRES_USER)}
DEMO_DB=${DEMO_POSTGRES_DB:-$(env_value DEMO_POSTGRES_DB)}
STORE_USER=${STORE_POSTGRES_USER:-$(env_value STORE_POSTGRES_USER)}
STORE_DB=${STORE_POSTGRES_DB:-$(env_value STORE_POSTGRES_DB)}
DEMO_PSQL="docker compose exec -T pgdba-demo-target psql -U ${DEMO_USER:-demo} -d ${DEMO_DB:-demo} -q"
STORE_PSQL="docker compose exec -T pgdba-store psql -U ${STORE_USER:-pgdba} -d ${STORE_DB:-pgdba_store} -q -v ON_ERROR_STOP=1"

if [ "$SEED" = true ]; then
    echo "Seeding four weeks of synthetic connection history for the demo connection…"
    $STORE_PSQL <<'SQL'
WITH demo AS (
    SELECT id FROM targets
    WHERE host = 'pgdba-demo-target'
       OR (host IN ('localhost', '127.0.0.1', '::1', 'host.docker.internal') AND dbname = 'demo')
),
slots AS (
    -- Every 10 minutes for four weeks, stopping 3 hours ago so the seed
    -- never overlaps the period the anomaly check judges.
    SELECT ts FROM generate_series(
        date_trunc('hour', now()) - interval '28 days 2 hours',
        now() - interval '3 hours',
        interval '10 minutes'
    ) AS ts
)
INSERT INTO metric_points (target_id, metric_name, collected_at, value, labels)
SELECT demo.id, 'connection_count', slots.ts,
       CASE WHEN extract(isodow FROM slots.ts AT TIME ZONE 'UTC') < 6
                 AND extract(hour FROM slots.ts AT TIME ZONE 'UTC') BETWEEN 7 AND 16
            THEN 8 + floor(random() * 5)
            ELSE 3 + floor(random() * 4)
       END,
       '{"source": "demo-baseline"}'::jsonb
FROM demo CROSS JOIN slots;
SQL
    echo "Done."
fi

echo "load-spike: opening ${SESSIONS} sessions for ${MINUTES} min…"
pids=""
i=0
while [ "$i" -lt "$SESSIONS" ]; do
    printf "SET application_name = 'load-spike';\nSELECT pg_sleep(%s);\n" "$((MINUTES * 60))" | $DEMO_PSQL >/dev/null &
    pids="$pids $!"
    i=$((i + 1))
done

# Stopping the docker exec clients alone can leave pg_sleep running on the
# server, so the sessions are also ended there.
stop_sessions() {
    echo
    echo "Ending the sessions…"
    echo "SELECT count(pg_terminate_backend(pid)) FROM pg_stat_activity WHERE application_name = 'load-spike';" \
        | $DEMO_PSQL >/dev/null || true
    kill $pids 2>/dev/null || true
    exit 0
}
trap stop_sessions INT TERM
echo "Sessions open. Watch the Dashboard (anomaly finding) and Trends (Connections). Ctrl-C to stop."
wait
echo "load-spike: sessions ended."
