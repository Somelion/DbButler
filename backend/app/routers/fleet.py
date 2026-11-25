"""Fleet page (Sprint 16): every database on one screen, and a config
diff between any two of them.

The fleet list reads only DbButler's store (stored findings, the newest
collector heartbeat and database size), so it stays fast with many
databases and doesn't touch any of them. The config diff connects to both
databases and reads pg_settings, pg_extension and the server version.
"""

import uuid
from datetime import date, datetime, timezone

import psycopg
from fastapi import APIRouter, HTTPException

from app.db.store import store_conn
from app.fleet import SettingRow, diff_extensions, diff_settings, eol_status, fleet_health, pg_major
from app.logging_setup import first_line
from app.priority import top_findings
from app.schemas import FleetConfigDiffResponse, FleetConfigDiffRow, FleetFinding, FleetResponse, FleetTarget
from app.target_conn import connect_to_target

router = APIRouter(prefix="/api/fleet", tags=["fleet"])

FLEET_SQL = """
    SELECT t.id, t.name, t.host, t.dbname, t.read_only, t.is_active, t.detected_pg_version, t.last_test_ok,
           hb.beat_at, hb.status, size.value
    FROM targets t
    LEFT JOIN LATERAL (
        SELECT beat_at, status FROM collector_heartbeats h
        WHERE h.target_id = t.id ORDER BY beat_at DESC LIMIT 1
    ) hb ON true
    LEFT JOIN LATERAL (
        SELECT value FROM metric_points m
        WHERE m.target_id = t.id AND m.metric_name = 'database_size_bytes'
        ORDER BY collected_at DESC LIMIT 1
    ) size ON true
    ORDER BY lower(t.name)
"""

# Open stored findings, without the archived and the snoozed ones (the same
# set the Dashboard's Top 5 leaves out).
OPEN_FINDINGS_SQL = """
    SELECT f.target_id, f.finding
    FROM deep_scan_findings f
    WHERE f.status = 'open'
      AND NOT EXISTS (
          SELECT 1 FROM archived_findings a WHERE a.target_id = f.target_id AND a.finding_id = f.finding_id
      )
      AND NOT EXISTS (
          SELECT 1 FROM finding_states s
          WHERE s.target_id = f.target_id AND s.finding_id = f.finding_id AND s.snoozed_until > now()
      )
"""


@router.get("", response_model=FleetResponse)
def get_fleet():
    with store_conn() as conn, conn.cursor() as cur:
        cur.execute(FLEET_SQL)
        target_rows = cur.fetchall()
        cur.execute(OPEN_FINDINGS_SQL)
        finding_rows = cur.fetchall()

    findings: dict[uuid.UUID, list[dict]] = {}
    for target_id, finding in finding_rows:
        if isinstance(finding, dict):
            findings.setdefault(target_id, []).append(finding)

    now = datetime.now(timezone.utc)
    today = date.today()
    targets = []
    for (
        target_id,
        name,
        host,
        dbname,
        read_only,
        active,
        version,
        last_test_ok,
        beat_at,
        beat_status,
        size,
    ) in target_rows:
        own = findings.get(target_id, [])
        critical = sum(1 for f in own if f.get("severity") == "critical")
        attention = sum(1 for f in own if f.get("severity") == "attention")
        health, reachable = fleet_health(
            active=active,
            last_beat_at=beat_at,
            last_beat_status=beat_status,
            last_test_ok=last_test_ok,
            critical=critical,
            attention=attention,
            now=now,
        )
        top = top_findings(own, 1)
        major = pg_major(version)
        eol_date, eol = eol_status(major, today)
        targets.append(
            FleetTarget(
                id=target_id,
                name=name,
                host=host,
                dbname=dbname,
                read_only=read_only,
                active=active,
                health=health,
                reachable=reachable,
                critical_count=critical,
                attention_count=attention,
                top_finding=(
                    FleetFinding(
                        id=str(top[0].get("id", "")),
                        title=str(top[0].get("title", "")),
                        severity=str(top[0].get("severity", "")),
                        category=str(top[0].get("category", "")),
                    )
                    if top
                    else None
                ),
                pg_version=version,
                pg_major=major,
                eol_date=eol_date,
                eol_status=eol,
                size_bytes=int(size) if size is not None else None,
                last_collected_at=beat_at,
                last_collection_status=beat_status,
            )
        )
    return FleetResponse(targets=targets)


SETTINGS_SQL = "SELECT name, setting, unit, source, category FROM pg_settings"
EXTENSIONS_SQL = "SELECT extname, extversion FROM pg_extension"


def _read_config(target_id: uuid.UUID) -> tuple[str | None, list[SettingRow], dict[str, str]]:
    with connect_to_target(target_id) as conn, conn.cursor() as cur:
        cur.execute("SHOW server_version")
        version = cur.fetchone()[0]
        cur.execute(SETTINGS_SQL)
        settings_rows = [SettingRow(*row) for row in cur.fetchall()]
        cur.execute(EXTENSIONS_SQL)
        extensions = dict(cur.fetchall())
    return version, settings_rows, extensions


def _target_name(target_id: uuid.UUID) -> str:
    with store_conn() as conn, conn.cursor() as cur:
        cur.execute("SELECT name FROM targets WHERE id = %s", (target_id,))
        row = cur.fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail="Target not found")
    return row[0]


@router.get("/config-diff", response_model=FleetConfigDiffResponse)
def config_diff(left: uuid.UUID, right: uuid.UUID):
    """Settings set on either database (not left at their default) whose
    values differ, extensions that differ, and both versions. Values that
    can hold a password (primary_conninfo, archive_command, …) are compared
    but shown only as "(set)"."""
    if left == right:
        raise HTTPException(status_code=422, detail="Pick two different databases.")
    left_name, right_name = _target_name(left), _target_name(right)
    errors = []
    sides = {}
    for key, target_id, name in (("left", left, left_name), ("right", right, right_name)):
        try:
            sides[key] = _read_config(target_id)
        except psycopg.Error as exc:
            errors.append(f"Couldn't read {name}: {first_line(exc)}")
            sides[key] = (None, [], {})
    if len(errors) == 2:
        raise HTTPException(status_code=502, detail=" ".join(errors))

    left_version, left_settings, left_ext = sides["left"]
    right_version, right_settings, right_ext = sides["right"]
    rows, same = diff_settings(left_settings, right_settings) if not errors else ([], 0)
    extension_rows = diff_extensions(left_ext, right_ext) if not errors else []
    return FleetConfigDiffResponse(
        left_name=left_name,
        right_name=right_name,
        left_version=left_version,
        right_version=right_version,
        settings=[FleetConfigDiffRow(**row) for row in rows],
        extensions=[FleetConfigDiffRow(**row) for row in extension_rows],
        same_settings_count=same,
        errors=errors,
    )
