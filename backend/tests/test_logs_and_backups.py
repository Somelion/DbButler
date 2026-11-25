"""Sprint 15: server log parsing and masking, the log readers, backup tool
status and the Backup tile, the logging settings check, and the store
plumbing (migration, jobs, retention)."""

import csv
import gzip
import io
import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from fastapi import HTTPException

from app import scheduler
from app.backup_advisor import BackupSourceState, build_backup_status
from app.backup_status import (
    BackupStatus,
    BackupStatusError,
    backup_source_findings,
    describe_status,
    rpo_seconds,
    status_from_samples,
)
from app.config_advisor import find_server_log_settings_findings
from app.host_metrics import Sample, prometheus_query
from app.log_reader import (
    INITIAL_TAIL_BYTES,
    LogSourceError,
    read_directory,
    read_via_sql,
    resolve_log_directory,
    zone_from_name,
)
from app.priority import risk_class, score_finding
from app.routers.server_logs import _gunzip_capped
from app.server_logs import (
    classify,
    complete_prefix_length,
    detect_format,
    log_event_facts,
    mask_auto_explain,
    parse_log,
    parse_log_time,
    query_shape,
)

NOW = datetime(2026, 11, 25, 12, 0, tzinfo=timezone.utc)
SECRET = "alice@example.com"


def jsonlog(**fields) -> bytes:
    record = {
        "timestamp": "2026-11-25 10:15:30.123 UTC",
        "user": "app",
        "dbname": "shop",
        "pid": 101,
        "session_id": "abc.1",
        "line_num": 1,
        "error_severity": "LOG",
        "application_name": "billing",
        "backend_type": "client backend",
    }
    record.update(fields)
    return (json.dumps(record) + "\n").encode()


def csvlog(**fields) -> bytes:
    from app.server_logs import CSV_COLUMNS

    values = {
        "timestamp": "2026-11-25 10:15:30.123 UTC",
        "user": "app",
        "dbname": "shop",
        "pid": "101",
        "session_id": "abc.1",
        "line_num": "1",
        "error_severity": "LOG",
    }
    values.update(fields)
    out = io.StringIO()
    csv.writer(out, lineterminator="\n").writerow([values.get(name, "") for name in CSV_COLUMNS])
    return out.getvalue().encode()


DEADLOCK_DETAIL = (
    "Process 101 waits for ShareLock on transaction 900; blocked by process 202.\n"
    "Process 202 waits for ShareLock on transaction 901; blocked by process 101.\n"
    f"Process 101: UPDATE accounts SET email = '{SECRET}' WHERE id = 1\n"
    "Process 202: UPDATE accounts\n  SET balance = balance + 100 WHERE id = 2"
)


# --- Timestamps and formats ---------------------------------------------------------------


def test_parse_log_time_offsets_abbreviations_and_default_zone():
    assert parse_log_time("2026-11-25 10:15:30.123 UTC") == datetime(2026, 11, 25, 10, 15, 30, 123000, timezone.utc)
    assert parse_log_time("2026-11-25 12:15:30 +02") == datetime(2026, 11, 25, 10, 15, 30, tzinfo=timezone.utc)
    assert parse_log_time("2026-11-25 12:15:30 +0530").utcoffset() == timedelta(hours=5, minutes=30)
    assert parse_log_time("2026-11-25 12:15:30 EET") == datetime(2026, 11, 25, 10, 15, 30, tzinfo=timezone.utc)
    custom = timezone(timedelta(hours=-3))
    assert parse_log_time("2026-11-25 07:15:30 XYZ", custom) == datetime(2026, 11, 25, 10, 15, 30, tzinfo=timezone.utc)
    assert parse_log_time("not a time") is None
    assert parse_log_time(None) is None


def test_zone_from_name_falls_back_to_utc():
    assert zone_from_name(None)[1] == "UTC"
    assert zone_from_name("No/Such_Zone")[1] == "UTC"
    assert zone_from_name("utc")[1] == "UTC"


