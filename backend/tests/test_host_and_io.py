"""Sprint 14 (Beyond SQL I, local and secure by default): host metrics from
an on-prem node_exporter or Prometheus, the disk-full forecast, Postgres I/O
rates, the I/O-bound finding, the pg_hba/password/TLS security checks, and
Gemini only ever getting masked data."""

from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from app import scheduler
from app.ai_providers import is_cloud_provider
from app.hardware_detect import detect_hardware, detection_from_host_metrics
from app.host_io_findings import build_disk_status, disk_full_forecast, io_bound_finding
from app.host_metrics import (
    FILESYSTEM_AVAIL,
    FILESYSTEM_SIZE,
    MEMORY_TOTAL,
    Filesystem,
    HostReading,
    HostSourceError,
    Sample,
    choose_filesystem,
    cpu_percentages,
    host_metric_values,
    parse_exposition,
    prometheus_query,
    reading_from_samples,
    samples_from_prometheus,
    validate_source,
)
from app.io_stats import (
    ALL_BACKENDS,
    CHECKPOINTER_QUERY,
    CHECKPOINTER_QUERY_LEGACY,
    IoSample,
    build_io_query,
    checkpointer_query,
    io_metric_values,
)
from app.priority import risk_class, score_finding
from app.query_anonymizer import IDENTIFIER_QUERY, anonymize_facts
from app.routers.host_metrics import disk_free_forecast
from app.schemas import TrendPoint
from app.security_advisor import (
    find_hba_findings,
    find_non_tls_session_findings,
    find_password_encryption_findings,
    find_role_expiry_findings,
)

NOW = datetime(2026, 11, 25, 12, 0, tzinfo=timezone.utc)
GB = 1024**3

NODE_EXPORTER_PAGE = """
# HELP node_cpu_seconds_total Seconds the CPUs spent in each mode.
# TYPE node_cpu_seconds_total counter
node_cpu_seconds_total{cpu="0",mode="idle"} 1000
node_cpu_seconds_total{cpu="0",mode="iowait"} 50
node_cpu_seconds_total{cpu="0",mode="user"} 150
node_cpu_seconds_total{cpu="1",mode="idle"} 1100
node_cpu_seconds_total{cpu="1",mode="iowait"} 0
node_cpu_seconds_total{cpu="1",mode="user"} 100
node_filesystem_size_bytes{device="/dev/sda1",fstype="ext4",mountpoint="/"} 1.073741824e+11
node_filesystem_avail_bytes{device="/dev/sda1",fstype="ext4",mountpoint="/"} 5.36870912e+10
node_filesystem_size_bytes{device="/dev/sdb1",fstype="xfs",mountpoint="/var/lib/postgresql"} 2.147483648e+11
node_filesystem_avail_bytes{device="/dev/sdb1",fstype="xfs",mountpoint="/var/lib/postgresql"} 4.294967296e+10
node_filesystem_size_bytes{device="tmpfs",fstype="tmpfs",mountpoint="/run"} 1e9
node_filesystem_avail_bytes{device="tmpfs",fstype="tmpfs",mountpoint="/run"} 1e9
node_memory_MemTotal_bytes 1.7179869184e+10
node_memory_MemAvailable_bytes 8.388608e+09
node_disk_reads_completed_total{device="sda"} 1000
node_disk_reads_completed_total{device="dm-0"} 900
node_disk_writes_completed_total{device="sda"} 500
node_load1 0.42
node_network_receive_bytes_total{device="eth0"} NaN
"""


# --- Host metrics: parsing and readings -------------------------------------------


def test_parse_exposition_keeps_only_wanted_families_and_parses_labels():
    samples = parse_exposition(NODE_EXPORTER_PAGE)
    names = {s.name for s in samples}
    assert "node_load1" not in names
    assert "node_network_receive_bytes_total" not in names
    root = next(s for s in samples if s.name == FILESYSTEM_SIZE and s.labels["mountpoint"] == "/")
    assert root.labels == {"device": "/dev/sda1", "fstype": "ext4", "mountpoint": "/"}
    assert root.value == 107374182400.0


def test_parse_exposition_handles_escapes_timestamps_and_nan():
    text = (
        'node_filesystem_size_bytes{mountpoint="/data \\"x\\"",fstype="ext4"} 100 1700000000000\n'
        "node_memory_MemTotal_bytes NaN\n"
        "node_memory_MemAvailable_bytes not-a-number\n"
    )
    samples = parse_exposition(text)
    assert samples == [Sample(FILESYSTEM_SIZE, {"mountpoint": '/data "x"', "fstype": "ext4"}, 100.0)]


