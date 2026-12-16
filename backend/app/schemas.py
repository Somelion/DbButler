import uuid
from datetime import datetime
from typing import Annotated

from pydantic import BaseModel, Field, PlainSerializer, model_validator

from app.priority import score_finding


class FindingPriority(BaseModel):
    """Sprint 11's impact score (app/priority.py), attached to every finding
    the API returns and every finding the deep scan stores. Always computed
    from the finding's own fields — a value sent in by a client is replaced."""

    score: float
    impact: float
    confidence: float
    effort: str  # "quick" | "moderate" | "project"
    risk_class: str  # "durability" | "availability" | "security" | "performance" | "hygiene"
    impact_bytes: int | None = None
    db_time_pct: float | None = None


# A pg_stat_statements queryid is a 64-bit integer; as a JSON number the
# browser rounds it (anything past 2**53), and a rounded id sent back to the
# API matches nothing. Kept an int on the Python side, written out as text.
QueryIdText = Annotated[int, PlainSerializer(str, return_type=str)]


class _Prioritised(BaseModel):
    priority: FindingPriority | None = None

    @model_validator(mode="after")
    def _attach_priority(self):
        self.priority = FindingPriority(**score_finding(self).as_dict())
        return self


class TargetCreate(BaseModel):
    name: str
    host: str
    port: int = 5432
    dbname: str
    username: str
    password: str
    sslmode: str = "prefer"
    # Optional schema allowlist — None/empty means "no filter, watch every
    # schema" (the default, backward-compatible behavior). When set, every
    # backend query that lists schemas/tables for this target only
    # considers the ones named here (app/schema_filter.py).
    allowed_schemas: list[str] | None = None


class TargetOut(BaseModel):
    id: uuid.UUID
    name: str
    host: str
    port: int
    dbname: str
    username: str
    sslmode: str
    detected_pg_version: str | None
    last_test_ok: bool | None
    last_test_at: datetime | None
    last_test_message: str | None
    is_active: bool
    created_at: datetime
    allowed_schemas: list[str] | None = None
    # Sprint 9: read-only mode refuses every write action (app/read_only.py);
    # the role flags are what the last successful connection test saw (None =
    # not tested since 0.4.0, or unreadable).
    read_only: bool = False
    role_is_superuser: bool | None = None
    role_has_pg_monitor: bool | None = None


class TargetUpdate(BaseModel):
    # All optional — a caller sends only the field(s) it wants to change
    # (rename, pause-or-resume background monitoring, replace the stored
    # password, and/or change the schema allowlist). At least one must be
    # set; the router 400s otherwise. password has no "clear" semantic
    # (unlike other write-only secrets in this app) — a blank/omitted value
    # always means "leave it alone". allowed_schemas: omit to leave
    # untouched, an empty list to clear it back to "no filter". username:
    # the database login DbButler connects as; changing it (with or without
    # a new password) is tested before it's saved. host/port/dbname/sslmode:
    # the address, likewise tested before it's saved.
    name: str | None = None
    is_active: bool | None = None
    host: str | None = None
    port: int | None = None
    dbname: str | None = None
    sslmode: str | None = None
    username: str | None = None
    password: str | None = None
    allowed_schemas: list[str] | None = None
    # Read-only mode on/off (app/read_only.py).
    read_only: bool | None = None


class ThresholdOut(BaseModel):
    # One severity threshold (app/thresholds.py): the value in force, its
    # default and the allowed range, in `unit`.
    key: str
    group: str
    value: float
    default: float
    minimum: float
    maximum: float
    unit: str


class ThresholdsOut(BaseModel):
    thresholds: list[ThresholdOut]


class ThresholdsUpdate(BaseModel):
    # key -> new value; only the thresholds sent change.
    values: dict[str, float]


class ConnectionTestRequest(BaseModel):
    host: str
    port: int = 5432
    dbname: str
    username: str
    password: str
    sslmode: str = "prefer"


class SchemaInfo(BaseModel):
    name: str
    table_count: int


class SchemaListOut(BaseModel):
    # Every user schema in the database, regardless of the connection's
    # schema allowlist — this is what the allowlist is picked from.
    schemas: list[SchemaInfo]


class ConnectionTestResult(BaseModel):
    ok: bool
    pg_version: str | None = None
    uptime_seconds: int | None = None
    uptime_human: str | None = None
    message: str | None = None
    # What the login role may do (app/pg_probe.py::fetch_role_privileges).
    is_superuser: bool | None = None
    has_pg_monitor: bool | None = None


class PgBouncerConnectionCreate(BaseModel):
    host: str
    port: int = 6432
    username: str
    password: str
    sslmode: str = "prefer"


class PgBouncerConnectionOut(BaseModel):
    target_id: uuid.UUID
    host: str
    port: int
    username: str
    sslmode: str
    last_test_ok: bool | None
    last_test_at: datetime | None
    last_test_message: str | None
    created_at: datetime


class PgBouncerTestResult(BaseModel):
    ok: bool
    version: str | None = None
    message: str | None = None


class HostSourceUpdate(BaseModel):
    """Sprint 14: a target's host metrics source (routers/host_metrics.py).
    token: None keeps the stored one (unless the URL changes — then it's
    cleared), "" clears it, anything else replaces it. Never returned."""

    kind: str  # "node_exporter" | "prometheus"
    url: str
    instance: str | None = None
    mountpoint: str | None = None
    token: str | None = None


class HostSourceOut(BaseModel):
    target_id: uuid.UUID
    kind: str
    url: str
    instance: str | None
    mountpoint: str | None
    has_token: bool
    last_test_ok: bool | None
    last_test_at: datetime | None
    last_test_message: str | None
    created_at: datetime


class HostSourceTestResult(BaseModel):
    ok: bool
    # What the source reported, e.g. "8 CPUs, 31.3 GB RAM, /: 120.4 GB free of 200.0 GB".
    summary: str | None = None
    mountpoint: str | None = None
    message: str | None = None


class LogSourceUpdate(BaseModel):
    """Sprint 15: where a target's server log is read from
    (routers/server_logs.py). path is the mounted directory for "directory"
    and ignored for "pg_read_file"."""

    kind: str  # "directory" | "pg_read_file"
    format: str  # "csvlog" | "jsonlog"
    path: str | None = None


class LogSourceOut(BaseModel):
    target_id: uuid.UUID
    kind: str
    format: str
    path: str | None
    cursor_file: str | None
    last_read_ok: bool | None
    last_read_at: datetime | None
    last_read_message: str | None
    created_at: datetime


class LogSourceTestResult(BaseModel):
    ok: bool
    message: str | None = None
    # e.g. "postgresql-2026-11-25.json, 3 events in the last 2 MB"
    summary: str | None = None


class LogUploadResult(BaseModel):
    format: str
    records: int
    unreadable: int
    events: int
    new_events: int
    by_kind: dict[str, int]
    first_at: datetime | None
    last_at: datetime | None
    timezone: str  # the zone timestamps without an offset were read in


class LogPlan(BaseModel):
    """A slow statement with its auto_explain plan, from the server log
    (masked — Sprint 15)."""

    id: int
    at: datetime
    duration_ms: float | None
    query: str | None
    plan: str | None
    plan_format: str | None  # "json" | "text"
    matched_by: str  # "queryid" | "shape"