def test_detect_format():
    assert detect_format(jsonlog(message="x")) == "jsonlog"
    assert detect_format(csvlog(message="x")) == "csvlog"
    assert detect_format(b"2026-11-25 10:00:00 UTC [12] LOG:  stderr line\n") == "csvlog"  # a timestamp start
    assert detect_format(b"LOG:  database system is ready\n") is None


def test_complete_prefix_holds_back_a_half_written_record():
    line = jsonlog(message="checkpoint starting: time")
    assert complete_prefix_length(line + line[:20], "jsonlog") == len(line)
    multi = csvlog(message="first line\nsecond line")
    assert b"\n" in multi[:-1]  # the message's newline sits inside quotes
    assert complete_prefix_length(multi + multi[:30], "csvlog") == len(multi)
    assert complete_prefix_length(multi[:30], "csvlog") == 0


# --- Events and masking ----------------------------------------------------------------------


def test_deadlock_event_has_both_processes_and_masked_queries():
    data = jsonlog(
        error_severity="ERROR",
        state_code="40P01",
        message="deadlock detected",
        detail=DEADLOCK_DETAIL,
        statement=f"UPDATE accounts SET email = '{SECRET}' WHERE id = 1",
        query_id=4242,
    )
    result = parse_log(data, "jsonlog")
    assert result.records == 1
    (event,) = result.events
    assert event.kind == "deadlock"
    assert event.occurred_at == datetime(2026, 11, 25, 10, 15, 30, 123000, timezone.utc)
    assert event.queryid == 4242
    assert "202" in event.summary
    processes = {p["pid"]: p for p in event.detail["processes"]}
    assert set(processes) == {101, 202}
    assert processes[101]["blocked_by"] == 202 and processes[101]["waits_for"] == "ShareLock"
    assert processes[101]["on"] == "transaction 900"
    assert processes[101]["query"] == "UPDATE accounts SET email = 'str_1' WHERE id = num_1"
    assert "balance + num_1" in processes[202]["query"]  # a wrapped query line is kept
    assert SECRET not in json.dumps(event.detail) and SECRET not in event.summary
    assert event.detail["application_name"] == "billing"


def test_csvlog_deadlock_with_newlines_inside_quotes():
    data = csvlog(error_severity="ERROR", state_code="40P01", message="deadlock detected", detail=DEADLOCK_DETAIL)
    result = parse_log(data + data, "csvlog")
    assert result.records == 2 and result.unreadable == 0
    assert [e.kind for e in result.events] == ["deadlock", "deadlock"]
    assert result.events[0].fingerprint == result.events[1].fingerprint  # the same line read twice


def test_lock_wait_temp_file_checkpoint_and_autovacuum():
    records = [
        jsonlog(
            message="process 101 still waiting for ShareLock on transaction 900 after 1000.072 ms",
            detail="Process holding the lock: 202. Wait queue: 101, 303.",
            statement=f"SELECT * FROM accounts WHERE email = '{SECRET}' FOR UPDATE",
            line_num=2,
        ),
        jsonlog(
            message='temporary file: path "base/pgsql_tmp/pgsql_tmp101.0", size 209715200',
            statement="SELECT * FROM orders ORDER BY created_at",
            line_num=3,
        ),
        jsonlog(
            message="checkpoint complete: wrote 1234 buffers (7.5%); 0 WAL file(s) added, 0 removed, 1 recycled; "
            "write=26.9 s, sync=0.1 s, total=27.2 s; sync files=10",
            line_num=4,
            backend_type="checkpointer",
        ),
        jsonlog(message="checkpoints are occurring too frequently (12 seconds apart)", line_num=5),
        jsonlog(
            message='automatic aggressive vacuum to prevent wraparound of table "shop.public.orders": index scans: 1\n'
            "system usage: CPU: user: 1.00 s, system: 0.20 s, elapsed: 42.50 s",
            line_num=6,
        ),
        jsonlog(message='automatic analyze of table "shop.public.items"', line_num=7),
        jsonlog(message="connection received: host=10.0.0.1", line_num=8),
    ]
    events = parse_log(b"".join(records), "jsonlog").events
    by_kind = {}
    for event in events:
        by_kind.setdefault(event.kind, []).append(event)
    (wait,) = by_kind["lock_wait"]
    assert wait.severity == "attention" and wait.detail["holders"] == [202] and wait.detail["wait_queue"] == [101, 303]
    assert wait.detail["waited_ms"] == 1000.1 and SECRET not in json.dumps(wait.detail)
    (temp,) = by_kind["temp_file"]
    assert temp.detail["size_bytes"] == 209715200 and "200.0 MB" in temp.summary
    assert temp.query_shape == "select * from orders order by created_at"
    done, frequent = by_kind["checkpoint"]
    assert done.detail["buffers"] == 1234 and done.detail["total_seconds"] == 27.2
    assert frequent.severity == "attention" and frequent.detail["seconds_apart"] == 12
    vacuum, analyze = by_kind["autovacuum"]
    assert vacuum.detail == vacuum.detail | {
        "action": "aggressive vacuum",
        "table": "shop.public.orders",
        "elapsed_seconds": 42.5,
        "wraparound": True,
    }
    assert analyze.detail["action"] == "analyze" and analyze.detail["elapsed_seconds"] is None
    assert len(events) == 6  # the connection line is not an event


