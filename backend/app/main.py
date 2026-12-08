import logging
from contextlib import asynccontextmanager

import psycopg
from fastapi import Depends, FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app import thresholds
from app.auth import require_auth
from app.config import settings
from app.db.migrate import run_migrations
from app.db.store import close_store_pool
from app.logging_setup import configure_logging
from app.routers.activity import router as activity_router
from app.routers.advisor_archive import router as advisor_archive_router
from app.routers.ai_settings import router as ai_settings_router
from app.routers.alert_settings import router as alert_settings_router
from app.routers.applied_actions import router as applied_actions_router
from app.routers.assistant import router as assistant_router
from app.routers.audit_log import router as audit_log_router
from app.routers.auth import router as auth_router
from app.routers.backup_advisor import router as backup_advisor_router
from app.routers.backup_source import router as backup_source_router
from app.routers.config_advisor import router as config_advisor_router
from app.routers.config_tuning import router as config_tuning_router
from app.routers.dashboard import router as dashboard_router
from app.routers.dashboard_settings import router as dashboard_settings_router
from app.routers.ddl_lint import router as ddl_lint_router
from app.routers.diagnose import router as diagnose_router
from app.routers.explain import fail_interrupted_explain_runs
from app.routers.explain import router as explain_router
from app.routers.extension_advisor import router as extension_advisor_router
from app.routers.features import router as features_router
from app.routers.finding_states import router as finding_states_router
from app.routers.fleet import router as fleet_router
from app.routers.hardware_profile import router as hardware_profile_router
from app.routers.host_metrics import router as host_metrics_router
from app.routers.index_advisor import router as index_advisor_router
from app.routers.index_coverage_analysis import fail_interrupted_analyses as fail_interrupted_coverage_analyses
from app.routers.index_coverage_analysis import router as index_coverage_analysis_router
from app.routers.index_testing import router as index_testing_router
from app.routers.integrations import router as integrations_router
from app.routers.maintenance import router as maintenance_router
from app.routers.maintenance_windows import router as maintenance_windows_router
from app.routers.mcp import router as mcp_router
from app.routers.metrics import router as metrics_router
from app.routers.notices import router as notices_router
from app.routers.pgbouncer import router as pgbouncer_router
from app.routers.plan_regressions import router as plan_regressions_router
from app.routers.pre_upgrade_advisor import router as pre_upgrade_advisor_router
from app.routers.prometheus import router as prometheus_router
from app.routers.query_analysis import fail_interrupted_analyses as fail_interrupted_query_analyses
from app.routers.query_analysis import router as query_analysis_router
from app.routers.query_history import router as query_history_router
from app.routers.query_stats import router as query_stats_router
from app.routers.refactoring_advisor import router as refactoring_advisor_router
from app.routers.replication_advisor import router as replication_advisor_router
from app.routers.reports import router as reports_router
from app.routers.scheduler_settings import router as scheduler_settings_router
from app.routers.schema_lint import router as schema_lint_router
from app.routers.security_advisor import router as security_advisor_router
from app.routers.server_logs import router as server_logs_router
from app.routers.table_health import router as table_health_router
from app.routers.targets import router as targets_router
from app.routers.thresholds import router as thresholds_router
from app.routers.timeline import router as timeline_router
from app.routers.users import router as users_router
from app.routers.wait_events import router as wait_events_router
from app.routers.what_if import router as what_if_router
from app.routers.workload_graph import router as workload_graph_router
from app.scheduler import start_scheduler
from app.users import Actor, bootstrap_admin
from app.version import APP_VERSION

configure_logging(settings.log_level, settings.log_to_file, settings.log_dir)
logger = logging.getLogger(__name__)


def _fail_interrupted_ai_analyses() -> None:
    """AI analyses run as in-process background tasks, so any still 'pending'
    at startup died with the previous process. Marks them failed so the UI
    stops showing them as running. Never blocks startup."""
    for name, fail in (
        ("query", fail_interrupted_query_analyses),
        ("index coverage", fail_interrupted_coverage_analyses),
        # Not AI, but the same kind of background run (EXPLAIN History).
        ("EXPLAIN", fail_interrupted_explain_runs),
    ):
        try:
            count = fail()
        except Exception:  # noqa: BLE001 — a cleanup step; the app must still start
            logger.exception("Could not mark interrupted AI %s analyses as failed", name)
            continue
        if count:
            logger.warning("Marked %d interrupted AI %s analysis(es) as failed", count, name)


@asynccontextmanager
async def lifespan(app: FastAPI):
    # One line that says what's running, for whoever reads the log later.
    logger.info(
        "DbButler %s starting (log level %s, MCP %s, Prometheus %s, 3D workload map %s)",
        APP_VERSION,
        settings.log_level.upper(),
        "on" if settings.mcp_token else "off",
        "on" if settings.metrics_token else "off",
        "on" if settings.feature_workload_3d else "off",
    )
    run_migrations()
    try:
        thresholds.load()
    except psycopg.Error as exc:
        # The built-in thresholds work until the store answers; get()
        # doesn't retry before load() has succeeded once.
        logger.warning("Could not read the severity thresholds, using the defaults: %s", exc)
    bootstrap_admin()
    _fail_interrupted_ai_analyses()
    scheduler = start_scheduler()
    yield
    logger.info("DbButler stopping")
    scheduler.shutdown()
    close_store_pool()