class LogPlansResponse(BaseModel):
    has_source: bool
    plans: list[LogPlan]


class BackupSourceUpdate(BaseModel):
    """Sprint 15: a target's backup tool exporter (routers/backup_source.py).
    token: as in HostSourceUpdate."""

    tool: str  # "pgbackrest" | "walg"
    kind: str  # "exporter" | "prometheus"
    url: str
    instance: str | None = None
    stanza: str | None = None
    max_age_hours: int = Field(default=36, ge=1, le=24 * 60)
    token: str | None = None


class BackupSourceOut(BaseModel):
    target_id: uuid.UUID
    tool: str
    kind: str
    url: str
    instance: str | None
    stanza: str | None
    max_age_hours: int
    has_token: bool
    last_status: dict | None
    last_status_at: datetime | None
    last_test_ok: bool | None
    last_test_at: datetime | None
    last_test_message: str | None
    created_at: datetime


class BackupSourceTestResult(BaseModel):
    ok: bool
    summary: str | None = None
    message: str | None = None


class ActivitySession(BaseModel):
    pid: int
    usename: str | None
    application_name: str | None
    state: str | None
    wait_event_type: str | None
    wait_event: str | None
    query: str | None
    query_duration_seconds: int | None
    state_duration_seconds: int | None
    blocked_by_pids: list[int]
    blocking_pids: list[int]
    waiting_lock: str | None


class ActivityResponse(BaseModel):
    sessions: list[ActivitySession]


class TableHealthRow(BaseModel):
    schema_name: str
    table_name: str
    live_tuples: int
    # True when live_tuples is the catalog's estimate (pg_class.reltuples)
    # because the activity counters were reset and nothing has vacuumed or
    # analyzed the table since — see app/live_tuples.py. The dead count then
    # only covers changes since the reset.
    live_tuples_estimated: bool = False
    dead_tuples: int
    dead_pct: float
    # Includes the size floor (severity.py::dead_rows_severity): a small
    # table stays healthy whatever its percentage.
    dead_pct_severity: str
    # Physical bloat — empty space in the file, estimated from statistics
    # (app/bloat_estimate.py). None / "unknown" when the estimate isn't
    # possible for this table (no ANALYZE yet, or no SELECT access).
    bloat_bytes: int | None = None
    bloat_pct: float | None = None
    bloat_severity: str = "unknown"
    last_vacuum: datetime | None
    last_autovacuum: datetime | None
    last_analyze: datetime | None
    last_autoanalyze: datetime | None
    xid_age: int
    wraparound_severity: str
    total_bytes: int
    # Sourced from the table-metrics background cycle (table_stat_snapshots),
    # never computed live in the bulk list query (see table_health.py) —
    # None means no sample has landed for this table yet.
    total_bytes_as_of: datetime | None = None
    cache_hit_pct: float | None
    cache_hit_pct_severity: str
    # Sprint 12 (app/workload_class.py): queue | append_only | hot_update |
    # mixed | quiet, from the write counters since the stats reset. A queue
    # table's dead_pct_severity is always healthy: judge it by bloat.
    workload_class: str | None = None


class TableHealthResponse(BaseModel):
    tables: list[TableHealthRow]


class CategoryStatus(BaseModel):
    key: str
    label: str
    severity: str
    value: str
    detail: str


class Finding(_Prioritised):
    id: str
    category: str
    severity: str
    title: str
    summary: str
    detail: str
    suggested_action: str
    # Set only on findings that are actually about one specific table (bloat,
    # wraparound, autovacuum staleness) — lets the Dashboard offer a direct
    # "Run Vacuum" action without the frontend parsing schema/table back out
    # of `detail`'s free-form text.
    schema_name: str | None = None
    table_name: str | None = None


class DashboardResponse(BaseModel):
    overall_severity: str
    categories: list[CategoryStatus]
    findings: list[Finding]


class ExtensionStatusResponse(BaseModel):
    """Backs the global pg_stat_statements banner (App.jsx) — a cheap,
    target-agnostic status the frontend can check on every screen, not just
    the Dashboard's own findings feed."""

    pg_stat_statements_enabled: bool
    message: str | None = None


class QueryStat(BaseModel):
    query: str
    calls: int
    total_exec_ms: float
    mean_exec_ms: float
    rows: int
    # Sprint 13. None where the target's pg_stat_statements version doesn't
    # have the column (app/pg_stat_statements.py::OPTIONAL_COLUMNS).
    # As text: a 64-bit queryid doesn't survive a JSON number in the browser.
    queryid: str | None = None
    stddev_exec_ms: float | None = None
    min_exec_ms: float | None = None
    max_exec_ms: float | None = None
    total_plan_ms: float | None = None
    shared_blks_hit: int | None = None
    shared_blks_read: int | None = None
    local_blks_hit: int | None = None
    local_blks_read: int | None = None
    temp_blks_read: int | None = None
    temp_blks_written: int | None = None
    wal_bytes: int | None = None
    blk_read_ms: float | None = None
    # This statement's share of the database's total execution time.
    db_time_pct: float | None = None


class QueryStatsResponse(BaseModel):
    enabled: bool
    queries: list[QueryStat]
    message: str | None = None
    # The block size, to turn block counts into bytes (normally 8192).
    block_size: int | None = None


class QueryDetailPoint(BaseModel):
    # One Query History interval (query_stat_snapshots). The deeper fields
    # are None for intervals recorded before migration 012.
    ts: datetime
    calls: int
    mean_exec_ms: float
    stddev_exec_ms: float | None = None
    mean_plan_ms: float | None = None
    rows: int | None = None
    shared_blks_hit: int | None = None
    shared_blks_read: int | None = None
    temp_blks_written: int | None = None


class QueryDetailResponse(BaseModel):
    queryid: str  # text, see QueryStat.queryid
    # False when pg_stat_statements can't be read; live is then None.
    enabled: bool
    message: str | None = None
    # Live totals since the last pg_stat_statements reset, summed over every
    # row with this queryid. None when the statement is no longer in
    # pg_stat_statements (evicted or reset).
    live: QueryStat | None = None
    block_size: int | None = None
    # Whether Query History tracks this statement (the top 50 by total time).
    tracked: bool
    hours: int
    points: list[QueryDetailPoint]


class ExplainRequest(BaseModel):
    query: str


class ParamHintsRequest(BaseModel):
    # A normalized query with $1/$2/… placeholders.
    query: str


class ParamHintOut(BaseModel):
    """One placeholder (app/param_hints.py). samples and suggested are SQL
    literals, ready for the EXPLAIN form."""

    number: int
    type: str | None = None
    # schema.table.column it's compared with or written to.
    column: str | None = None
    # compare | in | any | like | between | insert | set | limit | offset
    context: str | None = None
    samples: list[str] = []
    suggested: str | None = None
    # statistics (pg_stats) | type (a neutral value) | limit
    source: str | None = None


class ParamHintsResponse(BaseModel):
    hints: list[ParamHintOut]
    note: str | None = None


class ExplainFinding(BaseModel):
    id: str
    category: str
    severity: str
    title: str
    summary: str
    detail: str
    suggested_action: str


