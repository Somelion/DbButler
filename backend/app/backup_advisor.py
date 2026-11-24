"""Backup & WAL Health Advisor analyzers — pure functions over
pg_stat_archiver / pg_ls_waldir() / GUC values (routers/backup_advisor.py).
Another complete blind spot before this: nothing else in the app reads WAL
archiving status or the WAL directory's own size. Actual restore-testing
automation is deliberately out of scope — this app only ever connects to
the target over SQL, with no filesystem/log access to whatever host runs
it, so it can detect that archiving has stopped or that WAL isn't being
cleaned up, but never whether a backup is actually restorable.
"""

from app.schemas import CategoryStatus
from app.severity import WAL_DIR_SIZE_ATTENTION_RATIO, wal_archiving_severity, wal_dir_size_severity, worse

CATEGORY = "backup advisor"


def find_archive_mode_off_findings(archive_mode: str) -> list[dict]:
    """archive_mode: 'off' | 'on' | 'always'. Informational (`unknown`), not
    a hard warning: an external tool (pgBackRest, WAL-G) that manages its
    own WAL archiving via a wrapped archive_command would show archive_mode
    on, so 'off' really does usually mean no WAL-based backup strategy at
    all exists — but this app has no way to fully rule out something
    unusual, so it stays a nudge rather than an alarm."""
    if archive_mode != "off":
        return []
    return [
        {
            "id": "wal-archiving-not-configured",
            "category": CATEGORY,
            "severity": "unknown",
            "title": "WAL archiving is not configured",
            "summary": (
                "archive_mode is off, so there's no point-in-time recovery beyond whatever periodic "
                "base backups exist — a base backup alone can only restore to the moment it was taken."
            ),
            "detail": "archive_mode=off",
            "suggested_action": (
                "If an external tool (pgBackRest, WAL-G, etc.) manages backups and its own WAL "
                "archiving separately, this is expected and can be ignored. Otherwise, consider "
                "enabling archive_mode and setting archive_command to get point-in-time recovery."
            ),
        }
    ]


def find_wal_archiving_failure_findings(
    archive_mode: str, failed_count: int, last_archived_time, last_failed_time, last_failed_wal
) -> list[dict]:
    """Skipped entirely when archiving isn't configured (find_archive_mode_
    off_findings above already covers that case) — a failed_count left over
    from before archiving was disabled would otherwise be misleading."""
    if archive_mode == "off":
        return []
    severity = wal_archiving_severity(failed_count, last_archived_time, last_failed_time)
    if severity == "healthy":
        return []

    currently_stuck = severity == "critical"
    title = (
        f"WAL archiving is currently failing (last failure: {last_failed_wal})"
        if currently_stuck
        else f"WAL archiving has failed {failed_count:,} time{'s' if failed_count != 1 else ''} since the last reset"
    )
    summary = (
        "archive_command is currently failing — WAL keeps piling up on disk until this is fixed, and "
        "there's a growing gap in point-in-time recovery coverage."
        if currently_stuck
        else "archive_command has failed before but has since recovered — worth confirming whatever "
        "caused it (destination full, permissions, network) doesn't recur."
    )
    return [
        {
            "id": "wal-archiving-failures",
            "category": CATEGORY,
            "severity": severity,
            "title": title,
            "summary": summary,
            "detail": (
                f"failed_count={failed_count} "
                f"last_archived_time={last_archived_time.isoformat() if last_archived_time else 'never'} "
                f"last_failed_time={last_failed_time.isoformat() if last_failed_time else 'never'} "
                f"last_failed_wal={last_failed_wal or 'n/a'}"
            ),
            "suggested_action": (
                "Check the archive_command's destination (disk space, permissions, network "
                "reachability) and the server log around the last failure time."
            ),
        }
    ]


