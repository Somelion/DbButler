"""Impact score for every finding (Sprint 11): one number that answers
"what should I do first?" across all advisors.

    score = impact × confidence ÷ effort        (0–100, higher = do it sooner)

impact      0–100. The finding's severity, plus what it wastes (bytes on
            disk) or costs (share of database time), weighted by its risk
            class: a durability or availability risk (wraparound, fsync off,
            WAL archiving broken) weighs far more than a style hint (varchar
            (255), a low-cardinality index).
confidence  0.5–1.0. How sure the check is: a measured value is 1.0, an
            estimate from statistics 0.8, a heuristic read of the workload
            0.7, a check that couldn't decide ("unknown") 0.5.
effort      1.0 / 1.25 / 1.6 for a quick fix (one statement or setting), a
            moderate one (a rebuild, a few steps) or a project (a schema
            change, an upgrade).

Pure functions over the finding's plain fields (a dict or anything with
.get), so the same score comes out of the live API, the nightly deep scan
and the weekly report. The numbers it needs come from the finding's own
`detail` text, which already carries machine-readable key=value tokens
(bloat_bytes=…, index_bytes=…), and from drop_context.
"""

import math
import re
from collections.abc import Mapping
from dataclasses import asdict, dataclass

# --- Risk classes ------------------------------------------------------------

# (risk class, weight). Matched by finding-id prefix; the first match wins.
RISK_WEIGHTS = {
    "durability": 3.5,  # committed data can be lost or silently corrupted
    "availability": 3.0,  # the database can stop accepting writes or fill its disk
    "security": 1.5,
    "performance": 1.0,  # the default: time and space wasted, nothing at risk
    "hygiene": 0.5,  # style and long-term design hints
}

RISK_CLASS_PREFIXES: tuple[tuple[str, tuple[str, ...]], ...] = (
    (
        "durability",
        (
            "fsync-disabled",
            "full-page-writes-off",
            "synchronous-commit-off",
            "data-checksums-disabled",
            "wal-archiving-not-configured",
            "wal-archiving-failures",
            # Sprint 15: no recent backup to restore from.
            "backup-too-old",
            "backup-none-reported",
            "backup-stanza-failing",
            "backup-status-unavailable",
        ),
    ),
    (
        "availability",
        (
            "wraparound-",
            "mxid-wraparound-",
            "sequence-exhaustion-",
            "inactive-replication-slot-",
            "wal-directory-oversized",
            "xmin-holder-",
            "autovacuum-disabled-",
            "replication-lag-",
            "subscription-apply-worker-down-",
            "version-eol-",
            "connection-pool-high",
            "locks-blocked",
            "pooler-",
            # Sprint 12: timeouts keep one forgotten session from stalling everyone.
            "policy-",
            # Sprint 14: a full disk stops every write.
            "disk-full-forecast",
            "disk-space-low",
        ),
    ),
    (
        "security",
        (
            "ssl-disabled",
            "excess-superusers",
            "public-grant-",
            "rls-",
            "security-definer-search-path-",
            "audit-logging-gap",
            # Sprint 14
            "hba-",
            "password-encryption-md5",
            "md5-role-passwords",
            "login-roles-no-expiry",
            "non-tls-sessions",
        ),
    ),
    (
        "hygiene",
        (
            "varchar255-",
            "char-type-",
            "legacy-serial-",
            "naive-timestamp-",
            "boolean-as-int-",
            "jsonb-overuse-",
            "float-money-",
            "blob-in-db-",
            "low-cardinality-index-",
            "installed-extensions-summary",
            "recommended-extension-",
            "cold-columns-",
            "wide-row-",
            "denormalize-",
            "table-health-wide-column-",
            "table-health-low-stats-target-",
            "table-health-toast-heavy-",
            "pre-upgrade-",
            "random-page-cost-",
            "missing-partitioning-",
            "partition-candidate-",
            "uuid-fragmentation-",
            "select-star",
            "table-health-append-only-",
        ),
    ),
)

# --- Severity ----------------------------------------------------------------

# Before the risk weight. "unknown" sits above "info": the check couldn't
# decide, which is worth a look; "info" is a notice, not a problem.
SEVERITY_BASE = {"critical": 40.0, "attention": 20.0, "unknown": 8.0, "info": 4.0, "healthy": 2.0}

# --- Waste and cost ------------------------------------------------------------

MIB = 1024 * 1024
# 10 points per tenfold: 10 MB → 10, 100 MB → 20, 1 GB → 30, 10 GB+ → 40.
BYTES_POINTS_PER_DECADE = 10.0
MAX_BYTES_POINTS = 40.0
# A query taking 25% of all database time earns the full 40 points.
DB_TIME_POINTS_PER_PCT = 1.6
MAX_DB_TIME_POINTS = 40.0

# detail tokens that measure space a fix gives back, in order of preference.
# total_bytes (a table's whole size) is deliberately absent: a big table is
# not by itself waste.
WASTE_BYTE_TOKENS = ("bloat_bytes", "retained_bytes", "index_bytes")
DB_TIME_TOKEN = "db_time_pct"