class ExplainResponse(BaseModel):
    plan_text: str
    execution_time_ms: float | None
    findings: list[ExplainFinding]


class ExplainRunOut(BaseModel):
    """One EXPLAIN ANALYZE run in the background (routers/explain.py). The
    list leaves plan_text and findings out (findings_count says how many)."""

    id: uuid.UUID
    target_id: uuid.UUID
    query: str
    status: str  # pending | done | error | cancelled (stopped by a user)
    plan_text: str | None = None
    execution_time_ms: float | None = None
    findings: list[ExplainFinding] | None = None
    findings_count: int | None = None
    error: str | None = None
    created_by: str | None = None
    created_at: datetime
    completed_at: datetime | None = None


class ExplainRunsResponse(BaseModel):
    runs: list[ExplainRunOut]


class DiagnosisStep(BaseModel):
    step_number: int
    label: str
    severity: str
    value: str
    detail: str


class DiagnosisResponse(BaseModel):
    overall_severity: str
    top_finding: Finding | None
    steps: list[DiagnosisStep]
    top_queries: list[QueryStat]


class QueryOccurrence(BaseModel):
    # One specific query behind a finding that can match more than one query
    # at once (Schema Lint's Risky Query Patterns) — lets the UI expand a
    # single finding into the actual offending queries instead of naming
    # only the first match.
    query: str
    calls: int
    note: str | None = None


class IndexColumnInfo(BaseModel):
    # One index on a table this finding is about — used by Over-Indexed
    # Tables (every index on the table) and Covering Index Candidates (just
    # the one wide index in question) to let the UI render an index/column
    # coverage table instead of only a count.
    index_name: str
    columns: list[str]
    is_unique: bool
    method: str
    index_bytes: int | None = None


class CoveringColumnVerdict(BaseModel):
    column: str
    verdict: str  # "key" | "include_candidate" | "unused_in_sample" | "no_data"


class CoveringAnalysis(BaseModel):
    # The heuristic read on a wide index's trailing columns — see
    # find_covering_index_candidates in app/index_analysis.py.
    matched_query_count: int
    confident: bool
    columns: list[CoveringColumnVerdict]


class ExtensionInfo(BaseModel):
    # One row per pg_extension entry — Extension Advisor's "what's installed"
    # summary finding (app/extension_advisor.py::find_installed_extensions_summary),
    # rendered as pills by FindingCard.jsx so the actual names are visible
    # without switching to Advanced mode.
    name: str
    version: str


class IndexCandidate(BaseModel):
    # An index a finding suggests, in a form the What-if workbench
    # (routers/what_if.py) can cost with HypoPG — "Cost this index" on the card.
    schema_name: str
    table_name: str
    columns: list[str]


class DropContext(BaseModel):
    # What the Apply confirm dialog shows before a DROP INDEX (Sprint 9):
    # what dropping it saves, how long the "unused" verdict is based on, and
    # the statement that recreates it (saved to applied_actions on Apply).
    index_bytes: int | None = None
    # Days the "unused" verdict rests on: the usage counters' age, or since
    # Sprint 13 DbButler's own longer observation of the index when that is
    # longer (e.g. after pg_stat_reset()).
    stats_age_days: float | None = None
    # How long DbButler has watched this index without a break (None = it
    # has no history of it yet).
    observed_days: int | None = None
    # True when stats_age_days is DbButler's own observation, not the
    # counters' age.
    from_history: bool = False
    # The table's inserts + updates + deletes since the stats reset — each
    # one also had to maintain this index.
    table_writes: int | None = None
    rollback_ddl: str | None = None


class IndexFinding(_Prioritised):
    id: str
    category: str
    severity: str
    title: str
    summary: str
    detail: str
    suggested_action: str
    recommended_ddl: str | None = None
    occurrences: list[QueryOccurrence] | None = None
    index_columns: list[IndexColumnInfo] | None = None
    covering_analysis: CoveringAnalysis | None = None
    extensions: list[ExtensionInfo] | None = None
    # Set when a finding is genuinely about one specific schema/table — lets
    # Advisor's schema filter (ui/src/Advisor.jsx) narrow findings the same
    # way Table Health's own schema filter does. None on checks that are
    # inherently database/cluster-wide (a setting, a role, a query-pattern
    # check spanning multiple tables) — those are unaffected by the filter.
    schema_name: str | None = None
    table_name: str | None = None
    index_candidate: IndexCandidate | None = None
    drop_context: DropContext | None = None


class IndexAdvisorResponse(BaseModel):
    findings: list[IndexFinding]


class ApplyIndexFindingRequest(BaseModel):
    """Apply never accepts DDL text from the client — only a reference to
    something the server already computed (finding_id, re-derived fresh from
    the target's current catalogs) or already generated and stored itself
    (analysis_id, an AI covering-index suggestion). Exactly one is expected."""

    finding_id: str | None = None
    analysis_id: uuid.UUID | None = None


class ApplyTableHealthFindingRequest(BaseModel):
    schema_name: str
    table_name: str
    finding_id: str


class SchemaLintResponse(BaseModel):
    # Same shape as an index finding (severity/detail/optional DDL) — reused
    # rather than duplicated under a new name.
    findings: list[IndexFinding]


class ConfigAdvisorResponse(BaseModel):
    # Same reasoning as SchemaLintResponse — identical shape, no new type.
    findings: list[IndexFinding]


class PlanRegressionsResponse(BaseModel):
    # Same reasoning as SchemaLintResponse — identical shape, no new type.
    findings: list[IndexFinding]


class PlanSnapshot(BaseModel):
    collected_at: datetime
    fingerprint_hash: str
    plan_summary: str
    # The structural fingerprint tree (Node Type / Relation Name / Index
    # Name / Join Type / Strategy, recursively) — no costs.
    plan: dict


class PlanHistoryResponse(BaseModel):
    queryid: int
    query: str
    plans: list[PlanSnapshot]


class ReplicationAdvisorResponse(BaseModel):
    # Same reasoning as SchemaLintResponse — identical shape, no new type.
    findings: list[IndexFinding]


class BackupAdvisorResponse(BaseModel):
    # Same reasoning as SchemaLintResponse — identical shape, no new type.
    findings: list[IndexFinding]


class PreUpgradeAdvisorResponse(BaseModel):
    # Same reasoning as SchemaLintResponse — identical shape, no new type.
    findings: list[IndexFinding]


class SecurityAdvisorResponse(BaseModel):
    # Same reasoning as SchemaLintResponse — identical shape, no new type.
    findings: list[IndexFinding]


class ExtensionAdvisorResponse(BaseModel):
    # Same reasoning as SchemaLintResponse — identical shape, no new type.
    findings: list[IndexFinding]


class TrackedIndexOut(BaseModel):
    id: uuid.UUID
    schema_name: str
    table_name: str
    index_name: str
    ddl: str
    created_at: datetime
    scans_since_added: int
    index_bytes: int
    seq_scans_since_added: int
    # "being_used" | "not_used_yet" | "too_early"
    verdict: str


class IndexTestingResponse(BaseModel):
    indexes: list[TrackedIndexOut]


class ArchivedFindingOut(BaseModel):
    id: uuid.UUID
    target_id: uuid.UUID
    finding_id: str
    category: str
    finding: IndexFinding
    archived_at: datetime


