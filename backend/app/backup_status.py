"""Backup tool status (Sprint 15): when the newest pgBackRest or WAL-G
backup completed, read from the tool's Prometheus exporter — scraped
directly, or through an on-prem Prometheus (the same client as the host
metrics, app/host_metrics.py). DbButler never runs the backup tool itself.

Metrics read:
    pgBackRest (woblerr/pgbackrest_exporter)
        pgbackrest_backup_since_last_completion_seconds{stanza, backup_type}
            seconds since the newest full / diff / incr backup completed
        pgbackrest_stanza_status{stanza}   0 = ok, anything else = a problem
    WAL-G (wal-g exporters)
        walg_last_upload{type="basebackup"|"wal"|"xlog"}   Unix time of the
            newest upload of each kind
        walg_newest_basebackup             Unix time, in exporters that have it
        walg_backup_lag_seconds{backup_type}   seconds since the last backup-push

A reading is stored as completion *times* (not ages), so a status read a
few minutes ago still gives the right age when the Dashboard shows it.

The Backup & WAL tile (app/backup_advisor.py) uses the newest full or
differential backup: an incremental needs its full one, so it can't be
the measure of "last good backup". RPO comes from WAL archiving
(pg_stat_archiver.last_archived_time on the target, or WAL-G's last WAL
upload).
"""

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from app.host_metrics import Sample

TOOLS = ("pgbackrest", "walg")
SOURCE_KINDS = ("exporter", "prometheus")

PGBACKREST_SINCE = "pgbackrest_backup_since_last_completion_seconds"
PGBACKREST_STANZA_STATUS = "pgbackrest_stanza_status"
WALG_LAST_UPLOAD = "walg_last_upload"
WALG_NEWEST_BASEBACKUP = "walg_newest_basebackup"
WALG_BACKUP_LAG = "walg_backup_lag_seconds"
WANTED = {
    "pgbackrest": frozenset({PGBACKREST_SINCE, PGBACKREST_STANZA_STATUS}),
    "walg": frozenset({WALG_LAST_UPLOAD, WALG_NEWEST_BASEBACKUP, WALG_BACKUP_LAG}),
}

# A stored reading older than this is stale: the exporter or the job stopped.
STALE_AFTER = timedelta(minutes=30)
DEFAULT_MAX_AGE_HOURS = 36
# Before the limit is reached, a backup this far into it is worth a look.
ATTENTION_FRACTION = 0.75

CATEGORY = "backup advisor"


class BackupStatusError(Exception):
    """The exporter's answer doesn't hold the expected metrics."""


@dataclass
class BackupStatus:
    collected_at: datetime
    last_full_at: datetime | None = None
    last_diff_at: datetime | None = None
    last_incr_at: datetime | None = None
    last_wal_at: datetime | None = None  # WAL-G only
    stanzas: list[str] | None = None
    failing_stanzas: list[str] | None = None

    def to_json(self) -> dict:
        def iso(value):
            return value.isoformat() if value else None

        return {
            "collected_at": iso(self.collected_at),
            "last_full_at": iso(self.last_full_at),
            "last_diff_at": iso(self.last_diff_at),
            "last_incr_at": iso(self.last_incr_at),
            "last_wal_at": iso(self.last_wal_at),
            "stanzas": self.stanzas or [],
            "failing_stanzas": self.failing_stanzas or [],
        }

    @classmethod
    def from_json(cls, data: dict) -> "BackupStatus":
        def parse(key):
            value = data.get(key)
            return datetime.fromisoformat(value) if value else None

        return cls(
            collected_at=parse("collected_at"),
            last_full_at=parse("last_full_at"),
            last_diff_at=parse("last_diff_at"),
            last_incr_at=parse("last_incr_at"),
            last_wal_at=parse("last_wal_at"),
            stanzas=list(data.get("stanzas") or []),
            failing_stanzas=list(data.get("failing_stanzas") or []),
        )

    @property
    def last_good_at(self) -> datetime | None:
        """The newest full or differential backup."""
        candidates = [t for t in (self.last_full_at, self.last_diff_at) if t is not None]
        return max(candidates) if candidates else None


