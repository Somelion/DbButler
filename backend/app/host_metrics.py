"""Host metrics from an on-prem source (Sprint 14): a node_exporter scraped
directly, or a Prometheus inside the customer's network that already scrapes
one. Nothing here talks to a cloud API — DbButler is deployed on-prem and
its host data comes from the customer's own machines.

Both sources end up as the same list of Samples (name, labels, value) —
node_exporter's text exposition parsed here, Prometheus's instant-query
vector converted — so one function (reading_from_samples) turns either into
a HostReading, and one function (host_metric_values) turns two readings into
the values stored in metric_points:

    host_disk_total_bytes / host_disk_free_bytes   the data directory's filesystem
    host_memory_total_bytes / host_memory_available_bytes
    host_cpu_cores
    host_cpu_busy_pct / host_cpu_iowait_pct        since the previous reading
    host_disk_read_iops / host_disk_write_iops     since the previous reading

Counters (CPU seconds, disk operations) need two readings; the previous one
is kept in memory per target by the scheduler, so after a restart the first
reading only stores the gauges. A counter that went backwards (a host
reboot) gives no rate for that interval rather than a negative one.
"""

import json
import math
import re
from dataclasses import dataclass, field

import requests

from app.url_safety import redact_secret, validate_http_url

HOST_REQUEST_TIMEOUT_SECONDS = 10
# A node_exporter page is typically 100–300 KB; anything far bigger is not
# one, and must not be read into memory whole.
MAX_RESPONSE_BYTES = 5 * 1024 * 1024

# The only metric families read. Everything else on the page is skipped
# while parsing, so a node_exporter with every collector on costs nothing.
FILESYSTEM_SIZE = "node_filesystem_size_bytes"
FILESYSTEM_AVAIL = "node_filesystem_avail_bytes"
CPU_SECONDS = "node_cpu_seconds_total"
MEMORY_TOTAL = "node_memory_MemTotal_bytes"
MEMORY_AVAILABLE = "node_memory_MemAvailable_bytes"
DISK_READS = "node_disk_reads_completed_total"
DISK_WRITES = "node_disk_writes_completed_total"
WANTED_METRICS = frozenset(
    {FILESYSTEM_SIZE, FILESYSTEM_AVAIL, CPU_SECONDS, MEMORY_TOTAL, MEMORY_AVAILABLE, DISK_READS, DISK_WRITES}
)

# Pseudo filesystems never hold a data directory.
IGNORED_FSTYPES = frozenset({"tmpfs", "devtmpfs", "proc", "sysfs", "squashfs", "nsfs", "ramfs", "autofs"})

# node_exporter already leaves out partitions (sda1, nvme0n1p1) by default.
# Device-mapper and software RAID devices sit on top of physical disks that
# are counted already, so adding them would count the same I/O twice.
STACKED_DEVICE = re.compile(r"^(dm-|md)\d+")

SOURCE_KINDS = ("node_exporter", "prometheus")


class HostSourceError(Exception):
    """The source couldn't be reached or didn't answer with host metrics.
    The message is shown to the user and never contains the token."""


@dataclass(frozen=True)
class Sample:
    name: str
    labels: dict
    value: float


# --- Parsing ---------------------------------------------------------------------

_SAMPLE_LINE = re.compile(r"^([a-zA-Z_:][a-zA-Z0-9_:]*)(?:\{(.*)\})?\s+(\S+)(?:\s+\S+)?\s*$")
_LABEL = re.compile(r'\s*([a-zA-Z_][a-zA-Z0-9_]*)\s*=\s*"((?:[^"\\]|\\.)*)"\s*,?')


def _unescape(value: str) -> str:
    return value.replace(r"\n", "\n").replace(r"\"", '"').replace("\\\\", "\\")


def _parse_value(text: str) -> float | None:
    try:
        value = float(text)
    except ValueError:
        return None
    return None if math.isnan(value) else value