class ArchivedFindingsResponse(BaseModel):
    findings: list[ArchivedFindingOut]


class HardwareDetection(BaseModel):
    detected_ram_mb: int
    detected_cpu_cores: int
    caveat: str
    # "host_metrics" (the database server's own, Sprint 14) or "container"
    # (what the backend container sees).
    source: str = "container"


class HardwareProfileCreate(BaseModel):
    confirmed_ram_mb: int
    confirmed_cpu_cores: int
    storage_type: str = "ssd"
    workload_type: str = "mixed"


class HardwareProfileOut(BaseModel):
    id: uuid.UUID
    target_id: uuid.UUID
    detected_ram_mb: int | None
    detected_cpu_cores: int | None
    confirmed_ram_mb: int
    confirmed_cpu_cores: int
    storage_type: str
    workload_type: str
    created_at: datetime


class ConfigDiffRow(BaseModel):
    name: str
    current_value: str
    recommended_value: str
    why: str
    requires_restart: bool


class ConfigDiffResponse(BaseModel):
    hardware_profile: HardwareProfileOut
    rows: list[ConfigDiffRow]


class TableMaintenanceRequest(BaseModel):
    schema_name: str
    table_name: str


class VacuumRequest(BaseModel):
    schema_name: str
    table_name: str
    analyze: bool = False


class MaintenanceResult(BaseModel):
    ok: bool
    message: str


class AppliedActionOut(BaseModel):
    """One reversible change DbButler ran on a target (applied_actions,
    migration 009) with the statement that reverses it."""

    id: uuid.UUID
    action: str  # drop_index | create_index | alter_table
    schema_name: str
    table_name: str | None = None
    object_name: str
    executed_ddl: str
    rollback_ddl: str | None = None
    object_bytes: int | None = None
    source_finding_id: str | None = None
    status: str  # "pending" | "applied" | "failed" | "undone"
    error: str | None = None
    applied_at: datetime
    undone_at: datetime | None = None
    # Sprint 16: who ran it and undid it, and what the check afterwards found.
    applied_by: str | None = None
    verified: bool | None = None
    verify_message: str | None = None
    undone_by: str | None = None
    can_undo: bool = False


class AppliedActionsResponse(BaseModel):
    actions: list[AppliedActionOut]


class SchemaMaintenanceRequest(BaseModel):
    schema_name: str


class SchemaMaintenanceFailure(BaseModel):
    table: str
    error: str


class SchemaMaintenanceJob(BaseModel):
    """Table Health's "Analyze all" / "Vacuum all" for one schema, run in
    the background (routers/maintenance.py); the screen polls it until
    status isn't "running"."""

    job_id: str
    operation: str  # "analyze" | "vacuum"
    schema_name: str
    status: str  # "running" | "done" | "error"
    total: int
    done: int  # tables processed so far (completed + skipped + failed)
    completed: int
    current: str | None
    # Tables PostgreSQL skipped with a warning because the role may not
    # analyze/vacuum them (not the owner; PostgreSQL 17+: not in pg_maintain).
    skipped: list[str]
    failed: list[SchemaMaintenanceFailure]
    error: str | None
    started_at: datetime
    finished_at: datetime | None


class TrendPoint(BaseModel):
    ts: datetime
    value: float


class TrendForecast(BaseModel):
    # app/forecasting.py's linear fit over this series' own points — only
    # present for metrics routers/metrics.py::_build_forecast opts into
    # (currently database size and XID wraparound age), and only when the
    # trend is actually rising and there's enough history to trust it.
    slope_per_day: float
    span_days: float
    # Wraparound: days until crossing severity.py's WRAPAROUND_CRITICAL.
    days_to_threshold: float | None = None
    threshold_label: str | None = None
    # Database size: no fixed threshold, just where the trend points.
    projected_value_30d: float | None = None


class BaselineBandPoint(BaseModel):
    # One hour of the seasonal baseline (Sprint 13, app/forecasting.py): the
    # 10th percentile, median and 90th percentile of this metric at the same
    # hour on the same weekday over the last four weeks.
    ts: datetime
    low: float
    median: float
    high: float


class TrendSeries(BaseModel):
    metric_name: str
    label: str
    unit: str
    points: list[TrendPoint]
    forecast: TrendForecast | None = None
    # Only for the metrics with an anomaly check (connections, DB time,
    # query latency), and only once there are three weeks of history.
    baseline: list[BaselineBandPoint] | None = None


class TrendsResponse(BaseModel):
    hours: int
    series: list[TrendSeries]


class TableTrendSeries(BaseModel):
    schema_name: str
    table_name: str
    points: list[TrendPoint]


class TableTrendsResponse(BaseModel):
    metric: str
    label: str
    unit: str
    hours: int
    tables: list[TableTrendSeries]


class TableTrendSummaryRow(BaseModel):
    schema_name: str
    table_name: str
    latest_value: float


class TableTrendSummaryResponse(BaseModel):
    metric: str
    label: str
    unit: str
    tables: list[TableTrendSummaryRow]


class QueryHistorySummaryItem(BaseModel):
    queryid: QueryIdText
    query: str
    calls: int
    mean_exec_ms: float
    last_seen_at: datetime


class QueryHistorySummaryResponse(BaseModel):
    queries: list[QueryHistorySummaryItem]


class QueryHistoryPoint(BaseModel):
    ts: datetime
    calls: int
    mean_exec_ms: float
    # Rows returned/affected in this interval. None for intervals recorded
    # before rows were stored as a per-interval delta (migration 004).
    rows: int | None = None
    rows_per_call: float | None = None


class QueryHistorySeries(BaseModel):
    queryid: QueryIdText
    query: str
    points: list[QueryHistoryPoint]


class QueryHistoryResponse(BaseModel):
    hours: int
    queries: list[QueryHistorySeries]


class SchedulerJobOut(BaseModel):
    job_name: str
    job_kind: str  # "interval" | "cron"
    interval_seconds: int | None
    cron_expr: str | None
    enabled: bool
    updated_at: datetime


class SchedulerJobUpdate(BaseModel):
    job_kind: str
    interval_seconds: int | None = None
    cron_expr: str | None = None
    enabled: bool = True


class SchedulerJobsResponse(BaseModel):
    jobs: list[SchedulerJobOut]


class DeepScanFindingOut(BaseModel):
    id: uuid.UUID
    target_id: uuid.UUID
    finding_id: str
    category: str
    finding: IndexFinding
    status: str  # "open" | "resolved"
    first_seen_at: datetime
    last_seen_at: datetime
    resolved_at: datetime | None


class DeepScanFindingsResponse(BaseModel):
    findings: list[DeepScanFindingOut]


class AiSettingsOut(BaseModel):
    provider: str  # "gemini" | "local"
    endpoint_url: str | None
    model_name: str
    has_api_key: bool
    updated_at: datetime
    # Whether data sent to this provider is always masked: Gemini, or a
    # "local" endpoint that doesn't resolve to internal addresses only
    # (ai_providers.is_cloud_provider). The UI locks Anonymize on with it.
    masking_forced: bool = False


class AiSettingsUpdate(BaseModel):
    provider: str
    # None = leave the stored key unchanged; "" = clear it; anything else = replace it.
    api_key: str | None = None
    endpoint_url: str | None = None
    model_name: str