def _newest(current: datetime | None, candidate: datetime) -> datetime:
    return candidate if current is None or candidate > current else current


def _from_epoch(value: float) -> datetime | None:
    if value <= 0:
        return None
    try:
        return datetime.fromtimestamp(value, tz=timezone.utc)
    except (OverflowError, OSError, ValueError):
        return None


def status_from_samples(tool: str, samples: list[Sample], now: datetime, stanza: str | None = None) -> BackupStatus:
    """A BackupStatus from the exporter's samples. With `stanza`, only that
    pgBackRest stanza counts. Raises BackupStatusError when none of the
    metrics this tool's exporter should have are present."""
    status = BackupStatus(collected_at=now)
    found = False
    if tool == "pgbackrest":
        stanzas: set[str] = set()
        failing: set[str] = set()
        for sample in samples:
            name = sample.labels.get("stanza", "")
            if stanza and name != stanza:
                continue
            if sample.name == PGBACKREST_STANZA_STATUS:
                found = True
                stanzas.add(name)
                if sample.value != 0:
                    failing.add(name)
            elif sample.name == PGBACKREST_SINCE:
                found = True
                stanzas.add(name)
                if sample.value < 0:
                    continue
                completed = now - timedelta(seconds=sample.value)
                kind = sample.labels.get("backup_type", "")
                if kind == "full":
                    status.last_full_at = _newest(status.last_full_at, completed)
                elif kind == "diff":
                    status.last_diff_at = _newest(status.last_diff_at, completed)
                elif kind == "incr":
                    status.last_incr_at = _newest(status.last_incr_at, completed)
        status.stanzas = sorted(stanzas)
        status.failing_stanzas = sorted(failing)
        if stanza and not found:
            raise BackupStatusError(f"The exporter reports no pgBackRest stanza named {stanza}.")
    elif tool == "walg":
        for sample in samples:
            if sample.name == WALG_LAST_UPLOAD:
                found = True
                at = _from_epoch(sample.value)
                kind = sample.labels.get("type", "")
                if at is None:
                    continue
                if kind == "basebackup":
                    status.last_full_at = _newest(status.last_full_at, at)
                elif kind in ("wal", "xlog"):
                    status.last_wal_at = _newest(status.last_wal_at, at)
            elif sample.name == WALG_NEWEST_BASEBACKUP:
                found = True
                at = _from_epoch(sample.value)
                if at is not None:
                    status.last_full_at = _newest(status.last_full_at, at)
            elif sample.name == WALG_BACKUP_LAG and sample.value >= 0:
                found = True
                status.last_full_at = _newest(status.last_full_at, now - timedelta(seconds=sample.value))
    else:
        raise BackupStatusError(f"Unknown backup tool: {tool}")
    if not found:
        label = "pgBackRest" if tool == "pgbackrest" else "WAL-G"
        raise BackupStatusError(f"No {label} exporter metrics found in the answer.")
    return status


def _age_text(delta: timedelta) -> str:
    hours = delta.total_seconds() / 3600
    if hours < 1:
        return f"{max(1, round(delta.total_seconds() / 60))} min"
    if hours < 48:
        return f"{hours:.0f} h"
    return f"{hours / 24:.0f} days"


def describe_status(status: BackupStatus, now: datetime) -> str:
    """One line for the Connections screen."""
    parts = []
    for label, at in (("full", status.last_full_at), ("diff", status.last_diff_at), ("incr", status.last_incr_at)):
        if at is not None:
            parts.append(f"last {label} {_age_text(now - at)} ago")
    if status.last_wal_at is not None:
        parts.append(f"last WAL upload {_age_text(now - status.last_wal_at)} ago")
    if status.stanzas:
        parts.append(f"stanza{'s' if len(status.stanzas) != 1 else ''} {', '.join(status.stanzas)}")
    if status.failing_stanzas:
        parts.append(f"failing: {', '.join(status.failing_stanzas)}")
    return "; ".join(parts) or "no completed backup reported"


