#!/bin/sh
# Holds back VACUUM on the demo database for a while, for the Sprint 12
# "why aren't dead rows going away?" findings:
#
#   1. "report-export" opens a REPEATABLE READ transaction, reads orders and
#      then sits idle in that transaction (default 15 minutes; pass a number
#      of minutes as the first argument);
#   2. "demo-writer" updates 60,000 audit_log rows (a ~40 MB table, past
#      the dead-rows finding's 10 MB floor) and runs VACUUM on it, which
#      can't remove the old row versions: report-export's snapshot might
#      still need them.
#
# Within a minute the Dashboard's dead-rows finding (and the table's finding
# in Table Health) names report-export: its pid, application, user, state
# and how long it has been open, with the statement that ends it. Ctrl-C
# ends the session early; otherwise it commits when the time is up.
#
# Run from the repository root while `docker compose --profile demo up` is
# running.
set -eu

MINUTES=${1:-15}

# The same user/database docker compose gave the demo container: from the
# shell, else from .env (only these two keys are read), else the defaults.
env_value() {
    [ -f .env ] && grep -E "^$1=" .env | tail -n 1 | cut -d= -f2- | tr -d '"'"'"
}
DEMO_USER=${DEMO_POSTGRES_USER:-$(env_value DEMO_POSTGRES_USER)}
DEMO_DB=${DEMO_POSTGRES_DB:-$(env_value DEMO_POSTGRES_DB)}
PSQL="docker compose exec -T pgdba-demo-target psql -U ${DEMO_USER:-demo} -d ${DEMO_DB:-demo} -q"

echo "report-export: opening a transaction and leaving it idle for ${MINUTES} min…"
(
    echo "SET application_name = 'report-export';"
    echo "BEGIN ISOLATION LEVEL REPEATABLE READ;"
    echo "SELECT count(*) FROM orders;"
    sleep $((MINUTES * 60))
    echo "COMMIT;"
) | $PSQL >/dev/null &
HOLDER=$!
trap 'kill $HOLDER 2>/dev/null || true' INT TERM
sleep 3

echo "demo-writer: updating 60,000 audit_log rows, then VACUUM audit_log (it can't remove them)…"
$PSQL -c "SET application_name = 'demo-writer';" \
    -c "UPDATE audit_log SET detail = detail WHERE id <= 60000;" \
    -c "VACUUM audit_log;"

echo "Done. Open the Dashboard: the dead-rows finding names report-export. Waiting ${MINUTES} min (Ctrl-C ends it)…"
wait $HOLDER || true
