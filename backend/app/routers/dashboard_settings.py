"""Which Dashboard tiles/widgets are hidden, and whether its charts are
expanded.

UX4: per user. A logged-in user reads and writes their own row in
user_dashboard_settings; until they save one, they get the shared
dashboard_settings row (id = 1) as the default. The API token (no user)
reads and writes that shared default. Any role may save: it changes only
that person's view."""

from fastapi import APIRouter

from app.auth import current_actor, requires_role
from app.db.store import store_conn
from app.schemas import DashboardCategoryInfo, DashboardSettingsOut, DashboardSettingsUpdate

router = APIRouter(prefix="/api/dashboard-settings", tags=["dashboard-settings"])

SHARED_SQL = "SELECT hidden_categories, updated_at FROM dashboard_settings WHERE id = 1"
USER_SQL = "SELECT hidden_categories, show_trends, updated_at FROM user_dashboard_settings WHERE user_id = %s"
USER_UPSERT_SQL = """
    INSERT INTO user_dashboard_settings (user_id, hidden_categories, show_trends)
    VALUES (%(user_id)s, %(hidden)s, COALESCE(%(show_trends)s, false))
    ON CONFLICT (user_id) DO UPDATE SET
        hidden_categories = EXCLUDED.hidden_categories,
        show_trends = COALESCE(%(show_trends)s, user_dashboard_settings.show_trends),
        updated_at = now()
"""


def _user_id():
    actor = current_actor()
    return actor.user_id if actor is not None else None

# Every tile/widget the Dashboard can show, independent of whether this
# particular target currently has data for it — the Customize panel lists
# all of these, and the Dashboard itself filters CategoryStatus.key /
# these widget keys against the hidden set a user has saved. Adding a new
# Dashboard tile in the future is: add its CategoryStatus in
# routers/dashboard.py, then add one entry here so it's toggleable too.
DASHBOARD_CATEGORIES = [
    DashboardCategoryInfo(key="connections", label="Connections", description="Active sessions and idle-in-transaction time."),
    DashboardCategoryInfo(key="locks", label="Locks", description="Sessions currently blocked waiting on another session."),
    DashboardCategoryInfo(
        key="dead_rows",
        label="Dead rows",
        description="Rows deleted or updated but not yet cleaned up by VACUUM, on tables of 10 MB or more.",
    ),
    DashboardCategoryInfo(
        key="bloat",
        label="Bloat",
        description="Empty space inside table files that VACUUM can't give back, estimated from statistics.",
    ),
    DashboardCategoryInfo(key="cache", label="Cache Hit Rate", description="Share of recent reads served from memory vs. disk."),
    DashboardCategoryInfo(key="checkpoints", label="Checkpoints", description="Scheduled vs. forced checkpoints."),
    DashboardCategoryInfo(
        key="wraparound",
        label="Wraparound",
        description="The oldest transaction ID and multixact ID ages, per table and for the whole database.",
    ),
    DashboardCategoryInfo(
        key="autovacuum",
        label="Autovacuum",
        description="Whether autovacuum is currently running and how stale the least-recently-vacuumed table is.",
    ),
    DashboardCategoryInfo(
        key="xmin horizon",
        label="Vacuum Horizon",
        description=(
            "Long transactions, forgotten prepared transactions and replication slots that stop VACUUM from "
            "removing dead rows."
        ),
    ),
    DashboardCategoryInfo(
        key="replication",
        label="Replication",
        description="Connected replicas' lag and inactive replication slots retaining WAL.",
    ),
    DashboardCategoryInfo(
        key="backup", label="Backup & WAL", description="WAL archiving failures and WAL directory growth."
    ),
    DashboardCategoryInfo(
        key="pooler", label="Pooler", description="PgBouncer pool wait times — only shown when a PgBouncer connection is configured."
    ),
    DashboardCategoryInfo(
        key="disk",
        label="Disk",
        description=(
            "Free space on the data directory's filesystem and when it will be full — only shown when a host "
            "metrics source is configured."
        ),
    ),
    DashboardCategoryInfo(
        key="top_priorities",
        label="Top 5 this week",
        description="The five highest-priority open findings across every advisor, ranked by impact score.",
    ),
    DashboardCategoryInfo(
        key="wait_events",
        label="Active Sessions by Wait State",
        description="A live breakdown of currently-active sessions by what they're waiting on (CPU, lock, I/O, ...).",
    ),
    DashboardCategoryInfo(
        key="cache_trend", label="Cache Hit Rate Trend", description="A live trend chart of cache hit rate."
    ),
]


def _read(cur, user_id) -> DashboardSettingsOut:
    if user_id is not None:
        cur.execute(USER_SQL, (user_id,))
        row = cur.fetchone()
        if row is not None:
            hidden_categories, show_trends, updated_at = row
            return DashboardSettingsOut(
                categories=DASHBOARD_CATEGORIES,
                hidden_categories=list(hidden_categories or []),
                show_trends=bool(show_trends),
                updated_at=updated_at,
                personal=True,
            )
    cur.execute(SHARED_SQL)
    row = cur.fetchone()
    hidden_categories, updated_at = row if row is not None else ([], None)
    return DashboardSettingsOut(
        categories=DASHBOARD_CATEGORIES, hidden_categories=list(hidden_categories or []), updated_at=updated_at
    )


@router.get("", response_model=DashboardSettingsOut)
def get_dashboard_settings():
    with store_conn() as conn, conn.cursor() as cur:
        return _read(cur, _user_id())


@router.put("", response_model=DashboardSettingsOut)
@requires_role("viewer")
def update_dashboard_settings(payload: DashboardSettingsUpdate):
    user_id = _user_id()
    with store_conn() as conn, conn.cursor() as cur:
        if user_id is not None:
            cur.execute(
                USER_UPSERT_SQL,
                {"user_id": user_id, "hidden": payload.hidden_categories, "show_trends": payload.show_trends},
            )
        else:
            cur.execute(
                "UPDATE dashboard_settings SET hidden_categories = %s, updated_at = now() WHERE id = 1",
                (payload.hidden_categories,),
            )
        conn.commit()
        return _read(cur, user_id)