_TOKEN_RE = re.compile(r"(?<![A-Za-z0-9_])([a-z_]+)=([0-9]+(?:\.[0-9]+)?)")

# --- Confidence ------------------------------------------------------------------

CONFIDENCE_MEASURED = 1.0
CONFIDENCE_ESTIMATE = 0.8
CONFIDENCE_HEURISTIC = 0.7
CONFIDENCE_UNDECIDED = 0.5
# An "unused" index verdict built on less than this much stats history is
# trusted a little less, even once it's old enough to suggest a DROP.
UNUSED_INDEX_FULL_CONFIDENCE_DAYS = 90
CONFIDENCE_YOUNG_STATS = 0.85

HEURISTIC_PREFIXES = (
    "select-star",
    "not-in-subquery",
    "deep-offset-pagination",
    "function-wrapped-column",
    "n-plus-one-signature",
    "disk-spill",
    "covering-index-",
    "value-skew-",
    "denormalize-",
    "missing-fk-join-",
    "missing-join-index-",
    "cold-columns-",
    "seq-scan-heavy-",
    "seq-scan-no-index-",
    "low-cardinality-index-",
    "table-health-dead-tuple-forecast-",
    "write-amplification-",
    "consolidate-index-",
    "table-health-autovacuum-tune-",
    "table-health-append-only-",
)

# --- Effort -----------------------------------------------------------------------

EFFORT_DIVISOR = {"quick": 1.0, "moderate": 1.25, "project": 1.6}

QUICK_PREFIXES = (
    "fsync-disabled",
    "full-page-writes-off",
    "synchronous-commit-off",
    "random-page-cost-",
    "pg-stat-statements-eviction",
    "autovacuum-disabled-",
    "dead-rows-",
    "autovacuum-stale-",
    "table-health-never-vacuumed-",
    "table-health-never-analyzed-",
    "table-health-dead-tuples-",
    "wraparound-",
    "mxid-wraparound-",
    "inactive-replication-slot-",
    "idle-tx-",
    "long-running-query-",
    "locks-blocked",
    "xmin-holder-",
    "excess-superusers",
    "public-grant-",
    "missing-fk-index-",
    "invalid-index-",
    "unused-index-",
    "duplicate-index-",
    "redundant-index-",
    "unused-fk-index-",
    "unvalidated-constraint-",
    "autovacuum-throttled",
    "table-health-autovacuum-tune-",
    "policy-",
    # Sprint 14: one line in pg_hba.conf / one setting, then a reload.
    "hba-",
    "password-encryption-md5",
    # Sprint 15: a few settings and a reload.
    "server-log-settings",
)

PROJECT_PREFIXES = (
    "version-eol-",
    "data-checksums-disabled",
    "sequence-exhaustion-",
    "float-money-",
    "varchar255-",
    "char-type-",
    "legacy-serial-",
    "naive-timestamp-",
    "boolean-as-int-",
    "jsonb-overuse-",
    "blob-in-db-",
    "missing-partitioning-",
    "partition-candidate-",
    "missing-primary-key-",
    "uuid-fragmentation-",
    "fk-type-mismatch-",
    "denormalize-",
    "wide-row-",
    "pre-upgrade-",
)

# A finding whose ready-made statement is one CREATE/DROP INDEX
# CONCURRENTLY is a quick fix whatever its id.
_QUICK_DDL_RE = re.compile(r"^\s*(CREATE|DROP)\s+INDEX\s+CONCURRENTLY\s", re.IGNORECASE)


@dataclass(frozen=True)
class Priority:
    score: float
    impact: float
    confidence: float
    effort: str  # "quick" | "moderate" | "project"
    risk_class: str  # a RISK_WEIGHTS key
    impact_bytes: int | None = None
    db_time_pct: float | None = None

    def as_dict(self) -> dict:
        return asdict(self)


def _get(finding, key, default=None):
    if isinstance(finding, Mapping):
        return finding.get(key, default)
    return getattr(finding, key, default)


def detail_tokens(detail: str | None) -> dict[str, float]:
    """key=number pairs in a finding's detail text ("idx_scan=0
    index_bytes=8192" → {"idx_scan": 0.0, "index_bytes": 8192.0}). The first
    occurrence of a key wins."""
    tokens: dict[str, float] = {}
    for key, value in _TOKEN_RE.findall(detail or ""):
        tokens.setdefault(key, float(value))
    return tokens


def risk_class(finding_id: str) -> str:
    for name, prefixes in RISK_CLASS_PREFIXES:
        if finding_id.startswith(prefixes):
            return name
    return "performance"


def impact_bytes(finding) -> int | None:
    """Space the fix would give back, when the finding says."""
    drop_context = _get(finding, "drop_context")
    if drop_context is not None:
        index_bytes = _get(drop_context, "index_bytes")
        if index_bytes:
            return int(index_bytes)
    tokens = detail_tokens(_get(finding, "detail"))
    for key in WASTE_BYTE_TOKENS:
        if tokens.get(key):
            return int(tokens[key])
    return None