# No /docs, /redoc or /openapi.json (security audit 2026-11-25, M1): they're
# unauthenticated and map every route. docs/API_SPEC.md describes the API.
app = FastAPI(
    title="DbButler API",
    version=APP_VERSION,
    lifespan=lifespan,
    docs_url=None,
    redoc_url=None,
    openapi_url=None,
)

# Every /api/* route requires a logged-in user or the API token, and the
# route's role (app/auth.py) — /health and /health/store stay open since
# they carry no data and the Docker healthcheck has nothing to present.
# /api/auth/* (log in, log out, setup) checks what it needs itself.
_AUTH = [Depends(require_auth)]
app.include_router(auth_router)
app.include_router(users_router, dependencies=_AUTH)
app.include_router(audit_log_router, dependencies=_AUTH)
app.include_router(fleet_router, dependencies=_AUTH)
app.include_router(assistant_router, dependencies=_AUTH)
app.include_router(targets_router, dependencies=_AUTH)
app.include_router(metrics_router, dependencies=_AUTH)
app.include_router(activity_router, dependencies=_AUTH)
app.include_router(table_health_router, dependencies=_AUTH)
app.include_router(dashboard_router, dependencies=_AUTH)
app.include_router(dashboard_settings_router, dependencies=_AUTH)
app.include_router(query_stats_router, dependencies=_AUTH)
app.include_router(explain_router, dependencies=_AUTH)
app.include_router(diagnose_router, dependencies=_AUTH)
app.include_router(index_advisor_router, dependencies=_AUTH)
app.include_router(index_coverage_analysis_router, dependencies=_AUTH)
app.include_router(index_testing_router, dependencies=_AUTH)
app.include_router(applied_actions_router, dependencies=_AUTH)
app.include_router(schema_lint_router, dependencies=_AUTH)
app.include_router(advisor_archive_router, dependencies=_AUTH)
app.include_router(finding_states_router, dependencies=_AUTH)
app.include_router(config_advisor_router, dependencies=_AUTH)
app.include_router(replication_advisor_router, dependencies=_AUTH)
app.include_router(backup_advisor_router, dependencies=_AUTH)
app.include_router(pre_upgrade_advisor_router, dependencies=_AUTH)
app.include_router(security_advisor_router, dependencies=_AUTH)
app.include_router(extension_advisor_router, dependencies=_AUTH)
app.include_router(hardware_profile_router, dependencies=_AUTH)
app.include_router(config_tuning_router, dependencies=_AUTH)
app.include_router(maintenance_router, dependencies=_AUTH)
app.include_router(maintenance_windows_router, dependencies=_AUTH)
app.include_router(scheduler_settings_router, dependencies=_AUTH)
app.include_router(ai_settings_router, dependencies=_AUTH)
app.include_router(alert_settings_router, dependencies=_AUTH)
app.include_router(thresholds_router, dependencies=_AUTH)
app.include_router(query_analysis_router, dependencies=_AUTH)
app.include_router(query_history_router, dependencies=_AUTH)
app.include_router(plan_regressions_router, dependencies=_AUTH)
app.include_router(pgbouncer_router, dependencies=_AUTH)
app.include_router(host_metrics_router, dependencies=_AUTH)
app.include_router(server_logs_router, dependencies=_AUTH)
app.include_router(backup_source_router, dependencies=_AUTH)
app.include_router(wait_events_router, dependencies=_AUTH)
app.include_router(workload_graph_router, dependencies=_AUTH)
app.include_router(refactoring_advisor_router, dependencies=_AUTH)
app.include_router(what_if_router, dependencies=_AUTH)
app.include_router(timeline_router, dependencies=_AUTH)
app.include_router(ddl_lint_router, dependencies=_AUTH)
app.include_router(reports_router, dependencies=_AUTH)
app.include_router(integrations_router, dependencies=_AUTH)
app.include_router(features_router, dependencies=_AUTH)
app.include_router(notices_router, dependencies=_AUTH)

# The machine integrations carry their own, narrower tokens instead of
# AUTH_TOKEN (app/auth.py): MCP_TOKEN for the AI agent endpoint,
# METRICS_TOKEN for Prometheus. Each is off (404) until its token is set.
app.include_router(mcp_router)
app.include_router(prometheus_router)

app.add_middleware(
    CORSMiddleware,
    allow_origins=[o.strip() for o in settings.cors_allowed_origins.split(",") if o.strip()],
    # The session cookie (Sprint 16) for `npm run dev` on another port;
    # behind nginx everything is same-origin and CORS doesn't apply.
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.get("/health")
def health():
    """Confirms the backend process itself is up. Unauthenticated: used by
    the Docker healthcheck, which has no token to present."""
    return {"status": "ok"}


@app.get("/version")
@app.get("/api/version")
def version():
    """The running release (repo-root .version). Unauthenticated, like
    /health — it's what a user or a support request needs first, and it
    carries no data about any monitored database. Also served under /api/
    because that's the only prefix the UI's nginx proxies to the backend."""
    return {"version": APP_VERSION}


@app.get("/health/store")
def health_store():
    """Confirms the backend can reach its own history/metrics database
    (pgdba-store). Unauthenticated, same reasoning as /health."""
    with psycopg.connect(settings.store_database_url, connect_timeout=3) as conn, conn.cursor() as cur:
        cur.execute("SELECT 1")
        cur.fetchone()
    return {"status": "ok"}


@app.get("/api/auth/check")
def auth_check(actor: Actor = Depends(require_auth)):
    """Who the request is from — reaching this point means require_auth
    already accepted it."""
    return {"ok": True, "username": actor.username, "role": actor.role, "kind": actor.kind}