def test_fatal_and_panic_are_errors_with_masked_messages_and_no_detail():
    events = parse_log(
        jsonlog(
            error_severity="FATAL",
            message="password authentication failed for user \"app\"",
            detail=f"Connection matched pg_hba.conf line 99: 'host all all 0.0.0.0/0 md5' {SECRET}",
            line_num=10,
        )
        + jsonlog(error_severity="PANIC", message=f"could not write to file '{SECRET}'", line_num=11)
        + jsonlog(error_severity="ERROR", message="relation \"nope\" does not exist", line_num=12),
        "jsonlog",
    ).events
    fatal, panic = events
    assert fatal.kind == panic.kind == "error"
    assert fatal.severity == "attention" and panic.severity == "critical"
    assert "\"app\"" in fatal.summary
    assert SECRET not in json.dumps(fatal.detail) + panic.summary


def test_slow_statement_drops_bind_parameters():
    event = classify(
        json.loads(
            jsonlog(
                message="duration: 1532.004 ms  execute <unnamed>: SELECT * FROM accounts WHERE email = $1 AND id = 7",
                detail=f"parameters: $1 = '{SECRET}'",
                query_id="-77",
            )
        )
    )
    assert event.kind == "slow_query"
    assert event.detail["duration_ms"] == 1532.004
    assert event.detail["query"] == "SELECT * FROM accounts WHERE email = $1 AND id = num_1"
    assert event.queryid == -77
    assert SECRET not in json.dumps(event.detail)


def test_auto_explain_json_plan_is_masked_and_parameters_dropped():
    body = json.dumps(
        {
            "Query Text": f"SELECT * FROM accounts WHERE email = '{SECRET}'",
            "Query Parameters": f"$1 = '{SECRET}'",
            "Plan": {
                "Node Type": "Seq Scan",
                "Relation Name": "accounts",
                "Filter": f"(email = '{SECRET}'::text)",
                "Actual Rows": 1,
                "Plans": [{"Node Type": "Index Scan", "Index Cond": "(id = 42)", "Output": ["id", "'x'::text"]}],
            },
        }
    )
    event = classify(json.loads(jsonlog(message=f"duration: 2001.5 ms  plan:\n{body}")))
    assert event.kind == "slow_query" and event.detail["plan_format"] == "json"
    plan = json.loads(event.detail["plan"])
    root = plan[0]["Plan"]
    assert root["Filter"] == "(email = 'str_1'::text)" and root["Actual Rows"] == 1
    assert root["Plans"][0]["Index Cond"] == "(id = num_1)"
    assert "Query Parameters" not in plan[0] and "Query Text" not in plan[0]
    assert event.detail["query"] == "SELECT * FROM accounts WHERE email = 'str_1'"
    assert SECRET not in json.dumps(event.detail)