def test_samples_from_prometheus_vector():
    payload = {
        "status": "success",
        "data": {
            "resultType": "vector",
            "result": [
                {"metric": {"__name__": MEMORY_TOTAL, "instance": "db1:9100"}, "value": [1700000000, "1024"]},
                {"metric": {"__name__": FILESYSTEM_AVAIL, "mountpoint": "/"}, "value": [1700000000, "NaN"]},
            ],
        },
    }
    assert samples_from_prometheus(payload) == [Sample(MEMORY_TOTAL, {"instance": "db1:9100"}, 1024.0)]


def test_samples_from_prometheus_errors():
    with pytest.raises(HostSourceError, match="bad_data"):
        samples_from_prometheus({"status": "error", "error": "bad_data"})
    with pytest.raises(HostSourceError, match="instant vector"):
        samples_from_prometheus({"status": "success", "data": {"resultType": "matrix", "result": []}})


def test_prometheus_query_escapes_the_instance_label():
    query = prometheus_query('db"1\\x')
    assert 'instance="db\\"1\\\\x"' in query
    assert "node_filesystem_avail_bytes" in query and query.startswith('{__name__=~"')


def test_reading_from_samples_sums_cpus_and_skips_stacked_devices():
    reading = reading_from_samples(parse_exposition(NODE_EXPORTER_PAGE), at_epoch=100.0)
    assert reading.cpu_cores == 2
    assert reading.cpu_seconds == {"idle": 2100.0, "iowait": 50.0, "user": 250.0}
    assert reading.memory_total_bytes == 16 * GB
    assert reading.disk_reads == 1000.0  # dm-0 sits on sda: not counted twice
    assert reading.disk_writes == 500.0
    assert [fs.mountpoint for fs in reading.filesystems] == ["/", "/run", "/var/lib/postgresql"]


def test_choose_filesystem():
    filesystems = reading_from_samples(parse_exposition(NODE_EXPORTER_PAGE), 0).filesystems
    # Longest mount prefix of the data directory wins over "/".
    assert choose_filesystem(filesystems, None, "/var/lib/postgresql/16/main").mountpoint == "/var/lib/postgresql"
    # A path that only shares a string prefix doesn't count as inside the mount.
    assert choose_filesystem(filesystems, None, "/var/lib/postgresql-old/data").mountpoint == "/"
    # Unknown data directory: "/".
    assert choose_filesystem(filesystems, None, None).mountpoint == "/"
    # A configured mountpoint is taken exactly — or nothing.
    assert choose_filesystem(filesystems, "/run", "/var/lib/postgresql/data").mountpoint == "/run"
    assert choose_filesystem(filesystems, "/nope", None) is None
    # Pseudo filesystems never hold a data directory.
    assert choose_filesystem(filesystems, None, "/run/postgres").mountpoint == "/"


def _reading(at, idle, iowait, user, reads=None, writes=None):
    return HostReading(
        at_epoch=at,
        cpu_seconds={"idle": idle, "iowait": iowait, "user": user},
        cpu_cores=2,
        memory_total_bytes=16 * GB,
        memory_available_bytes=4 * GB,
        disk_reads=reads,
        disk_writes=writes,
    )


def test_cpu_percentages_split_busy_and_iowait():
    prev = _reading(0, 100, 10, 50)
    cur = _reading(60, 160, 30, 70)  # +60 idle, +20 iowait, +20 user = 100
    assert cpu_percentages(prev, cur) == (20.0, 20.0)
    assert cpu_percentages(None, cur) == (None, None)
    # A reboot resets the counters: no rate for that interval.
    assert cpu_percentages(cur, _reading(120, 5, 1, 1)) == (None, None)


def test_host_metric_values_rates_and_gauges():
    prev = _reading(0, 100, 10, 50, reads=1000, writes=500)
    cur = _reading(60, 160, 30, 70, reads=1600, writes=500)
    fs = Filesystem("/data", "ext4", 100 * GB, 25 * GB)
    values = {name: (value, labels) for name, value, labels in host_metric_values(prev, cur, fs)}
    assert values["host_disk_free_bytes"] == (25 * GB, {"mountpoint": "/data"})
    assert values["host_disk_total_bytes"][0] == 100 * GB
    assert values["host_cpu_cores"][0] == 2
    assert values["host_cpu_busy_pct"][0] == 20.0
    assert values["host_disk_read_iops"][0] == 10.0
    assert values["host_disk_write_iops"][0] == 0.0
    # First reading after a restart: gauges only.
    first = {name for name, _v, _l in host_metric_values(None, cur, None)}
    assert first == {"host_memory_total_bytes", "host_memory_available_bytes", "host_cpu_cores"}