def parse_exposition(text: str, wanted: frozenset = WANTED_METRICS) -> list[Sample]:
    """The samples of the `wanted` metric families from Prometheus text
    exposition (format 0.0.4, what node_exporter serves). Comment lines,
    other families and unparseable lines are skipped; a NaN value too."""
    samples = []
    for line in text.splitlines():
        if not line or line.startswith("#"):
            continue
        name_end = line.find("{")
        if name_end < 0:
            name_end = line.find(" ")
        if name_end < 0 or line[:name_end] not in wanted:
            continue
        match = _SAMPLE_LINE.match(line)
        if not match:
            continue
        name, label_text, value_text = match.groups()
        value = _parse_value(value_text)
        if value is None:
            continue
        labels = {key: _unescape(raw) for key, raw in _LABEL.findall(label_text or "")}
        samples.append(Sample(name, labels, value))
    return samples


def samples_from_prometheus(payload: dict) -> list[Sample]:
    """Samples from a Prometheus /api/v1/query response of result type
    "vector"."""
    if payload.get("status") != "success":
        raise HostSourceError(f"Prometheus answered: {payload.get('error') or payload.get('status')}")
    data = payload.get("data") or {}
    if data.get("resultType") != "vector":
        raise HostSourceError("Prometheus didn't return an instant vector.")
    samples = []
    for item in data.get("result") or []:
        labels = dict(item.get("metric") or {})
        name = labels.pop("__name__", None)
        value = _parse_value(str((item.get("value") or [None, "NaN"])[1]))
        if name and value is not None:
            samples.append(Sample(name, labels, value))
    return samples


def _escape_label_value(value: str) -> str:
    return value.replace("\\", "\\\\").replace('"', '\\"')


def prometheus_query(instance: str, wanted: frozenset = WANTED_METRICS) -> str:
    """One instant query for every wanted family of one exporter (a
    node_exporter by default; a backup tool's exporter for
    app/backup_status.py)."""
    names = "|".join(sorted(wanted))
    return f'{{__name__=~"{names}",instance="{_escape_label_value(instance)}"}}'


# --- Readings ------------------------------------------------------------------------


@dataclass(frozen=True)
class Filesystem:
    mountpoint: str
    fstype: str
    size_bytes: float
    avail_bytes: float


@dataclass
class HostReading:
    at_epoch: float
    filesystems: list[Filesystem] = field(default_factory=list)
    cpu_seconds: dict = field(default_factory=dict)  # mode -> seconds, summed over CPUs
    cpu_cores: int | None = None
    memory_total_bytes: float | None = None
    memory_available_bytes: float | None = None
    disk_reads: float | None = None
    disk_writes: float | None = None

    @property
    def is_empty(self) -> bool:
        return not self.filesystems and not self.cpu_seconds and self.memory_total_bytes is None


def reading_from_samples(samples: list[Sample], at_epoch: float) -> HostReading:
    reading = HostReading(at_epoch=at_epoch)
    sizes: dict[str, tuple[str, float]] = {}
    avails: dict[str, float] = {}
    cpus: set[str] = set()
    for sample in samples:
        labels = sample.labels
        if sample.name == FILESYSTEM_SIZE and labels.get("mountpoint"):
            sizes[labels["mountpoint"]] = (labels.get("fstype", ""), sample.value)
        elif sample.name == FILESYSTEM_AVAIL and labels.get("mountpoint"):
            avails[labels["mountpoint"]] = sample.value
        elif sample.name == CPU_SECONDS:
            mode = labels.get("mode", "")
            reading.cpu_seconds[mode] = reading.cpu_seconds.get(mode, 0.0) + sample.value
            if "cpu" in labels:
                cpus.add(labels["cpu"])
        elif sample.name == MEMORY_TOTAL:
            reading.memory_total_bytes = sample.value
        elif sample.name == MEMORY_AVAILABLE:
            reading.memory_available_bytes = sample.value
        elif sample.name in (DISK_READS, DISK_WRITES):
            if STACKED_DEVICE.match(labels.get("device", "")):
                continue
            attr = "disk_reads" if sample.name == DISK_READS else "disk_writes"
            setattr(reading, attr, (getattr(reading, attr) or 0.0) + sample.value)
    reading.filesystems = [
        Filesystem(mountpoint, fstype, size, avails[mountpoint])
        for mountpoint, (fstype, size) in sorted(sizes.items())
        if mountpoint in avails and size > 0
    ]
    reading.cpu_cores = len(cpus) or None
    return reading