class AlertSettingsOut(BaseModel):
    enabled: bool
    has_webhook_url: bool
    # 'slack' | 'discord' | 'teams' | 'generic' | None (no URL configured, or
    # the stored one can no longer be decrypted) — detected fresh from the
    # stored URL on every read (app/alerting.py::detect_webhook_kind), never
    # itself persisted, so there's nothing to keep in sync when the URL
    # changes.
    webhook_kind: str | None
    min_severity: str
    # Whether the weekly report job posts its summary to the same webhook.
    report_webhook_enabled: bool = False
    updated_at: datetime


class AlertSettingsUpdate(BaseModel):
    enabled: bool
    # None = leave the stored webhook URL unchanged; "" = clear it; anything else = replace it.
    webhook_url: str | None = None
    min_severity: str = "critical"
    # None = leave unchanged (a client that predates the weekly report).
    report_webhook_enabled: bool | None = None


class AlertTestResult(BaseModel):
    ok: bool
    message: str | None = None


class AnonymizePreviewRequest(BaseModel):
    query: str


class AnonymizePreviewResponse(BaseModel):
    anonymized_query: str


class QueryAnalysisRequest(BaseModel):
    query: str
    anonymize: bool = True


class QueryAnalysisOut(BaseModel):
    id: uuid.UUID
    target_id: uuid.UUID
    original_query: str
    anonymize: bool
    anonymized_query: str | None
    explain_plan: str | None
    provider: str | None
    model_name: str | None
    status: str  # "pending" | "done" | "error" | "cancelled"
    ai_response: str | None
    error: str | None
    created_at: datetime
    completed_at: datetime | None


class QueryAnalysesResponse(BaseModel):
    analyses: list[QueryAnalysisOut]


class IndexCoverageAnalysisRequest(BaseModel):
    finding_id: str


class IndexCoverageAnalysisOut(BaseModel):
    id: uuid.UUID
    target_id: uuid.UUID
    finding_id: str
    schema_name: str
    table_name: str
    index_name: str
    provider: str | None
    model_name: str | None
    status: str  # "pending" | "done" | "error"
    ai_response: str | None
    recommended_ddl: str | None
    error: str | None
    created_at: datetime
    completed_at: datetime | None


class IndexCoverageAnalysesResponse(BaseModel):
    analyses: list[IndexCoverageAnalysisOut]


class TableColumnDetail(BaseModel):
    attname: str
    data_type: str
    avg_width: int | None
    null_frac: float | None
    n_distinct: float | None
    # NULL means "using the system default" on PostgreSQL 15+ (which
    # repurposed -1, used for the same meaning on PG13/14, to NULL) — never
    # assume this is always a real int.
    attstattarget: int | None
    is_indexed: bool
    storage: str  # 'plain' | 'extended' | 'external' | 'main'
    correlation: float | None = None  # pg_stats.correlation (Sprint 12)


class TableStorageDetail(BaseModel):
    heap_bytes: int
    toast_bytes: int
    index_bytes: int
    total_bytes: int
    # Empty space in the table file (app/bloat_estimate.py). None = no
    # usable statistics. bloat_method: "pgstattuple" | "estimate".
    bloat_bytes: int | None = None
    bloat_pct: float | None = None
    bloat_method: str | None = None


class TableAutovacuumDetail(BaseModel):
    autovacuum_enabled: bool
    vacuum_scale_factor: float
    analyze_scale_factor: float
    has_custom_scale_factor: bool
    fillfactor: int
    n_live_tup: int
    n_dead_tup: int
    n_tup_upd: int
    n_tup_hot_upd: int
    hot_update_ratio: float | None
    # From pg_stat_progress_vacuum — only populated while a VACUUM (manual or
    # autovacuum) is actively running against this table right now.
    vacuum_in_progress: bool
    vacuum_phase: str | None = None
    vacuum_progress_pct: float | None = None
    # Sprint 12: the workload class (app/workload_class.py) and the inputs
    # behind it, this table's own storage-parameter overrides
    # ({"autovacuum_vacuum_threshold": "5000", …}), and the dead-row count
    # at which autovacuum starts on it (threshold + scale factor × live rows).
    workload_class: str | None = None
    n_tup_ins: int = 0
    n_tup_del: int = 0
    vacuum_threshold: int | None = None
    autovacuum_trigger: int | None = None
    overrides: dict[str, str] = {}


class TableHealthDetailResponse(BaseModel):
    # Same IndexFinding shape every other Advisor-style screen uses, plus the
    # raw supporting data behind those checks — every column's stats, not
    # just the ones that triggered a finding (routers/table_health.py).
    findings: list[IndexFinding]
    columns: list[TableColumnDetail]
    storage: TableStorageDetail
    autovacuum: TableAutovacuumDetail


class WaitEventSnapshotRow(BaseModel):
    category: str
    count: int


class WaitEventSnapshotResponse(BaseModel):
    total_active: int
    rows: list[WaitEventSnapshotRow]


class WaitEventSeries(BaseModel):
    category: str
    points: list[TrendPoint]


class NamedSeries(BaseModel):
    name: str
    points: list[TrendPoint]


class IoPanel(BaseModel):
    """One chart of the Trends "I/O" card (Sprint 14): one line per backend
    type for reads/writes, a single line for WAL and checkpoints."""

    key: str
    label: str
    unit: str
    series: list[NamedSeries]


class IoTrendsResponse(BaseModel):
    hours: int
    # False before PostgreSQL 16 (no pg_stat_io): reads are the current
    # database's only, with no per-backend split and no writes.
    per_backend: bool
    panels: list[IoPanel]


class HostTrendsResponse(BaseModel):
    hours: int
    configured: bool
    series: list[TrendSeries]


class WaitEventTrendResponse(BaseModel):
    hours: int
    series: list[WaitEventSeries]


class DashboardCategoryInfo(BaseModel):
    # Describes one toggleable Dashboard tile/widget for the Customize
    # panel — a static registry (routers/dashboard_settings.py), not tied to
    # whether this particular target currently has data for it (Replication
    # and Pooler, for instance, are always listed even on a target with
    # neither configured).
    key: str
    label: str
    description: str


class DashboardSettingsOut(BaseModel):
    categories: list[DashboardCategoryInfo]
    hidden_categories: list[str]
    updated_at: datetime | None = None
    # UX4: the charts section ("Show trends") is expanded.
    show_trends: bool = False
    # UX4: true = this user's own layout; false = the shared default.
    personal: bool = False


class DashboardSettingsUpdate(BaseModel):
    hidden_categories: list[str] = Field(max_length=100)
    # Absent = keep the current value.
    show_trends: bool | None = None


class TableHealthDeepScanStatus(BaseModel):
    # Same shape returned by the read-only summary (page load) and by the
    # Run Deep Scan Now button (after it finishes) — routers/table_health.py.
    last_run_at: datetime | None
    last_run_status: str | None  # "ok" | "error" | None (never run yet)
    last_run_error: str | None
    open_findings: int


# --- Workload Map (routers/workload_graph.py, app/workload_graph.py) --------


class WorkloadTopQuery(BaseModel):
    queryid: QueryIdText
    query: str
    db_time_ms: float
    calls: int