def test_auto_explain_text_plan_is_masked():
    body = (
        f"Query Text: SELECT *\n  FROM accounts WHERE email = '{SECRET}'\n"
        "Seq Scan on accounts  (cost=0.00..35.50 rows=10 width=40) (actual time=0.010..12.000 rows=1 loops=1)\n"
        f"  Filter: (email = '{SECRET}'::text)\n"
        "  Rows Removed by Filter: 999\n"
        f"Query Parameters: $1 = '{SECRET}'"
    )
    query, plan, plan_format = mask_auto_explain(body)
    assert plan_format == "text"
    assert query.split() == ["SELECT", "*", "FROM", "accounts", "WHERE", "email", "=", "'str_1'"]
    assert "(cost=0.00..35.50 rows=10 width=40)" in plan and "Rows Removed by Filter: 999" in plan
    assert "Filter: (email = 'str_1'::text)" in plan
    assert SECRET not in plan and "Query Parameters" not in plan


def test_oversized_plan_is_omitted():
    body = json.dumps({"Query Text": "SELECT 1", "Plan": {"Node Type": "Result", "Output": ["x" * 300_000]}})
    event = classify(json.loads(jsonlog(message=f"duration: 5000 ms  plan:\n{body}")))
    assert "plan" not in event.detail and event.detail["plan_omitted"] is True


def test_query_shape_matches_pg_stat_statements_text():
    logged = "SELECT * FROM accounts WHERE id IN (num_1, num_2, num_3) AND email = 'str_1' -- app=web"
    normalized = "select *\n from accounts where id in ($1, $2, $3) and email = $4"
    assert query_shape(logged) == query_shape(normalized) == "select * from accounts where id in (?) and email = ?"
    squashed = "SELECT * FROM accounts WHERE id IN ($1 /*, ... */) AND email = $2"
    assert query_shape(squashed) == query_shape(normalized)
    assert query_shape(None) is None


def test_log_event_facts_are_counts_only():
    assert log_event_facts({}) is None
    line = log_event_facts({"deadlock": 2, "temp_file": 1, "unknown": 5})
    assert line == "Server log: 2 deadlocks, 1 temporary files."


# --- Readers ----------------------------------------------------------------------------------


def test_resolve_log_directory_stays_inside_the_root(tmp_path):
    root = tmp_path / "pglogs"
    (root / "db1").mkdir(parents=True)
    (tmp_path / "elsewhere").mkdir()
    assert resolve_log_directory(str(root / "db1"), str(root)) == os.path.realpath(root / "db1")
    for bad in (str(tmp_path / "elsewhere"), str(root / "db1" / ".." / ".." / "elsewhere"), "relative/path", ""):
        with pytest.raises(LogSourceError):
            resolve_log_directory(bad, str(root))
    with pytest.raises(LogSourceError):
        resolve_log_directory(str(root / "missing"), str(root))


def test_read_directory_tail_then_cursor_then_rotation(tmp_path):
    directory = str(tmp_path)
    old = tmp_path / "postgresql-1.json"
    old.write_bytes(jsonlog(message="a", line_num=1))
    os.utime(old, (1, 1))
    current = tmp_path / "postgresql-2.json"
    first = jsonlog(message="b", line_num=2)
    current.write_bytes(first + b'{"half": ')
    (tmp_path / "other.log").write_text("ignored")

    chunk = read_directory(directory, "jsonlog", None, None)
    assert chunk.file == "postgresql-2.json" and chunk.data == first  # newest file, half record held back
    assert (chunk.next_file, chunk.next_offset) == ("postgresql-2.json", len(first))

    second = jsonlog(message="c", line_num=3)
    current.write_bytes(first + second)
    chunk = read_directory(directory, "jsonlog", chunk.next_file, chunk.next_offset)
    assert chunk.data == second

    newer = tmp_path / "postgresql-3.json"
    newer.write_bytes(jsonlog(message="d", line_num=4))
    chunk = read_directory(directory, "jsonlog", chunk.next_file, chunk.next_offset)
    assert chunk.data == b"" and (chunk.next_file, chunk.next_offset) == ("postgresql-3.json", 0)