def choose_filesystem(
    filesystems: list[Filesystem], mountpoint: str | None, data_directory: str | None
) -> Filesystem | None:
    """The filesystem whose free space matters: the configured mountpoint
    if set (exactly that one, or None when the source doesn't report it);
    otherwise the longest mount prefix of the server's data directory;
    otherwise "/"."""
    if mountpoint:
        return next((fs for fs in filesystems if fs.mountpoint == mountpoint), None)
    real = [fs for fs in filesystems if fs.fstype not in IGNORED_FSTYPES]
    if data_directory:
        path = data_directory.rstrip("/") + "/"
        candidates = [fs for fs in real if path.startswith(fs.mountpoint.rstrip("/") + "/")]
        if candidates:
            return max(candidates, key=lambda fs: len(fs.mountpoint))
    return next((fs for fs in real if fs.mountpoint == "/"), None)


def _rate(prev: float | None, cur: float | None, seconds: float) -> float | None:
    if prev is None or cur is None or seconds <= 0 or cur < prev:
        return None
    return (cur - prev) / seconds


def cpu_percentages(prev: HostReading | None, cur: HostReading) -> tuple[float | None, float | None]:
    """(busy %, iowait %) of all CPU time between two readings. Busy is
    everything but idle and iowait — waiting on the disk shows separately,
    since that's what tells an I/O-bound host from a CPU-bound one."""
    if prev is None or not prev.cpu_seconds or not cur.cpu_seconds:
        return None, None
    deltas = {mode: cur.cpu_seconds[mode] - prev.cpu_seconds.get(mode, 0.0) for mode in cur.cpu_seconds}
    if any(delta < 0 for delta in deltas.values()):
        return None, None
    total = sum(deltas.values())
    if total <= 0:
        return None, None
    idle = deltas.get("idle", 0.0)
    iowait = deltas.get("iowait", 0.0)
    return round(100.0 * (total - idle - iowait) / total, 2), round(100.0 * iowait / total, 2)


def host_metric_values(
    prev: HostReading | None, cur: HostReading, filesystem: Filesystem | None
) -> list[tuple[str, float, dict | None]]:
    """(metric_name, value, labels) rows for metric_points."""
    values: list[tuple[str, float, dict | None]] = []
    if filesystem is not None:
        labels = {"mountpoint": filesystem.mountpoint}
        values.append(("host_disk_total_bytes", filesystem.size_bytes, labels))
        values.append(("host_disk_free_bytes", filesystem.avail_bytes, labels))
    if cur.memory_total_bytes is not None:
        values.append(("host_memory_total_bytes", cur.memory_total_bytes, None))
    if cur.memory_available_bytes is not None:
        values.append(("host_memory_available_bytes", cur.memory_available_bytes, None))
    if cur.cpu_cores:
        values.append(("host_cpu_cores", float(cur.cpu_cores), None))
    busy, iowait = cpu_percentages(prev, cur)
    if busy is not None:
        values.append(("host_cpu_busy_pct", busy, None))
        values.append(("host_cpu_iowait_pct", iowait, None))
    if prev is not None:
        seconds = cur.at_epoch - prev.at_epoch
        reads = _rate(prev.disk_reads, cur.disk_reads, seconds)
        writes = _rate(prev.disk_writes, cur.disk_writes, seconds)
        if reads is not None:
            values.append(("host_disk_read_iops", round(reads, 2), None))
        if writes is not None:
            values.append(("host_disk_write_iops", round(writes, 2), None))
    return values