class WorkloadForeignKey(BaseModel):
    name: str
    child: str  # "schema.table"
    child_columns: list[str]
    parent: str
    parent_columns: list[str]
    indexed: bool  # the FK's columns lead some index on the child table


class WorkloadNode(BaseModel):
    id: str  # "schema.table"
    schema_: str = Field(alias="schema")
    table: str
    in_workload: bool  # touched by at least one tracked query (else: only an FK endpoint)
    db_time_ms: float
    share_pct: float
    query_count: int
    access_kinds: list[str]
    written: bool
    filter_columns: list[str]
    severity: str | None  # worst open finding on this table; None = none open
    total_bytes: int | None
    live_rows: int | None
    dead_pct: float | None
    # Counter growth over meta.stats_window_hours, summed over partitions.
    seq_scans: int | None
    seq_tup_read: int | None
    idx_scans: int | None
    writes: int | None
    hot_update_pct: float | None
    # Sprint 12 (app/workload_class.py), from the counter growth over the
    # window: queue | append_only | hot_update | mixed | quiet, or None.
    workload_class: str | None = None
    folded_children: int  # partitions / TimescaleDB chunks folded into this node
    top_queries: list[WorkloadTopQuery]

    model_config = {"populate_by_name": True}


class WorkloadColumnGroup(BaseModel):
    # One join condition between the edge's two tables. Different conditions
    # (sender_id and recipient_id, both to users.id) are separate groups.
    pairs: list[list[str]]  # [source column, target column]
    query_count: int
    db_time_ms: float
    share_pct: float
    foreign_key: str | None  # the FK covering this condition, if any
    source_indexed: bool
    target_indexed: bool
    nested_loop: bool


class WorkloadEdge(BaseModel):
    id: str
    source: str
    target: str
    kind: str  # "fk" | "no_fk" | "fk_unused"
    db_time_ms: float
    share_pct: float
    calls: int
    query_count: int
    column_pairs: list[list[str]]  # [source column, target column]
    join_types: list[str]
    join_strategies: list[str]
    source_indexed: bool
    target_indexed: bool
    column_groups: list[WorkloadColumnGroup]
    foreign_keys: list[WorkloadForeignKey]
    top_queries: list[WorkloadTopQuery]


class WorkloadQueryStatusCounts(BaseModel):
    ok: int
    needs_generic_plan: int
    explain_failed: int
    not_planned_yet: int


class WorkloadEdgeCounts(BaseModel):
    fk: int
    no_fk: int
    fk_unused: int


class WorkloadGraphMeta(BaseModel):
    hours: int
    until: datetime | None = None  # window end; None = now
    weight_basis: str  # "window" | "lifetime" (nothing ran in the window)
    tracked_queries: int
    query_status_counts: WorkloadQueryStatusCounts
    total_db_time_ms: float
    mapped_db_time_ms: float
    coverage_pct: float | None
    edge_counts: WorkloadEdgeCounts
    truncated_nodes: int
    stats_window_hours: float | None
    last_captured_at: datetime | None


class WorkloadGraphResponse(BaseModel):
    nodes: list[WorkloadNode]
    edges: list[WorkloadEdge]
    meta: WorkloadGraphMeta


class WorkloadTableQuery(BaseModel):
    queryid: QueryIdText
    query: str
    db_time_ms: float
    calls: int
    access_kinds: list[str]
    filter_columns: list[str]


class WorkloadTableIndex(BaseModel):
    name: str
    definition: str
    is_primary: bool
    is_unique: bool
    size_bytes: int | None
    idx_scan: int | None


class WorkloadTableFinding(BaseModel):
    id: str
    title: str | None
    severity: str | None
    category: str


class WorkloadTableDetailResponse(BaseModel):
    schema_: str = Field(alias="schema")
    table: str
    weight_basis: str
    queries: list[WorkloadTableQuery]
    query_count: int
    indexes: list[WorkloadTableIndex]
    index_usage_partial: bool  # TimescaleDB hypertable: chunk index scans not counted
    findings: list[WorkloadTableFinding]

    model_config = {"populate_by_name": True}


# --- Refactoring Advisor (routers/refactoring_advisor.py) --------------------


class RefactoringAdvisorResponse(BaseModel):
    findings: list[IndexFinding]
    meta: WorkloadGraphMeta  # the workload the findings were computed from


# --- Incident Time Machine (routers/timeline.py, app/time_machine.py) ---------


class TimelinePoint(BaseModel):
    ts: datetime
    value: float


class TimelineSeries(BaseModel):
    metric: str
    label: str
    unit: str
    points: list[TimelinePoint]


class LockRootBlocker(BaseModel):
    """Who was at the head of the lock chain at an incident's worst moment
    (Sprint 12, time_machine.py::main_root_blocker). Only pid and blocked
    are known for a blocker outside the snapshot (pid 0 = a prepared
    transaction). query is stored with literals masked."""

    pid: int
    blocked: int
    application_name: str | None = None
    usename: str | None = None
    state: str | None = None
    query: str | None = None
    xact_seconds: int | None = None
    state_seconds: int | None = None


class LockIncident(BaseModel):
    start: datetime
    end: datetime
    snapshots: int
    max_blocked: int
    max_wait_seconds: int | None
    root_blocker: LockRootBlocker | None = None


class TimelineMarker(BaseModel):
    at: datetime
    # plan_change | finding_opened | finding_resolved | restart | stats_reset | config_change
    # | collector_down | target_unreachable
    kind: str
    title: str
    detail: str | None
    severity: str | None
    ref: str | None  # queryid (as text — 64-bit) or finding id
    until: datetime | None = None  # end of a stretch (collector_down, target_unreachable)


class TimelineOutage(BaseModel):
    """A stretch with nothing collected (app/time_machine.py::collector_outages)."""

    kind: str  # collector_down | target_unreachable
    start: datetime
    end: datetime


class TimelineLogEvent(BaseModel):
    """One event from the server log (Sprint 15, app/server_logs.py). detail
    is only filled in on the moment view: deadlock processes and their
    masked queries, a lock wait's holders, a slow statement (masked)."""

    id: int
    at: datetime
    kind: str  # deadlock | lock_wait | temp_file | checkpoint | autovacuum | error | slow_query
    severity: str
    pid: int | None
    summary: str
    queryid: str | None = None  # as text — 64-bit
    detail: dict | None = None


class TimelineResponse(BaseModel):
    start: datetime
    end: datetime
    series: list[TimelineSeries]
    incidents: list[LockIncident]
    markers: list[TimelineMarker]
    outages: list[TimelineOutage] = []
    log_events: list[TimelineLogEvent] = []
    log_events_truncated: bool = False


class LockSession(BaseModel):
    pid: int
    blocked_by: list[int]  # 0 = a prepared transaction
    usename: str | None
    application_name: str | None
    backend_type: str | None
    state: str | None
    wait_event_type: str | None
    wait_event: str | None
    waiting_on: str | None
    # Seconds spent waiting for the lock (pg_locks.waitstart); before
    # PostgreSQL 14 the time since the last state change, an upper bound.
    wait_seconds: int | None = None
    query: str | None  # literals and comments removed
    query_seconds: int | None
    xact_seconds: int | None
    state_seconds: int | None