def backup_source_findings(
    tool: str,
    status: BackupStatus | None,
    max_age_hours: int,
    now: datetime,
    error: str | None = None,
) -> list[dict]:
    """Findings from the stored backup tool status:
      backup-too-old            newest full/diff older than max_age_hours (critical),
                                or 75% of the way there (attention)
      backup-none-reported      the exporter reports no full/diff backup (critical)
      backup-stanza-failing     pgbackrest_stanza_status not ok (critical)
      backup-status-unavailable the exporter couldn't be read, or the last
                                reading is stale (attention: unknown, not bad)"""
    label = "pgBackRest" if tool == "pgbackrest" else "WAL-G"
    if status is None or status.collected_at is None or now - status.collected_at > STALE_AFTER:
        when = (
            f"the last reading is from {status.collected_at.isoformat()}"
            if status is not None and status.collected_at is not None
            else "no reading yet"
        )
        return [
            {
                "id": "backup-status-unavailable",
                "category": CATEGORY,
                "severity": "attention",
                "title": f"{label} backup status can't be read",
                "summary": (
                    f"DbButler couldn't read the {label} exporter ({error or when}), so it can't tell when "
                    "the last good backup was taken."
                ),
                "detail": f"tool={tool} error={error or 'none'} stale_after_min={int(STALE_AFTER.total_seconds() // 60)}",
                "suggested_action": "Check that the exporter is running and reachable (Connections → Backup tool).",
            }
        ]

    findings = []
    if status.failing_stanzas:
        findings.append(
            {
                "id": "backup-stanza-failing",
                "category": CATEGORY,
                "severity": "critical",
                "title": f"pgBackRest reports a problem with stanza {', '.join(status.failing_stanzas)}",
                "summary": (
                    "pgbackrest_stanza_status isn't ok: the repository is missing, unreadable or its "
                    "WAL archive is broken. New backups or point-in-time recovery may fail."
                ),
                "detail": f"failing_stanzas={','.join(status.failing_stanzas)}",
                "suggested_action": "Run `pgbackrest info` and `pgbackrest check --stanza=<name>` on the backup host.",
            }
        )

    last_good = status.last_good_at
    limit = timedelta(hours=max_age_hours)
    if last_good is None:
        findings.append(
            {
                "id": "backup-none-reported",
                "category": CATEGORY,
                "severity": "critical",
                "title": f"{label} reports no completed full or differential backup",
                "summary": (
                    "The exporter answers, but lists no full or differential backup to restore from."
                    + (" Incremental backups alone can't be restored without their full backup." if status.last_incr_at else "")
                ),
                "detail": f"tool={tool} last_incr_at={status.last_incr_at.isoformat() if status.last_incr_at else 'none'}",
                "suggested_action": "Take a full backup and check the backup schedule.",
            }
        )
    else:
        age = now - last_good
        if age > limit * ATTENTION_FRACTION:
            critical = age > limit
            findings.append(
                {
                    "id": "backup-too-old",
                    "category": CATEGORY,
                    "severity": "critical" if critical else "attention",
                    "title": f"Last good backup was {_age_text(age)} ago"
                    + (f", over the {max_age_hours} h limit" if critical else f", near the {max_age_hours} h limit"),
                    "summary": (
                        f"The newest full or differential {label} backup completed at {last_good.isoformat()}. "
                        "Restoring now would need every WAL file since then, and a lost or broken one means "
                        "losing everything after it."
                    ),
                    "detail": f"last_good_at={last_good.isoformat()} age_hours={age.total_seconds() / 3600:.1f} "
                    f"max_age_hours={max_age_hours}",
                    "suggested_action": (
                        "Check the backup job's schedule and its last run's log on the backup host. Change the "
                        "limit under Connections → Backup tool if backups are meant to be less frequent."
                    ),
                }
            )
    return findings


def rpo_seconds(status: BackupStatus | None, last_archived_time: datetime | None, now: datetime) -> float | None:
    """How much would be lost if the server died now, roughly: the time
    since the newest WAL reached the archive. From the target's
    pg_stat_archiver, or WAL-G's last WAL upload when that's newer. On an
    idle server WAL only switches every archive_timeout, so this reads high
    without anything being wrong — shown as a number, never judged."""
    candidates = [t for t in (last_archived_time, status.last_wal_at if status else None) if t is not None]
    if not candidates:
        return None
    return max(0.0, (now - max(candidates)).total_seconds())