def describe_reading(reading: HostReading, filesystem: Filesystem | None) -> str:
    """One line for the connection test: what the source reported."""
    parts = []
    if reading.cpu_cores:
        parts.append(f"{reading.cpu_cores} CPU{'s' if reading.cpu_cores != 1 else ''}")
    if reading.memory_total_bytes:
        parts.append(f"{reading.memory_total_bytes / 1024**3:.1f} GB RAM")
    if filesystem is not None:
        parts.append(
            f"{filesystem.mountpoint}: {filesystem.avail_bytes / 1024**3:.1f} GB free of "
            f"{filesystem.size_bytes / 1024**3:.1f} GB"
        )
    else:
        parts.append("no matching filesystem")
    return ", ".join(parts)


# --- Fetching -------------------------------------------------------------------------


def _get(url: str, token: str | None, params: dict | None = None) -> requests.Response:
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    try:
        response = requests.get(
            url, headers=headers, params=params, timeout=HOST_REQUEST_TIMEOUT_SECONDS, stream=True, allow_redirects=False
        )
    except requests.RequestException as exc:
        raise HostSourceError(f"Couldn't reach {url}: {redact_secret(str(exc), token)}") from exc
    if response.status_code in (401, 403):
        raise HostSourceError(f"{url} refused the request (HTTP {response.status_code}) — check the token.")
    if response.status_code != 200:
        raise HostSourceError(f"{url} answered HTTP {response.status_code}.")
    return response


def _read_capped(response: requests.Response) -> str:
    chunks = []
    total = 0
    for chunk in response.iter_content(chunk_size=65536):
        total += len(chunk)
        if total > MAX_RESPONSE_BYTES:
            response.close()
            raise HostSourceError("The response is larger than 5 MB — this doesn't look like an exporter's page.")
        chunks.append(chunk)
    return b"".join(chunks).decode(response.encoding or "utf-8", errors="replace")


def fetch_samples(
    kind: str,
    url: str,
    instance: str | None,
    token: str | None,
    wanted: frozenset = WANTED_METRICS,
    exporter: str = "node_exporter",
) -> list[Sample]:
    """The wanted samples from one source: an exporter's /metrics page
    scraped directly (kind "node_exporter" or "exporter"), or an instant
    query to a Prometheus (kind "prometheus"). Raises HostSourceError."""
    if kind in ("node_exporter", "exporter"):
        text = _read_capped(_get(url, token))
        samples = parse_exposition(text, wanted)
    elif kind == "prometheus":
        if not instance:
            raise HostSourceError(f"A Prometheus source needs the {exporter}'s instance label.")
        endpoint = url.rstrip("/") + "/api/v1/query"
        response = _get(endpoint, token, params={"query": prometheus_query(instance, wanted)})
        try:
            payload = json.loads(_read_capped(response))
        except ValueError as exc:
            raise HostSourceError("Prometheus didn't answer with JSON.") from exc
        samples = samples_from_prometheus(payload)
    else:
        raise HostSourceError(f"Unknown source kind: {kind}")
    if not samples:
        where = f"instance {instance}" if kind == "prometheus" else url
        raise HostSourceError(f"No {exporter} metrics found at {where}.")
    return samples


def validate_source(kind: str, url: str, instance: str | None) -> str:
    """The cleaned URL, or ValueError with a user-facing message."""
    if kind not in SOURCE_KINDS:
        raise ValueError("kind must be 'node_exporter' or 'prometheus'.")
    cleaned = validate_http_url(url, "The host metrics URL")
    if kind == "prometheus" and not (instance or "").strip():
        raise ValueError("A Prometheus source needs the node_exporter's instance label (e.g. db1:9100).")
    return cleaned