class LockTree(BaseModel):
    collected_at: datetime
    blocked_count: int
    max_wait_seconds: int | None
    root_pids: list[int]
    sessions: list[LockSession]


class MomentQuery(BaseModel):
    queryid: str
    query: str
    calls: int
    mean_exec_ms: float
    db_time_ms: float


class MomentFinding(BaseModel):
    id: str
    category: str
    title: str
    severity: str | None
    since: datetime


class TimelineMomentResponse(BaseModel):
    at: datetime
    lock_tree: LockTree | None
    previous_snapshot_at: datetime | None
    next_snapshot_at: datetime | None
    query_interval_end: datetime | None
    top_queries: list[MomentQuery]
    nearby: list[TimelineMarker]
    open_findings: list[MomentFinding]
    log_events: list[TimelineLogEvent] = []


class TimelineExplainRequest(BaseModel):
    start: datetime
    end: datetime


class TimelineExplainResponse(BaseModel):
    job_id: str
    status: str  # "pending" | "done" | "error"
    narrative: str | None = None
    facts: str | None = None  # exactly what was sent to the AI provider
    error: str | None = None


# --- What-if indexes (routers/what_if.py, app/what_if.py) --------------------


class WhatIfRequest(BaseModel):
    candidates: list[IndexCandidate]
    hours: int = 168


class WhatIfQueryResult(BaseModel):
    queryid: int
    query: str
    db_time_ms: float
    base_cost: float
    new_cost: float
    change_pct: float  # negative = cheaper with the index
    uses_index: bool
    # Full EXPLAIN (FORMAT JSON) before/after, for the plan statistics — only on
    # the queries whose plan picked the hypothetical index.
    plan_before: list | None = None
    plan_after: list | None = None


class WhatIfCandidateResult(BaseModel):
    schema_name: str
    table_name: str
    columns: list[str]
    ddl: str
    estimated_size_bytes: int | None
    error: str | None
    # "recommended": some query ≥ 20% cheaper and none ≥ 10% dearer;
    # "mixed": gains and regressions; "no_gain": used, but too little;
    # "unused": no plan picked it.
    verdict: str
    improved: int
    regressed: int
    unchanged: int
    weighted_improvement_pct: float  # DB-time-weighted cost reduction over the queries costed
    queries: list[WhatIfQueryResult]


class WhatIfResponse(BaseModel):
    hypopg_installed: bool
    hypopg_available: bool  # packaged on the server, so CREATE EXTENSION hypopg would work
    message: str | None
    queries_considered: int
    queries_skipped: int  # couldn't be planned (utility statements, $N on PostgreSQL < 16)
    candidates: list[WhatIfCandidateResult]


# --- Migration linter (routers/ddl_lint.py) ------------------------------------


class MigrationLintRequest(BaseModel):
    sql: str
    # Optional: with a target, the lint also predicts the impact from its
    # live state (sizes, sessions holding locks, traffic).
    target_id: uuid.UUID | None = None


class MigrationLock(BaseModel):
    relation: str
    schema_name: str | None = Field(default=None, alias="schema")
    name: str
    mode: str
    blocks: str  # "reads and writes" | "writes" | "nothing"
    via_index: bool

    model_config = {"populate_by_name": True}


class MigrationImpact(BaseModel):
    relation: str
    severity: str  # healthy | info | attention | critical
    text: str
    conflicting_sessions: int
    oldest_conflict_seconds: int | None = None
    total_bytes: int | None = None
    scans_per_second: float | None = None
    writes_per_second: float | None = None


class MigrationStatement(BaseModel):
    index: int
    line: int
    sql: str
    kind: str
    locks: list[MigrationLock]
    effect: str | None  # instant | rows | scan | index_build | rewrite
    effect_label: str | None
    in_transaction: bool
    notes: list[str]
    impacts: list[MigrationImpact]


class MigrationLintFinding(IndexFinding):
    rule: str
    statement_index: int
    line: int


class MigrationParseError(BaseModel):
    message: str
    line: int
    column: int


class MigrationLive(BaseModel):
    target_id: uuid.UUID
    server_version: int | None
    oldest_transaction_seconds: int | None
    checked_at: datetime


class MigrationLintResponse(BaseModel):
    overall_severity: str  # healthy | info | attention | critical
    statements: list[MigrationStatement]
    findings: list[MigrationLintFinding]
    parse_error: MigrationParseError | None
    live: MigrationLive | None


# --- Weekly health reports (routers/reports.py) --------------------------------


class HealthReportSummary(BaseModel):
    id: uuid.UUID
    target_id: uuid.UUID
    period_start: datetime
    period_end: datetime
    generated_at: datetime
    trigger: str  # "scheduled" | "manual"
    overall_severity: str
    open_critical: int
    open_attention: int
    opened: int
    resolved: int
    lock_incidents: int


class HealthReportsResponse(BaseModel):
    reports: list[HealthReportSummary]


class HealthReportOut(HealthReportSummary):
    title: str
    summary_lines: list[str]
    # The stored report content (app/health_report.py::build_report_data).
    data: dict


# --- Integrations (routers/integrations.py) ------------------------------------


class IntegrationsStatus(BaseModel):
    mcp_enabled: bool
    metrics_enabled: bool
    public_url: str | None
    mcp_tools: list[str]


class FeatureFlags(BaseModel):
    # The Workload Map's "3D map" view (FEATURE_WORKLOAD_3D).
    workload_map_3d: bool


# --- Prioritisation and finding lifecycle (Sprint 11) -------------------------

FINDING_OWNER_MAX_CHARS = 200
FINDING_COMMENT_MAX_CHARS = 2000
BULK_FINDINGS_MAX = 1000


class FindingStateOut(BaseModel):
    finding_id: str
    snoozed_until: datetime | None
    acknowledged_at: datetime | None
    owner: str | None
    comment: str | None
    # The snapshot saved with the state (None if the client sent none).
    finding: IndexFinding | None
    updated_at: datetime


class FindingStatesResponse(BaseModel):
    states: list[FindingStateOut]


class FindingStateUpdate(BaseModel):
    """Replaces the whole state. snoozed_until must be in the future (None
    ends a snooze); acknowledged keeps the original acknowledgement time
    when it was already set."""

    snoozed_until: datetime | None = None
    acknowledged: bool = False
    owner: str | None = Field(default=None, max_length=FINDING_OWNER_MAX_CHARS)
    comment: str | None = Field(default=None, max_length=FINDING_COMMENT_MAX_CHARS)
    finding: IndexFinding | None = None


class BulkFindingAction(BaseModel):
    action: str  # "snooze" | "archive"
    findings: list[IndexFinding] = Field(min_length=1, max_length=BULK_FINDINGS_MAX)
    snoozed_until: datetime | None = None  # required for "snooze"


class BulkFindingResult(BaseModel):
    action: str
    count: int


class PriorityItem(BaseModel):
    """One line of the Dashboard's "Top 5 this week" — an open finding from
    deep_scan_findings, not archived and not snoozed."""

    finding_id: str
    category: str
    severity: str
    title: str
    summary: str
    suggested_action: str
    schema_name: str | None = None
    table_name: str | None = None
    priority: FindingPriority
    first_seen_at: datetime
    # The last time a scan still found it (deep_scan_findings.last_seen_at).
    last_seen_at: datetime | None = None
    owner: str | None = None
    acknowledged_at: datetime | None = None