def bytes_points(nbytes: int | None) -> float:
    if not nbytes or nbytes < MIB:
        return 0.0
    return min(MAX_BYTES_POINTS, BYTES_POINTS_PER_DECADE * math.log10(nbytes / MIB))


def db_time_points(pct: float | None) -> float:
    if not pct or pct <= 0:
        return 0.0
    return min(MAX_DB_TIME_POINTS, DB_TIME_POINTS_PER_PCT * pct)


def confidence(finding) -> float:
    finding_id = _get(finding, "id") or ""
    severity = _get(finding, "severity") or "unknown"
    if severity == "unknown":
        return CONFIDENCE_UNDECIDED
    detail = _get(finding, "detail") or ""
    if finding_id.startswith(HEURISTIC_PREFIXES):
        return CONFIDENCE_HEURISTIC
    if "method=estimate" in detail:
        return CONFIDENCE_ESTIMATE
    if finding_id.startswith("unused-index-"):
        drop_context = _get(finding, "drop_context")
        age = _get(drop_context, "stats_age_days") if drop_context is not None else None
        if age is not None and age < UNUSED_INDEX_FULL_CONFIDENCE_DAYS:
            return CONFIDENCE_YOUNG_STATS
    return CONFIDENCE_MEASURED


def effort(finding) -> str:
    finding_id = _get(finding, "id") or ""
    if finding_id.startswith(PROJECT_PREFIXES):
        return "project"
    if finding_id.startswith(QUICK_PREFIXES):
        return "quick"
    ddl = _get(finding, "recommended_ddl") or ""
    statements = [s for s in ddl.split(";") if s.strip()]
    if statements and all(_QUICK_DDL_RE.match(s) for s in statements):
        return "quick"
    return "moderate"


def score_finding(finding) -> Priority:
    """The priority of one finding — a dict (as stored in deep_scan_findings)
    or a model instance."""
    finding_id = _get(finding, "id") or ""
    severity = _get(finding, "severity") or "unknown"
    risk = risk_class(finding_id)
    nbytes = impact_bytes(finding)
    db_time = detail_tokens(_get(finding, "detail")).get(DB_TIME_TOKEN)
    raw = SEVERITY_BASE.get(severity, SEVERITY_BASE["unknown"]) + bytes_points(nbytes) + db_time_points(db_time)
    impact = min(100.0, raw * RISK_WEIGHTS[risk])
    conf = confidence(finding)
    eff = effort(finding)
    score = impact * conf / EFFORT_DIVISOR[eff]
    return Priority(
        score=round(score, 1),
        impact=round(impact, 1),
        confidence=conf,
        effort=eff,
        risk_class=risk,
        impact_bytes=nbytes,
        db_time_pct=db_time,
    )


# Only these are worth a place on a to-do list; "unknown", "info" and
# "healthy" findings still get a score (for sorting), never a Top 5 slot.
ACTIONABLE_SEVERITIES = frozenset({"attention", "critical"})

_SEVERITY_ORDER = {"critical": 0, "attention": 1}


def rank(entries: list, *, key=lambda entry: entry) -> list:
    """Sorts entries (anything key() turns into a finding) by priority,
    highest first; ties go to the more severe, then the original order."""
    decorated = [(score_finding(key(entry)), index, entry) for index, entry in enumerate(entries)]
    decorated.sort(
        key=lambda item: (
            -item[0].score,
            _SEVERITY_ORDER.get(_get(key(item[2]), "severity"), 2),
            item[1],
        )
    )
    return [entry for _priority, _index, entry in decorated]


def top_findings(entries: list, limit: int, *, key=lambda entry: entry) -> list:
    """The `limit` highest-priority actionable entries."""
    actionable = [entry for entry in entries if _get(key(entry), "severity") in ACTIONABLE_SEVERITIES]
    return rank(actionable, key=key)[:limit]


_RISK_REASON = {
    "durability": "risk of losing data",
    "availability": "risk of an outage",
    "security": "security exposure",
    "performance": None,
    "hygiene": "design hint",
}
_EFFORT_REASON = {"quick": "quick fix", "moderate": "a few steps", "project": "a project"}


def reason_text(priority: Priority, format_bytes) -> str:
    """One English line for the weekly report and the webhook: "risk of an
    outage · quick fix" or "2.1 GB to reclaim · a few steps". The UI builds
    its own, translated, from the same fields."""
    parts = []
    if _RISK_REASON.get(priority.risk_class):
        parts.append(_RISK_REASON[priority.risk_class])
    if priority.impact_bytes:
        parts.append(f"{format_bytes(priority.impact_bytes)} to reclaim")
    if priority.db_time_pct:
        parts.append(f"{priority.db_time_pct:.0f}% of database time")
    parts.append(_EFFORT_REASON[priority.effort])
    return " · ".join(parts)