def test_validate_source():
    assert validate_source("node_exporter", " http://db1:9100/metrics ", None) == "http://db1:9100/metrics"
    with pytest.raises(ValueError, match="instance"):
        validate_source("prometheus", "http://prom:9090", "  ")
    with pytest.raises(ValueError, match="kind"):
        validate_source("cloudwatch", "https://monitoring.example", None)
    with pytest.raises(ValueError):
        validate_source("node_exporter", "file:///etc/passwd", None)


# --- Disk -----------------------------------------------------------------------------


def _history(start_value, per_day, days=7):
    start = NOW - timedelta(days=days)
    return [(start + timedelta(hours=h), start_value + per_day * h / 24) for h in range(days * 24)]


def test_disk_full_forecast_from_free_space_trend():
    days, per_day, basis = disk_full_forecast(_history(60 * GB, -2 * GB), [], 46 * GB)
    assert basis == "free_space"
    assert per_day == pytest.approx(2 * GB, rel=1e-6)
    assert days == pytest.approx(23, rel=1e-6)


def test_disk_full_forecast_not_filling_and_fallback():
    # Free space steady or growing: nothing to forecast, even if the database grows.
    assert disk_full_forecast(_history(60 * GB, 0), _history(10 * GB, GB), 60 * GB) is None
    # Too little free-space history: the database's own growth against the free space.
    days, _per_day, basis = disk_full_forecast([], _history(10 * GB, GB), 30 * GB)
    assert basis == "database_size" and days == pytest.approx(30, rel=1e-6)
    assert disk_full_forecast([], [], 30 * GB) is None


def test_build_disk_status_thresholds():
    category, findings = build_disk_status(100 * GB, 50 * GB, NOW, "/", None, NOW)
    assert (category.key, category.severity, category.value) == ("disk", "healthy", "50% free")
    assert "not filling up" in category.detail and findings == []

    category, findings = build_disk_status(100 * GB, 15 * GB, NOW, "/data", (20.0, GB, "free_space"), NOW)
    assert category.severity == "attention"
    assert {f["id"] for f in findings} == {"disk-space-low", "disk-full-forecast"}
    assert "full in ~20 days" in category.detail

    category, findings = build_disk_status(100 * GB, 5 * GB, NOW, "/data", (3.0, GB, "free_space"), NOW)
    assert category.severity == "critical"
    assert all(f["severity"] == "critical" for f in findings)

    category, _ = build_disk_status(100 * GB, 50 * GB, NOW, "/", (900.0, GB, "free_space"), NOW)
    assert "more than a year" in category.detail and category.severity == "healthy"


def test_build_disk_status_stale_or_missing():
    category, findings = build_disk_status(100 * GB, 50 * GB, NOW - timedelta(minutes=40), "/", None, NOW)
    assert category.severity == "unknown" and "40 min" in category.detail and findings == []
    category, _ = build_disk_status(None, None, None, None, None, NOW)
    assert category.severity == "unknown"


def test_disk_findings_rank_as_availability_risks():
    assert risk_class("disk-full-forecast") == "availability"
    assert risk_class("disk-space-low") == "availability"
    _cat, findings = build_disk_status(100 * GB, 5 * GB, NOW, "/", (3.0, GB, "free_space"), NOW)
    assert score_finding(findings[0]).score > score_finding({"id": "x", "severity": "critical"}).score


def test_disk_free_forecast_on_trends():
    points = [TrendPoint(ts=ts, value=value) for ts, value in _history(60 * GB, -2 * GB)]
    forecast = disk_free_forecast(points)
    assert forecast.threshold_label == "a full disk"
    assert forecast.days_to_threshold == pytest.approx(points[-1].value / (2 * GB), rel=1e-6)
    assert disk_free_forecast([TrendPoint(ts=ts, value=v) for ts, v in _history(60 * GB, GB)]) is None


# --- Postgres I/O ---------------------------------------------------------------------