class PrioritiesResponse(BaseModel):
    items: list[PriorityItem]
    # Open attention/critical findings in total, and how many of those are
    # left out because they're archived or snoozed.
    open_total: int
    hidden_count: int


class MaintenanceWindowCreate(BaseModel):
    starts_at: datetime
    ends_at: datetime
    reason: str | None = Field(default=None, max_length=FINDING_OWNER_MAX_CHARS)


class MaintenanceWindowOut(BaseModel):
    id: uuid.UUID
    target_id: uuid.UUID
    starts_at: datetime
    ends_at: datetime
    reason: str | None
    created_at: datetime
    active: bool


class MaintenanceWindowsResponse(BaseModel):
    windows: list[MaintenanceWindowOut]
    active: bool


# --- Sprint 16: users, sessions and the audit log -------------------------------

USERNAME_PATTERN = r"^[A-Za-z0-9][A-Za-z0-9._@-]{1,62}$"
ROLE_PATTERN = r"^(viewer|dba|admin)$"


class CurrentUserOut(BaseModel):
    username: str
    role: str  # viewer | dba | admin
    kind: str = "user"  # user | api-token
    must_change_password: bool = False


class AuthStatus(BaseModel):
    user: CurrentUserOut | None = None
    session_idle_minutes: int


class LoginRequest(BaseModel):
    username: str = Field(min_length=1, max_length=64)
    password: str = Field(min_length=1, max_length=256)


class PasswordChangeRequest(BaseModel):
    current_password: str = Field(min_length=1, max_length=256)
    new_password: str = Field(min_length=1, max_length=256)


class UserOut(BaseModel):
    id: uuid.UUID
    username: str
    display_name: str | None = None
    role: str
    disabled: bool
    must_change_password: bool
    created_at: datetime
    updated_at: datetime
    last_login_at: datetime | None = None


class UsersResponse(BaseModel):
    users: list[UserOut]


class UserCreate(BaseModel):
    username: str = Field(pattern=USERNAME_PATTERN)
    display_name: str | None = Field(default=None, max_length=120)
    role: str = Field(pattern=ROLE_PATTERN)
    # A one-time password the admin hands over; the user must change it at
    # the first login.
    password: str = Field(min_length=1, max_length=256)


class UserUpdate(BaseModel):
    display_name: str | None = Field(default=None, max_length=120)
    role: str | None = Field(default=None, pattern=ROLE_PATTERN)
    disabled: bool | None = None


class PasswordReset(BaseModel):
    password: str = Field(min_length=1, max_length=256)


class AuditEntryOut(BaseModel):
    id: int
    at: datetime
    username: str
    actor_kind: str  # user | api-token | system
    target_id: uuid.UUID | None = None
    target_name: str | None = None
    action: str
    detail: str | None = None
    result: str  # ok | failed | refused
    error: str | None = None
    applied_action_id: uuid.UUID | None = None
    # The linked reversible change, if any: its state now, and whether it
    # can still be undone from the Audit log screen.
    applied_action_status: str | None = None
    can_undo: bool = False


class AuditLogResponse(BaseModel):
    entries: list[AuditEntryOut]
    # A full page came back: there may be older entries (pass before_id).
    has_more: bool


# --- UX3: "remind me later" on a standing warning --------------------------------


class NoticeSnoozeIn(BaseModel):
    days: int = Field(default=7, ge=1, le=30)


class NoticeSnoozeOut(BaseModel):
    target_id: uuid.UUID
    notice: str  # superuser
    until: datetime


class NoticeSnoozesResponse(BaseModel):
    snoozes: list[NoticeSnoozeOut]


# --- Sprint 16: fleet ------------------------------------------------------------


class FleetFinding(BaseModel):
    id: str
    title: str
    severity: str
    category: str


class FleetTarget(BaseModel):
    id: uuid.UUID
    name: str
    host: str
    dbname: str
    read_only: bool
    # False = collection paused on the Connections screen.
    active: bool
    # healthy | attention | critical | unknown — from the stored findings and
    # the last collection (a target that can't be reached is critical).
    health: str
    reachable: bool | None = None
    critical_count: int
    attention_count: int
    top_finding: FleetFinding | None = None
    pg_version: str | None = None
    pg_major: int | None = None
    eol_date: str | None = None
    # supported | ending (within 180 days) | eol | unknown
    eol_status: str
    size_bytes: int | None = None
    last_collected_at: datetime | None = None
    last_collection_status: str | None = None


class FleetResponse(BaseModel):
    targets: list[FleetTarget]


class FleetConfigDiffRow(BaseModel):
    name: str
    category: str | None = None
    left: str | None = None  # None = not set / not present on that side
    right: str | None = None
    left_source: str | None = None
    right_source: str | None = None
    # A value that can hold a password or a command line is compared but
    # not shown.
    hidden: bool = False


class FleetConfigDiffResponse(BaseModel):
    left_name: str
    right_name: str
    left_version: str | None = None
    right_version: str | None = None
    settings: list[FleetConfigDiffRow]
    extensions: list[FleetConfigDiffRow]
    same_settings_count: int
    errors: list[str] = []


# --- Sprint 16: safe-action pipeline ------------------------------------------------


class ActionPreviewStep(BaseModel):
    statement: str
    rollback: str | None = None
    # What is checked after this statement runs.
    verify: str
    # create_index | drop_index | alter_table | analyze | reindex
    kind: str


class ActionPreview(BaseModel):
    steps: list[ActionPreviewStep]
    reversible: bool
    notes: list[str] = []


class ActionStepResult(BaseModel):
    statement: str
    applied_action_id: uuid.UUID | None = None
    verified: bool | None = None
    verify_message: str | None = None


class ActionRunResult(BaseModel):
    ok: bool
    message: str
    steps: list[ActionStepResult] = []


class IndexApplyJob(BaseModel):
    """An Index Advisor Apply running in the background
    (routers/index_advisor.py): poll it until status leaves "running"."""

    job_id: str
    finding_id: str
    ddl: str
    statements: list[str]
    status: str  # running | done | error
    result: ActionRunResult | None = None
    error: str | None = None
    started_at: datetime
    finished_at: datetime | None = None


# --- Sprint 16: assistant -----------------------------------------------------------


class AssistantRequest(BaseModel):
    question: str = Field(min_length=3, max_length=500)
    # The browser's offset from UTC in minutes (JS getTimezoneOffset() * -1),
    # so "03:12" means 03:12 where the user is.
    tz_offset_minutes: int = Field(default=0, ge=-14 * 60, le=14 * 60)


class AssistantIndexCheck(BaseModel):
    ddl: str
    # recommended | mixed | no_gain | unused | not_checked | error
    verdict: str
    weighted_improvement_pct: float | None = None
    message: str | None = None


class AssistantResponse(BaseModel):
    job_id: str
    status: str  # pending | done | error
    answer: str | None = None
    window_start: datetime | None = None
    window_end: datetime | None = None
    facts: str | None = None
    provider: str | None = None
    masked: bool = False
    index_checks: list[AssistantIndexCheck] = []
    error: str | None = None