def test_read_directory_first_read_starts_near_the_end(tmp_path):
    line = jsonlog(message="x" * 1000)
    big = tmp_path / "postgresql.json"
    big.write_bytes(line * (INITIAL_TAIL_BYTES // len(line) + 50))
    chunk = read_directory(str(tmp_path), "jsonlog", None, None)
    assert 0 < len(chunk.data) <= INITIAL_TAIL_BYTES
    assert chunk.data.startswith(b"{") and chunk.next_offset == big.stat().st_size


def test_read_directory_without_files_says_so(tmp_path):
    with pytest.raises(LogSourceError, match="No .json log files"):
        read_directory(str(tmp_path), "jsonlog", None, None)


class FakeCursor:
    def __init__(self, files: dict[str, bytes], current: str | None, privileged=True):
        self.files, self.current, self.privileged = files, current, privileged
        self._row = None

    def execute(self, sql, params=None):
        if "has_function_privilege" in sql:
            self._row = (self.privileged, self.privileged)
        elif "pg_current_logfile" in sql:
            self._row = (self.current,)
        elif "pg_stat_file" in sql:
            data = self.files.get(params[0])
            self._row = (len(data),) if data is not None else None
        elif "pg_read_binary_file" in sql:
            path, offset, length = params
            data = self.files.get(path)
            self._row = (data[offset : offset + length] if data is not None else None,)
        else:
            raise AssertionError(sql)

    def fetchone(self):
        return self._row


def test_read_via_sql_continues_and_finishes_a_rotated_file():
    a1, a2 = jsonlog(message="a", line_num=1), jsonlog(message="b", line_num=2)
    files = {"log/one.json": a1}
    cur = FakeCursor(files, "log/one.json")
    chunk = read_via_sql(cur, "jsonlog", None, None)
    assert chunk.data == a1 and chunk.next_offset == len(a1)

    files["log/one.json"] = a1 + a2
    files["log/two.json"] = jsonlog(message="c", line_num=3)
    cur.current = "log/two.json"
    chunk = read_via_sql(cur, "jsonlog", "log/one.json", len(a1))
    assert chunk.file == "log/one.json" and chunk.data == a2
    assert (chunk.next_file, chunk.next_offset) == ("log/two.json", 0)


def test_read_via_sql_explains_missing_grants_and_logging():
    with pytest.raises(LogSourceError, match="GRANT EXECUTE ON FUNCTION pg_catalog.pg_read_binary_file"):
        read_via_sql(FakeCursor({}, "x", privileged=False), "jsonlog", None, None)
    with pytest.raises(LogSourceError, match="logging_collector = on"):
        read_via_sql(FakeCursor({}, None), "csvlog", None, None)


def test_upload_gzip_is_unpacked_with_a_limit():
    data = jsonlog(message="a") * 10
    assert _gunzip_capped(gzip.compress(data), 10_000) == data
    with pytest.raises(HTTPException) as too_big:
        _gunzip_capped(gzip.compress(b"0" * 5000), 1000)
    assert too_big.value.status_code == 413
    with pytest.raises(HTTPException):
        _gunzip_capped(b"\x1f\x8bnot gzip", 1000)


# --- Backup tool status -----------------------------------------------------------------------


def test_pgbackrest_status_from_exporter_samples():
    samples = [
        Sample("pgbackrest_backup_since_last_completion_seconds", {"stanza": "main", "backup_type": "full"}, 86400),
        Sample("pgbackrest_backup_since_last_completion_seconds", {"stanza": "main", "backup_type": "diff"}, 7200),
        Sample("pgbackrest_backup_since_last_completion_seconds", {"stanza": "main", "backup_type": "incr"}, 600),
        Sample("pgbackrest_stanza_status", {"stanza": "main"}, 0),
        Sample("pgbackrest_stanza_status", {"stanza": "other"}, 2),
    ]
    status = status_from_samples("pgbackrest", samples, NOW)
    assert status.last_full_at == NOW - timedelta(days=1)
    assert status.last_good_at == NOW - timedelta(hours=2)  # the diff, not the incr
    assert status.stanzas == ["main", "other"] and status.failing_stanzas == ["other"]
    only_main = status_from_samples("pgbackrest", samples, NOW, stanza="main")
    assert only_main.failing_stanzas == []
    with pytest.raises(BackupStatusError, match="no pgBackRest stanza named x"):
        status_from_samples("pgbackrest", samples, NOW, stanza="x")
    with pytest.raises(BackupStatusError):
        status_from_samples("pgbackrest", [Sample("node_cpu_seconds_total", {}, 1)], NOW)
    assert BackupStatus.from_json(status.to_json()) == status
    assert "last full 24 h ago" in describe_status(status, NOW)


def test_walg_status_from_exporter_samples():
    base = (NOW - timedelta(hours=5)).timestamp()
    wal = (NOW - timedelta(minutes=2)).timestamp()
    status = status_from_samples(
        "walg",
        [
            Sample("walg_last_upload", {"type": "basebackup"}, base),
            Sample("walg_last_upload", {"type": "wal"}, wal),
            Sample("walg_newest_basebackup", {}, 0),
        ],
        NOW,
    )
    assert status.last_full_at == NOW - timedelta(hours=5)
    assert status.last_wal_at == NOW - timedelta(minutes=2)
    assert rpo_seconds(status, NOW - timedelta(minutes=30), NOW) == 120
    assert rpo_seconds(None, None, NOW) is None


def test_backup_prometheus_query_asks_for_the_tool_metrics():
    query = prometheus_query("backup:9854", frozenset({"pgbackrest_stanza_status", "pgbackrest_backup_info"}))
    assert query == '{__name__=~"pgbackrest_backup_info|pgbackrest_stanza_status",instance="backup:9854"}'


def test_backup_findings_age_limits_and_stale_status():
    def status(hours_ago, collected=NOW):
        return BackupStatus(collected_at=collected, last_full_at=NOW - timedelta(hours=hours_ago))

    assert backup_source_findings("pgbackrest", status(10), 36, NOW) == []
    (near,) = backup_source_findings("pgbackrest", status(30), 36, NOW)
    assert near["id"] == "backup-too-old" and near["severity"] == "attention"
    (old,) = backup_source_findings("pgbackrest", status(40), 36, NOW)
    assert old["severity"] == "critical" and "over the 36 h limit" in old["title"]
    (none,) = backup_source_findings("walg", BackupStatus(collected_at=NOW), 36, NOW)
    assert none["id"] == "backup-none-reported" and none["severity"] == "critical"
    (stale,) = backup_source_findings("pgbackrest", status(1, NOW - timedelta(hours=2)), 36, NOW)
    assert stale["id"] == "backup-status-unavailable" and stale["severity"] == "attention"
    (missing,) = backup_source_findings("pgbackrest", None, 36, NOW, "Couldn't reach x")
    assert "Couldn't reach x" in missing["summary"]
    failing = BackupStatus(collected_at=NOW, last_full_at=NOW, failing_stanzas=["main"])
    assert [f["id"] for f in backup_source_findings("pgbackrest", failing, 36, NOW)] == ["backup-stanza-failing"]


def test_backup_tile_with_a_backup_tool():
    recent = BackupSourceState("pgbackrest", BackupStatus(collected_at=NOW, last_full_at=NOW - timedelta(hours=3)), 36)
    category, findings = build_backup_status(
        "on", 0, NOW - timedelta(minutes=4), None, None, 100 * 1024**2, 1024**3, backup_source=recent, now=NOW
    )
    assert category.severity == "healthy" and category.value == "Backup 3 h ago"
    assert "limit 36 h" in category.detail and "RPO ≈ 4 min" in category.detail
    assert findings == []

    old = BackupSourceState("pgbackrest", BackupStatus(collected_at=NOW, last_full_at=NOW - timedelta(days=3)), 36)
    wal = 100 * 1024**2
    category, findings = build_backup_status("on", 0, None, None, None, wal, 1024**3, backup_source=old, now=NOW)
    assert category.severity == "critical" and category.value == "Backup 3 days ago"
    assert [f["id"] for f in findings] == ["backup-too-old"]

    # Archiving off but a recent base backup: no longer "unknown".
    category, findings = build_backup_status("off", 0, None, None, None, wal, 1024**3, backup_source=recent, now=NOW)
    assert category.severity == "healthy" and "RPO" not in category.detail
    assert [f["id"] for f in findings] == ["wal-archiving-not-configured"]
    category, _ = build_backup_status("off", 0, None, None, None, wal, 1024**3, now=NOW)
    assert category.severity == "unknown"
    unread = BackupSourceState("walg", None, 36, "Couldn't reach http://x")
    category, findings = build_backup_status("on", 0, None, None, None, None, 1024**3, backup_source=unread, now=NOW)
    assert category.value == "Status unknown" and category.severity == "attention"

    # Without a source the tile is unchanged.
    category, _ = build_backup_status("on", 0, None, None, None, None, 1024**3, now=NOW)
    assert category.value == "Archiving on"


def test_backup_findings_rank_as_durability():
    assert risk_class("backup-too-old") == "durability"
    assert risk_class("backup-stanza-failing") == "durability"
    finding = {"id": "server-log-settings", "category": "configuration advisor", "severity": "info", "detail": ""}
    assert score_finding(finding).effort == "quick"


# --- Logging settings ----------------------------------------------------------------------------


def test_server_log_settings_finding():
    defaults = {
        "logging_collector": "off",
        "log_destination": "stderr",
        "log_lock_waits": "off",
        "log_temp_files": "-1",
        "log_autovacuum_min_duration": "600000",
        "log_checkpoints": "on",
    }
    (finding,) = find_server_log_settings_findings(defaults, 16)
    action = finding["suggested_action"]
    assert "ALTER SYSTEM SET log_destination = 'jsonlog,stderr';" in action
    assert "ALTER SYSTEM SET logging_collector = 'on';" in action and "restart" in action
    assert "log_lock_waits = 'on'" in action and "log_temp_files = '10MB'" in action
    assert "log_autovacuum_min_duration" not in action  # PG15+ default already logs slow runs
    assert finding["severity"] == "info" and finding["recommended_ddl"] is None
    assert "csvlog" in find_server_log_settings_findings(defaults, 14)[0]["suggested_action"]
    ready = defaults | {"logging_collector": "on", "log_destination": "csvlog", "log_lock_waits": "on", "log_temp_files": "0"}
    assert find_server_log_settings_findings(ready, 16) == []


# --- Store plumbing -------------------------------------------------------------------------------


def test_migration_is_additive_and_jobs_and_retention_are_registered():
    sql = Path(scheduler.__file__).parent.joinpath("db", "migrations", "014_logs_and_backups.sql").read_text()
    for table in ("log_sources", "log_events", "backup_sources"):
        assert f"CREATE TABLE IF NOT EXISTS {table}" in sql
    assert "UNIQUE (target_id, fingerprint)" in sql
    assert {"log_read_cycle", "backup_status_cycle"} <= scheduler.KNOWN_JOB_NAMES
    assert {"log_read_cycle", "backup_status_cycle"} <= scheduler.IMMEDIATE_ON_FIRST_SCHEDULE
    assert {"log_sources", "backup_sources"} <= scheduler.RETENTION_EXEMPT_TABLES
    assert "log_events" in {table for table, _sql, _days in scheduler.RETENTION_RULES}
    checks = dict(scheduler._deep_scan_checks("00000000-0000-0000-0000-000000000000"))
    assert checks["backup advisor"] is not scheduler.DEEP_SCAN_CHECKS[4][1]  # store-aware, like the live cycle