def test_build_io_query_by_version():
    assert build_io_query(set()) is None  # before PostgreSQL 16
    pg17 = build_io_query({"backend_type", "object", "reads", "writes", "extends", "op_bytes"})
    assert "reads * op_bytes" in pg17 and "WHERE object <> 'wal'" in pg17
    pg18 = build_io_query({"backend_type", "object", "read_bytes", "write_bytes", "extend_bytes"})
    assert "read_bytes" in pg18 and "op_bytes" not in pg18
    assert checkpointer_query(170000) == CHECKPOINTER_QUERY
    assert checkpointer_query(160004) == CHECKPOINTER_QUERY_LEGACY


def _io(at, client=(0.0, 0.0), checkpointer=(0.0, 0.0), wal=0.0, checkpoints=0.0, buffers=0.0, read_ms=0.0, timing=True):
    return IoSample(
        at_epoch=at,
        block_size=8192,
        track_io_timing=timing,
        by_backend={"client backend": client, "checkpointer": checkpointer, "walsender": (0.0, 0.0)},
        wal_bytes=wal,
        checkpoints=checkpoints,
        checkpoint_buffers=buffers,
        read_time_ms=read_ms,
    )


def test_io_metric_values_rates():
    prev = _io(0, client=(1000.0, 0.0), checkpointer=(0.0, 100.0), wal=1e6, checkpoints=10, buffers=100, read_ms=0)
    cur = _io(100, client=(101000.0, 50000.0), checkpointer=(0.0, 100100.0), wal=2e6, checkpoints=11, buffers=200, read_ms=5000)
    rows = io_metric_values(prev, cur)
    by_key = {(name, (labels or {}).get("backend_type")): value for name, value, labels in rows}
    assert by_key[("io_read_bytes_per_second", "client backend")] == 1000.0
    assert by_key[("io_write_bytes_per_second", "client backend")] == 500.0
    assert by_key[("io_write_bytes_per_second", "checkpointer")] == 1000.0
    assert by_key[("wal_bytes_per_second", None)] == 10000.0
    assert by_key[("checkpoint_write_bytes_per_second", None)] == 8192.0
    assert by_key[("checkpoints_per_hour", None)] == 36.0
    assert by_key[("io_read_wait_per_second", None)] == 0.05
    # A backend type that never did any I/O gets no line.
    assert not any(key[1] == "walsender" for key in by_key)


def test_io_metric_values_first_sample_reset_and_no_timing():
    cur = _io(100, client=(10.0, 0.0), wal=5.0, timing=False, read_ms=10)
    assert io_metric_values(None, cur) == []
    prev = _io(0, client=(500.0, 0.0), wal=10.0, read_ms=0)  # counters went backwards: a stats reset
    names = {name for name, _v, _l in io_metric_values(prev, cur)}
    assert "io_read_bytes_per_second" not in names and "wal_bytes_per_second" not in names
    assert "io_read_wait_per_second" not in names  # track_io_timing off


def test_io_metric_values_before_pg16_reads_only():
    prev = IoSample(at_epoch=0, by_backend={ALL_BACKENDS: (8192.0, None)})
    cur = IoSample(at_epoch=10, by_backend={ALL_BACKENDS: (81920.0, None)})
    rows = io_metric_values(prev, cur)
    assert rows == [("io_read_bytes_per_second", 7372.8, {"backend_type": ALL_BACKENDS})]


def _averages(**values):
    """metric[:backend] -> average, each with 12 points."""
    result = {}
    for key, value in values.items():
        metric, _, backend = key.partition("__")
        result[(metric, backend.replace("_", " ") or None)] = (value, 12)
    return result


def test_io_bound_finding_from_read_waits():
    finding = io_bound_finding(_averages(db_time_per_second=2.0, io_read_wait_per_second=1.0, host_cpu_iowait_pct=35.0))
    assert finding["id"] == "io-bound" and finding["category"] == "io"
    assert "50%" in finding["summary"] and "35%" in finding["summary"]
    assert "db_time_pct=50.0" in finding["detail"]


def test_io_bound_finding_from_backend_writes():
    finding = io_bound_finding(
        _averages(
            db_time_per_second=1.0,
            io_read_wait_per_second=0.01,
            io_write_bytes_per_second__client_backend=3e6,
            io_write_bytes_per_second__checkpointer=1e6,
            **{"io_write_bytes_per_second__background_writer": 1e6},
        )
    )
    assert "60% of dirty buffers" in finding["summary"]