def find_wal_dir_size_findings(wal_dir_bytes: int | None, max_wal_size_bytes: int) -> list[dict]:
    """wal_dir_bytes is None when the monitoring role may not call
    pg_ls_waldir(): a notice saying so, instead of the size check."""
    if wal_dir_bytes is None:
        return [
            {
                "id": "wal-directory-size-not-visible",
                "category": CATEGORY,
                "severity": "info",
                "title": "WAL directory size can't be checked",
                "summary": (
                    "The role DbButler connects as may not call pg_ls_waldir(), so the size of pg_wal isn't "
                    "checked. WAL archiving status is still checked. A WAL directory that keeps growing "
                    "(failed archiving, a stuck replication slot) won't be flagged until this is granted."
                ),
                "detail": "permission denied for function pg_ls_waldir (needs superuser or pg_monitor)",
                "suggested_action": (
                    "Grant the monitoring role pg_monitor (GRANT pg_monitor TO <role>;), or only this function: "
                    "GRANT EXECUTE ON FUNCTION pg_catalog.pg_ls_waldir() TO <role>;"
                ),
            }
        ]
    severity = wal_dir_size_severity(wal_dir_bytes, max_wal_size_bytes)
    if severity in ("healthy", "unknown"):
        return []
    wal_dir_mb = wal_dir_bytes / (1024 * 1024)
    max_wal_size_mb = max_wal_size_bytes / (1024 * 1024)
    return [
        {
            "id": "wal-directory-oversized",
            "category": CATEGORY,
            "severity": severity,
            "title": f"WAL directory is {wal_dir_mb / max_wal_size_mb:.1f}x max_wal_size",
            "summary": (
                f"pg_wal is using {wal_dir_mb:,.0f} MB against a configured max_wal_size of "
                f"{max_wal_size_mb:,.0f} MB. Postgres can exceed this target between checkpoints, but a "
                "gap this large usually means something is preventing WAL cleanup — failed archiving, "
                "a stalled or orphaned replication slot, or a stuck replication connection."
            ),
            "detail": f"wal_dir_bytes={wal_dir_bytes} max_wal_size_bytes={max_wal_size_bytes}",
            "suggested_action": (
                "Check this Advisor's WAL archiving findings above and the Replication Advisor tab for "
                "an inactive slot retaining WAL; if neither applies, check for a long-running "
                "replication connection or a checkpoint that isn't completing."
            ),
        }
    ]


def build_backup_status(
    archive_mode: str,
    failed_count: int,
    last_archived_time,
    last_failed_time,
    last_failed_wal,
    wal_dir_bytes: int | None,
    max_wal_size_bytes: int,
) -> tuple[CategoryStatus, list[dict]]:
    """Rolls all three Backup & WAL Health checks into one Dashboard tile —
    same "reuse the Advisor's own finding functions, never a parallel
    calculation" reasoning as replication_advisor.py::build_replication_status."""
    findings = (
        find_archive_mode_off_findings(archive_mode)
        + find_wal_archiving_failure_findings(archive_mode, failed_count, last_archived_time, last_failed_time, last_failed_wal)
        + find_wal_dir_size_findings(wal_dir_bytes, max_wal_size_bytes)
    )
    severity = "healthy"
    for finding in findings:
        severity = worse(severity, finding["severity"])

    # Archiving off can't be "healthy": nothing here can tell whether
    # backups exist at all, so the tile shows the unknown state instead of a
    # green check next to "not configured" (Sprint 10). A real problem
    # (oversized pg_wal) still wins.
    if archive_mode == "off" and severity == "healthy":
        severity = "unknown"

    # The ratio is pg_wal's size against max_wal_size, the WAL Postgres aims
    # to keep between checkpoints: below 1× is normal, a warning starts at
    # WAL_DIR_SIZE_ATTENTION_RATIO. Spelled out so "0.3x" means something.
    ratio = (wal_dir_bytes / max_wal_size_bytes) if max_wal_size_bytes and wal_dir_bytes is not None else None
    wal_text = (
        f"pg_wal is {ratio:.1f}× max_wal_size (normal below {WAL_DIR_SIZE_ATTENTION_RATIO:.0f}×)"
        if ratio is not None
        else None
    )
    if archive_mode == "off":
        value = "Not set up"
        detail = "WAL archiving is off — point-in-time recovery unknown"
        if wal_text:
            detail += f" · {wal_text}"
    else:
        value = "Archiving on"
        if wal_text:
            detail = wal_text
        elif wal_dir_bytes is None:
            detail = "WAL size not visible (needs pg_monitor)"
        else:
            detail = "WAL size unknown"
    archiving_failure = next((f for f in findings if f["id"] == "wal-archiving-failures"), None)
    if archiving_failure is not None:
        value = "Archiving failing" if archiving_failure["severity"] == "critical" else "Archiving had errors"
    elif ratio is not None and severity in ("attention", "critical"):
        value = f"pg_wal {ratio:.1f}×"

    return (
        CategoryStatus(key="backup", label="Backup & WAL", severity=severity, value=value, detail=detail),
        findings,
    )