def test_io_bound_finding_quiet_or_healthy():
    # Little load, little write volume, or reads served from memory: nothing.
    assert io_bound_finding(_averages(db_time_per_second=0.01, io_read_wait_per_second=0.01)) is None
    assert io_bound_finding(_averages(db_time_per_second=2.0, io_read_wait_per_second=0.1)) is None
    assert (
        io_bound_finding(
            _averages(io_write_bytes_per_second__client_backend=500.0, io_write_bytes_per_second__checkpointer=100.0)
        )
        is None
    )
    # Too few points to judge.
    assert io_bound_finding({("db_time_per_second", None): (2.0, 2), ("io_read_wait_per_second", None): (1.5, 2)}) is None


# --- Security -------------------------------------------------------------------------


def _rule(line, type_, address=None, netmask=None, method="scram-sha-256", error=None):
    return {
        "line_number": line,
        "type": type_,
        "database": ["all"],
        "user_name": ["all"],
        "address": address,
        "netmask": netmask,
        "auth_method": method,
        "error": error,
        "file_name": "/etc/postgresql/pg_hba.conf",
    }


def test_hba_docker_default_rules_raise_the_local_trust_finding():
    # The official postgres image: trust on the socket and loopback, scram from anywhere.
    rows = [
        _rule(1, "local", method="trust"),
        _rule(2, "host", "127.0.0.1", "255.255.255.255", "trust"),
        _rule(3, "host", "::1", "ffff:ffff:ffff:ffff:ffff:ffff:ffff:ffff", "trust"),
        _rule(4, "host", "all", None, "scram-sha-256"),
    ]
    findings = {f["id"]: f for f in find_hba_findings(rows, ssl_enabled=False)}
    assert set(findings) == {"hba-trust-local", "hba-open-to-any-address"}
    assert findings["hba-trust-local"]["severity"] == "attention"
    assert "line 1 of /etc/postgresql/pg_hba.conf: local all all trust" in findings["hba-trust-local"]["detail"]
    assert "host all all 127.0.0.1/255.255.255.255 trust" in findings["hba-trust-local"]["detail"]


def test_hba_network_trust_and_cleartext_are_critical():
    rows = [
        _rule(1, "host", "10.0.0.0", "255.0.0.0", "trust"),
        _rule(2, "host", "10.1.0.0", "255.255.0.0", "password"),
        _rule(3, "hostssl", "10.2.0.0", "255.255.0.0", "password"),  # TLS required: not cleartext
        _rule(4, "host", "0.0.0.0", "0.0.0.0", "md5"),
    ]
    findings = {f["id"]: f for f in find_hba_findings(rows, ssl_enabled=False)}
    assert findings["hba-trust-network"]["severity"] == "critical"
    assert findings["hba-cleartext-password"]["severity"] == "critical"
    assert "line 3" not in findings["hba-cleartext-password"]["detail"]
    assert "hba-md5" in findings and "hba-open-to-any-address" in findings


def test_hba_non_tls_rules_only_when_ssl_is_on_and_errors():
    rows = [
        _rule(1, "host", "10.0.0.0", "255.0.0.0"),
        _rule(2, "hostssl", "10.0.0.0", "255.0.0.0"),
        _rule(3, "host", "10.9.0.0", "255.255.0.0", "reject"),
        _rule(4, "host", error="invalid authentication method \"foo\""),
    ]
    assert "hba-allows-non-tls" not in {f["id"] for f in find_hba_findings(rows, ssl_enabled=False)}
    findings = {f["id"]: f for f in find_hba_findings(rows, ssl_enabled=True)}
    assert "line 1" in findings["hba-allows-non-tls"]["detail"]
    assert "line 2" not in findings["hba-allows-non-tls"]["detail"]
    assert "line 3" not in findings["hba-allows-non-tls"]["detail"]
    assert "invalid authentication method" in findings["hba-file-errors"]["detail"]


def test_hba_not_readable_is_a_notice_with_the_grant():
    (finding,) = find_hba_findings(None, ssl_enabled=True)
    assert finding["id"] == "hba-rules-not-readable" and finding["severity"] == "info"
    assert "GRANT EXECUTE ON FUNCTION pg_hba_file_rules()" in finding["suggested_action"]


def test_password_and_role_findings():
    findings = {f["id"] for f in find_password_encryption_findings("md5", ["app", "report"])}
    assert findings == {"password-encryption-md5", "md5-role-passwords"}
    assert find_password_encryption_findings("scram-sha-256", None) == []
    assert find_password_encryption_findings("scram-sha-256", []) == []
    (expiry,) = find_role_expiry_findings(["app"])
    assert expiry["severity"] == "info" and expiry["title"].startswith("1 login role has a password")
    assert find_role_expiry_findings([]) == []


def test_non_tls_sessions():
    (finding,) = find_non_tls_session_findings(True, 3, ["10.0.0.5", "10.0.0.6"])
    assert finding["id"] == "non-tls-sessions" and "10.0.0.5" in finding["summary"]
    assert find_non_tls_session_findings(False, 3, ["10.0.0.5"]) == []
    assert find_non_tls_session_findings(True, 0, []) == []


def test_security_findings_rank_as_security_and_quick():
    for finding_id in ("hba-trust-network", "hba-md5", "password-encryption-md5", "non-tls-sessions"):
        assert risk_class(finding_id) == "security"
    assert score_finding({"id": "hba-md5", "severity": "attention"}).effort == "quick"


# --- AI: local by default, Gemini only gets masked data -----------------------------


class CatalogCursor:
    """Answers IDENTIFIER_QUERY like a target's catalog."""

    def __init__(self, rows):
        self.rows = rows

    def execute(self, query, params=None):
        assert query == IDENTIFIER_QUERY

    def fetchall(self):
        return self.rows


def test_anonymize_facts_masks_tables_apps_gids_and_slots():
    facts = "\n".join(
        [
            "Window: 2026-11-25T10:00:00+00:00 to 2026-11-25T11:00:00+00:00 (UTC).",
            "- Waits seen: RowExclusiveLock on public.orders; blocking applications: billing-worker, psql; "
            "blockers' states: idle in transaction.",
            "- 2026-11-25T10:05:00+00:00 [critical] Prepared transaction 'pay-42' was never finished",
            "- 2026-11-25T10:06:00+00:00 [attention] Replication slot standby_eu is holding back vacuum",
            "- 2026-11-25T10:07:00+00:00 [attention] Table public.orders is accumulating dead rows",
            "Connections: min 3, max 40, average 12.5.",
        ]
    )
    cursor = CatalogCursor([("public", "orders", "r", "id"), ("public", "orders_pkey", "i", None)])
    masked = anonymize_facts(cursor, facts, {"billing-worker", "psql", "(no application_name)"})

    for real in ("orders", "billing-worker", "psql", "pay-42", "standby_eu", "public"):
        assert real not in masked.text, real
    assert "application_1" in masked.text and "gid_1" in masked.text and "slot_1" in masked.text
    # The logic stays: lock modes, counts, states, timestamps.
    assert "RowExclusiveLock" in masked.text and "max 40" in masked.text
    assert "idle in transaction" in masked.text and "2026-11-25T10:05:00" in masked.text

    answer = "Session from application_1 on schema_1.table_1 blocked others; finish gid_1 and drop slot_1."
    restored = masked.restore(answer)
    assert restored == "Session from billing-worker on public.orders blocked others; finish 'pay-42' and drop standby_eu."


def test_cloud_provider_classification():
    assert is_cloud_provider("gemini")
    assert not is_cloud_provider("local", "http://ollama:11434/v1/chat/completions")
    # A "local" endpoint is only trusted once it's shown to be inside the
    # network (security audit L14): without a URL it can't be.
    assert is_cloud_provider("local")
    assert not is_cloud_provider(None)


def test_migration_switches_unused_gemini_to_local():
    sql = Path(scheduler.__file__).parent.joinpath("db", "migrations", "013_host_and_io.sql").read_text()
    assert "SET DEFAULT 'local'" in sql
    assert "WHERE provider = 'gemini' AND encrypted_api_key IS NULL" in sql


# --- Hardware profile, scheduler, retention -------------------------------------------


def test_hardware_detection_prefers_host_metrics():
    detected = detection_from_host_metrics(32 * GB, 8)
    assert detected == {
        "detected_ram_mb": 32768,
        "detected_cpu_cores": 8,
        "caveat": detected["caveat"],
        "source": "host_metrics",
    }
    assert detection_from_host_metrics(None, 8) is None
    assert detect_hardware()["source"] == "container"


def test_new_jobs_are_scheduled_and_host_sources_kept():
    assert {"io_stats_cycle", "host_metrics_cycle"} <= scheduler.KNOWN_JOB_NAMES
    assert "host_metric_sources" in scheduler.RETENTION_EXEMPT_TABLES
    assert {"disk", "io"} <= set(scheduler.DASHBOARD_FINDING_CATEGORIES)
