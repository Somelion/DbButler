"""Server log analysis (Sprint 15): pure parsing of PostgreSQL csvlog and
jsonlog output into the events the Time Machine shows. Nothing here reads a
file or a database — app/log_reader.py fetches the bytes, the scheduler and
routers/server_logs.py store the events.

Events:
    deadlock     "deadlock detected", with every process, its lock wait and
                 its (masked) query from the DETAIL lines
    lock_wait    log_lock_waits: "still waiting for …" / "acquired … after"
    temp_file    log_temp_files: one temporary file and its size
    checkpoint   log_checkpoints: "checkpoint complete", and the "occurring
                 too frequently" warning
    autovacuum   log_autovacuum_min_duration: one vacuum or analyze run
    error        FATAL and PANIC messages
    slow_query   log_min_duration_statement, and auto_explain's plans

Privacy (15.1.5): a server log carries real bind values — in statement
text, in plans' conditions and in DETAIL/"parameters:" lines. Statements,
plans and deadlock queries are kept only with their literals masked
(app/query_anonymizer.py), DETAIL lines are never kept as text, and the raw
line is never stored. Only the masked event leaves this module.

stderr logs aren't parsed: their prefix is whatever log_line_prefix says,
so there's no reliable way to find the time, the process or the severity.
"""

import csv
import hashlib
import io
import json
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone, tzinfo

from app.query_anonymizer import LiteralMasker
from app.time_machine import mask_query, strip_comments_and_open_literal

FORMATS = ("csvlog", "jsonlog")
EVENT_KINDS = ("deadlock", "lock_wait", "temp_file", "checkpoint", "autovacuum", "error", "slow_query")

# auto_explain plans can be large; one bigger than this is kept without
# its plan rather than filling the store.
MAX_PLAN_CHARS = 200_000
MAX_PLAN_QUERY_CHARS = 20_000
MAX_SUMMARY_CHARS = 300
MAX_DEADLOCK_PROCESSES = 20

# csvlog's columns, in order (PostgreSQL 14+; older servers write a prefix
# of these — 23 columns before 13, 24 in 13).
CSV_COLUMNS = (
    "timestamp",
    "user",
    "dbname",
    "pid",
    "remote_host",
    "session_id",
    "line_num",
    "ps",
    "session_start",
    "vxid",
    "txid",
    "error_severity",
    "state_code",
    "message",
    "detail",
    "hint",
    "internal_query",
    "internal_query_pos",
    "context",
    "statement",
    "cursor_position",
    "func_name",
    "application_name",
    "backend_type",
    "leader_pid",
    "query_id",
)
CSV_MIN_COLUMNS = 14  # up to and including message


# --- Timestamps -------------------------------------------------------------------

_LOG_TIME = re.compile(r"^(\d{4}-\d{2}-\d{2})[ T](\d{2}:\d{2}:\d{2}(?:\.\d+)?)(?:\s*(\S+))?$")
_OFFSET = re.compile(r"^([+-])(\d{2}):?(\d{2})?$")

# Common time zone abbreviations as log_timezone prints them. Anything
# else is read in the zone the caller passes (the target's log_timezone).
# IST is left out on purpose: it means India, Israel or Ireland.
ABBREVIATIONS = {
    "UTC": 0,
    "GMT": 0,
    "Z": 0,
    "WET": 0,
    "WEST": 1,
    "BST": 1,
    "CET": 1,
    "CEST": 2,
    "EET": 2,
    "EEST": 3,
    "MSK": 3,
    "EST": -5,
    "EDT": -4,
    "CST": -6,
    "CDT": -5,
    "MST": -7,
    "MDT": -6,
    "PST": -8,
    "PDT": -7,
}


def parse_log_time(text: str | None, default_tz: tzinfo = timezone.utc) -> datetime | None:
    """A csvlog/jsonlog timestamp ("2026-11-25 10:15:30.123 EET") as an
    aware datetime, or None when it isn't one."""
    match = _LOG_TIME.match((text or "").strip())
    if not match:
        return None
    day, clock, zone = match.groups()
    try:
        naive = datetime.fromisoformat(f"{day}T{clock}")
    except ValueError:
        return None
    if not zone:
        return naive.replace(tzinfo=default_tz)
    offset = _OFFSET.match(zone)
    if offset:
        sign, hours, minutes = offset.groups()
        delta = timedelta(hours=int(hours), minutes=int(minutes or 0))
        return naive.replace(tzinfo=timezone(delta if sign == "+" else -delta))
    if zone.upper() in ABBREVIATIONS:
        return naive.replace(tzinfo=timezone(timedelta(hours=ABBREVIATIONS[zone.upper()])))
    return naive.replace(tzinfo=default_tz)


# --- Records ----------------------------------------------------------------------


def complete_prefix_length(data: bytes, fmt: str) -> int:
    """How many bytes of `data` hold complete records — the reader keeps
    the rest for the next cycle, as the server may be mid-write. A jsonlog
    record is one line; a csvlog record ends at a newline outside quotes
    (messages and queries contain newlines inside quotes)."""
    if fmt == "jsonlog":
        return data.rfind(b"\n") + 1
    in_quotes = False
    end = 0
    for index, byte in enumerate(data):
        if byte == 0x22:  # "
            in_quotes = not in_quotes
        elif byte == 0x0A and not in_quotes:  # \n
            end = index + 1
    return end


def detect_format(data: bytes) -> str | None:
    """jsonlog when the first record is a JSON object, csvlog when it
    starts with a timestamp, else None (stderr or not a server log)."""
    head = data.lstrip()[:200]
    if head.startswith(b"{"):
        return "jsonlog"
    if re.match(rb"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}", head):
        return "csvlog"
    return None


def _int(value) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def parse_records(text: str, fmt: str) -> tuple[list[dict], int]:
    """(records, unreadable count). Each record has the jsonlog key names
    (CSV_COLUMNS); missing fields are absent."""
    records: list[dict] = []
    bad = 0
    if fmt == "jsonlog":
        for line in text.splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                record = json.loads(line)
            except ValueError:
                bad += 1
                continue
            if isinstance(record, dict):
                records.append(record)
            else:
                bad += 1
        return records, bad
    reader = csv.reader(io.StringIO(text, newline=""))
    while True:
        try:
            row = next(reader)
        except StopIteration:
            break
        except csv.Error:
            bad += 1
            continue
        if not row:
            continue
        if len(row) < CSV_MIN_COLUMNS:
            bad += 1
            continue
        records.append({name: value for name, value in zip(CSV_COLUMNS, row, strict=False) if value != ""})
    return records, bad


# --- Masking ------------------------------------------------------------------------


def mask_message(text: str) -> str:
    """A server message with its quoted string values masked. Identifiers
    in double quotes (relation "orders") stay: they're catalog names."""
    return LiteralMasker().mask_strings(text or "")


def _short(text: str, limit: int = MAX_SUMMARY_CHARS) -> str:
    text = " ".join(text.split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


def mask_long_query(text: str) -> str:
    masked = LiteralMasker().mask_query(strip_comments_and_open_literal(text or ""))
    return masked if len(masked) <= MAX_PLAN_QUERY_CHARS else masked[: MAX_PLAN_QUERY_CHARS - 1] + "…"


# JSON plan keys whose value is a deparsed expression that can carry literals.
_JSON_EXPRESSION_KEYS = frozenset(
    {
        "Filter",
        "Index Cond",
        "Recheck Cond",
        "Hash Cond",
        "Merge Cond",
        "TID Cond",
        "Join Filter",
        "One-Time Filter",
        "Order By",
        "Cache Key",
        "Run Condition",
        "Output",
        "Sort Key",
        "Group Key",
        "Presorted Key",
        "Function Call",
        "Table Function Call",
        "Repeatable Seed",
        "Sampling Parameters",
        "Hash Key",
    }
)


def _mask_json_plan_node(node, masker: LiteralMasker):
    if isinstance(node, dict):
        out = {}
        for key, value in node.items():
            if key == "Query Text" and isinstance(value, str):
                out[key] = mask_long_query(value)
            elif key == "Query Parameters":
                continue  # auto_explain.log_parameter_max_length: bind values
            elif key in _JSON_EXPRESSION_KEYS:
                if isinstance(value, str):
                    out[key] = masker.mask_query(value)
                elif isinstance(value, list):
                    out[key] = [masker.mask_query(v) if isinstance(v, str) else v for v in value]
                else:
                    out[key] = value
            else:
                out[key] = _mask_json_plan_node(value, masker)
        return out
    if isinstance(node, list):
        return [_mask_json_plan_node(item, masker) for item in node]
    return node


# A text plan starts at its first node line: "Seq Scan on t  (cost=…" or
# "(actual time=…" when costs are off.
_PLAN_NODE_LINE = re.compile(r"\((?:cost=|actual\b)")


def mask_auto_explain(body: str) -> tuple[str | None, str | None, str | None]:
    """auto_explain's output (after "plan:") as (masked query, masked plan,
    plan format 'json' | 'text'). The plan is None when it's too large or
    unreadable; the query is None when the output has none."""
    body = body.strip()
    masker = LiteralMasker()
    if body.startswith("{") or body.startswith("["):
        try:
            parsed = json.loads(body)
        except ValueError:
            return None, None, None
        root = parsed[0] if isinstance(parsed, list) and parsed else parsed
        if not isinstance(root, dict):
            return None, None, None
        query = root.get("Query Text")
        masked = _mask_json_plan_node(root, masker)
        masked.pop("Query Text", None)
        plan = json.dumps([masked], indent=2)
        return (
            mask_long_query(query) if isinstance(query, str) else None,
            plan if len(plan) <= MAX_PLAN_CHARS else None,
            "json",
        )
    lines = body.splitlines()
    query_lines: list[str] = []
    plan_start = 0
    if lines and lines[0].startswith("Query Text:"):
        query_lines.append(lines[0][len("Query Text:") :])
        plan_start = len(lines)
        for index in range(1, len(lines)):
            if _PLAN_NODE_LINE.search(lines[index]):
                plan_start = index
                break
            query_lines.append(lines[index])
    # Query Parameters line (auto_explain.log_parameter_max_length) holds bind values.
    plan_lines = [line for line in lines[plan_start:] if not line.lstrip().startswith("Query Parameters:")]
    plan = masker.mask_plan("\n".join(plan_lines)) if plan_lines else None
    query = mask_long_query("\n".join(query_lines)) if query_lines else None
    if plan is not None and len(plan) > MAX_PLAN_CHARS:
        plan = None
    return query, plan, "text"


# --- Query shape --------------------------------------------------------------------

_SHAPE_PLACEHOLDERS = re.compile(
    r"'(?:[^']|'')*'"  # string literals, masked or not
    r"|\$\d+"  # pg_stat_statements' parameters
    r"|\bnum_\d+\b"  # masked numbers
    r"|(?<![\w$.])\d+(?:\.\d+)?(?![\w.])"  # numbers
)
_SHAPE_LIST = re.compile(r"\?(?:\s*,\s*\?)+")
# Spaces just inside parentheses and before commas don't change a
# statement (a dropped comment leaves one behind).
_SHAPE_TIGHT = re.compile(r"(\( | \)| ,)")


def query_shape(text: str | None) -> str | None:
    """A statement reduced to its shape, so a masked statement from the log
    and pg_stat_statements' normalised text ($1, $2) compare equal: comments
    dropped, literals and parameters as ?, lists of them as one ?, case and
    whitespace folded."""
    if not text:
        return None
    shape = strip_comments_and_open_literal(text)
    shape = _SHAPE_PLACEHOLDERS.sub("?", shape)
    shape = _SHAPE_LIST.sub("?", shape)
    shape = " ".join(shape.lower().split())
    shape = _SHAPE_TIGHT.sub(lambda m: m.group(1).strip(), shape).rstrip("; ")
    return shape[:2000] or None


# --- Events -------------------------------------------------------------------------


@dataclass
class LogEvent:
    occurred_at: datetime
    kind: str
    severity: str
    pid: int | None
    summary: str
    detail: dict = field(default_factory=dict)
    queryid: int | None = None
    query_shape: str | None = None
    fingerprint: str = ""


_DEADLOCK_WAIT = re.compile(r"Process (\d+) waits for (\S+) on (.+?); blocked by process (\d+)\.")
_DEADLOCK_QUERY = re.compile(r"^Process (\d+): (.*)$")
_LOCK_WAIT = re.compile(r"process (\d+) (still waiting for|acquired) (\S+) on (.+?) after ([\d.]+) ms")
_LOCK_HOLDERS = re.compile(r"Process(?:es)? holding the lock: ([\d, ]+)\.(?:\s*Wait queue: ([\d, ]*)\.)?")
_TEMP_FILE = re.compile(r'temporary file: path "[^"]*", size (\d+)')
_CHECKPOINT_DONE = re.compile(r"^(checkpoint|restartpoint) complete: wrote (\d+) buffers \(([\d.]+)%\)")
_CHECKPOINT_TOTAL = re.compile(r"total=([\d.]+) s")
_CHECKPOINT_FREQUENT = re.compile(r"checkpoints are occurring too frequently \((\d+) seconds? apart\)")
_AUTOVACUUM = re.compile(r'^automatic (aggressive vacuum|vacuum|analyze) (?:to prevent wraparound )?of table "([^"]+)"')
_ELAPSED = re.compile(r"elapsed: ([\d.]+) s")
_DURATION = re.compile(r"^duration: ([\d.]+) ms\s+(plan|statement|execute [^:]*|bind [^:]*|parse [^:]*):\s?(.*)$", re.DOTALL)


def _pids(text: str | None) -> list[int]:
    return [int(p) for p in re.findall(r"\d+", text or "")]


def parse_deadlock_detail(detail: str | None) -> list[dict]:
    """The processes in a deadlock DETAIL: for each, what it waited for, on
    what, who blocked it and its query (masked). Query lines can wrap; a
    line that isn't a new "Process N" line continues the previous query."""
    processes: dict[int, dict] = {}
    current_query_pid = None
    for line in (detail or "").splitlines():
        wait = _DEADLOCK_WAIT.search(line)
        if wait:
            pid = int(wait.group(1))
            processes.setdefault(pid, {"pid": pid})
            processes[pid].update(
                {"waits_for": wait.group(2), "on": wait.group(3), "blocked_by": int(wait.group(4))}
            )
            current_query_pid = None
            continue
        query = _DEADLOCK_QUERY.match(line)
        if query:
            current_query_pid = int(query.group(1))
            processes.setdefault(current_query_pid, {"pid": current_query_pid})
            processes[current_query_pid]["query"] = query.group(2)
            continue
        if current_query_pid is not None:
            processes[current_query_pid]["query"] += "\n" + line
    out = []
    for process in list(processes.values())[:MAX_DEADLOCK_PROCESSES]:
        if "query" in process:
            process["query"] = mask_query(process["query"])
        out.append(process)
    return out


def _fingerprint(record: dict, kind: str) -> str:
    key = "|".join(
        str(record.get(name, ""))
        for name in ("timestamp", "session_id", "line_num", "pid", "error_severity", "state_code")
    )
    # A record without session or line number (shouldn't happen in csvlog
    # or jsonlog) still gets a stable key from a digest of its message.
    if not record.get("session_id") or not record.get("line_num"):
        key += "|" + hashlib.sha256(str(record.get("message", "")).encode()).hexdigest()
    return hashlib.sha256(f"{kind}|{key}".encode()).hexdigest()[:40]


def _base_detail(record: dict) -> dict:
    detail = {}
    for key in ("user", "dbname", "application_name", "backend_type", "state_code"):
        if record.get(key):
            detail[key] = record[key]
    return detail


def _masked_statement(record: dict) -> str | None:
    statement = record.get("statement")
    return mask_query(statement) if statement else None


def _query_id(record: dict) -> int | None:
    value = _int(record.get("query_id"))
    return value if value else None


def classify(record: dict, default_tz: tzinfo = timezone.utc) -> LogEvent | None:
    """The event one log record describes, or None for everything else."""
    at = parse_log_time(record.get("timestamp"), default_tz)
    if at is None:
        return None
    message = str(record.get("message") or "")
    severity = str(record.get("error_severity") or "").upper()
    pid = _int(record.get("pid"))
    base = _base_detail(record)

    def event(kind: str, level: str, summary: str, detail: dict, **extra) -> LogEvent:
        return LogEvent(
            occurred_at=at,
            kind=kind,
            severity=level,
            pid=pid,
            summary=_short(summary),
            detail={**base, **detail},
            fingerprint=_fingerprint(record, kind),
            **extra,
        )

    if record.get("state_code") == "40P01" or message.startswith("deadlock detected"):
        processes = parse_deadlock_detail(record.get("detail"))
        others = sorted(p["pid"] for p in processes if p["pid"] != pid)
        summary = (
            f"Deadlock: process {pid} was cancelled to break a cycle with "
            + (", ".join(f"process {p}" for p in others) or "another process")
        )
        return event(
            "deadlock",
            "attention",
            summary,
            {"processes": processes, "statement": _masked_statement(record)},
            queryid=_query_id(record),
        )

    lock_wait = _LOCK_WAIT.search(message)
    if lock_wait:
        _wait_pid, phase, mode, resource, waited_ms = lock_wait.groups()
        holders = _LOCK_HOLDERS.search(str(record.get("detail") or ""))
        waiting = phase == "still waiting for"
        summary = (
            f"Waiting {float(waited_ms) / 1000:.1f}s for {mode} on {resource}"
            if waiting
            else f"Got {mode} on {resource} after {float(waited_ms) / 1000:.1f}s"
        )
        return event(
            "lock_wait",
            "attention" if waiting else "info",
            summary,
            {
                "phase": "waiting" if waiting else "acquired",
                "mode": mode,
                "resource": resource,
                "waited_ms": round(float(waited_ms), 1),
                "holders": _pids(holders.group(1)) if holders else [],
                "wait_queue": _pids(holders.group(2)) if holders and holders.group(2) else [],
                "statement": _masked_statement(record),
            },
            queryid=_query_id(record),
        )

    temp_file = _TEMP_FILE.search(message)
    if temp_file:
        size = int(temp_file.group(1))
        statement = _masked_statement(record)
        return event(
            "temp_file",
            "info",
            f"Temporary file of {size / 1024**2:,.1f} MB",
            {"size_bytes": size, "statement": statement},
            queryid=_query_id(record),
            query_shape=query_shape(statement),
        )

    checkpoint = _CHECKPOINT_DONE.match(message)
    if checkpoint:
        what, buffers, percent = checkpoint.groups()
        total = _CHECKPOINT_TOTAL.search(message)
        seconds = float(total.group(1)) if total else None
        return event(
            "checkpoint",
            "info",
            f"{what.capitalize()} wrote {int(buffers):,} buffers ({percent}%)"
            + (f" in {seconds:.1f}s" if seconds is not None else ""),
            {"what": what, "buffers": int(buffers), "buffers_pct": float(percent), "total_seconds": seconds},
        )
    frequent = _CHECKPOINT_FREQUENT.search(message)
    if frequent:
        return event(
            "checkpoint",
            "attention",
            f"Checkpoints are occurring too frequently ({frequent.group(1)} s apart)",
            {"seconds_apart": int(frequent.group(1)), "too_frequent": True},
        )

    autovacuum = _AUTOVACUUM.match(message)
    if autovacuum:
        action, table = autovacuum.groups()
        elapsed = _ELAPSED.search(message)
        seconds = float(elapsed.group(1)) if elapsed else None
        wraparound = "to prevent wraparound" in message
        return event(
            "autovacuum",
            "info",
            f"Autovacuum {'(wraparound) ' if wraparound else ''}{action} of {table}"
            + (f" took {seconds:.1f}s" if seconds is not None else ""),
            {"action": action, "table": table, "elapsed_seconds": seconds, "wraparound": wraparound},
        )

    if severity in ("FATAL", "PANIC"):
        return event(
            "error",
            "critical" if severity == "PANIC" else "attention",
            f"{severity}: {mask_message(message)}",
            {"level": severity, "statement": _masked_statement(record)},
        )

    duration = _DURATION.match(message)
    if duration:
        duration_ms, what, body = duration.groups()
        if what == "plan":
            query, plan, plan_format = mask_auto_explain(body)
            query = query or _masked_statement(record)
        else:
            query, plan, plan_format = mask_long_query(body) if body.strip() else _masked_statement(record), None, None
        detail = {"duration_ms": round(float(duration_ms), 3), "query": query}
        if plan is not None:
            detail["plan"] = plan
            detail["plan_format"] = plan_format
        elif what == "plan":
            detail["plan_omitted"] = True
        return event(
            "slow_query",
            "info",
            f"{float(duration_ms) / 1000:.2f}s: {query or '(statement not logged)'}",
            detail,
            queryid=_query_id(record),
            query_shape=query_shape(query),
        )
    return None


@dataclass
class ParseResult:
    events: list[LogEvent]
    records: int
    unreadable: int


def parse_log(data: bytes, fmt: str, default_tz: tzinfo = timezone.utc) -> ParseResult:
    """Events from complete csvlog/jsonlog records. Undecodable bytes are
    replaced rather than failing the whole chunk."""
    text = data.decode("utf-8", errors="replace")
    records, bad = parse_records(text, fmt)
    events = []
    for record in records:
        found = classify(record, default_tz)
        if found is not None:
            events.append(found)
    return ParseResult(events=events, records=len(records), unreadable=bad)


# --- Time Machine facts ---------------------------------------------------------------

FACT_LABELS = {
    "deadlock": "deadlocks",
    "lock_wait": "lock waits over deadlock_timeout",
    "temp_file": "temporary files",
    "checkpoint": "checkpoints",
    "autovacuum": "autovacuum runs",
    "error": "FATAL/PANIC errors",
    "slow_query": "slow statements",
}


def log_event_facts(counts: dict[str, int]) -> str | None:
    """One line of counts for the AI's facts — never statement text, table
    names or messages, so nothing here needs masking before a cloud
    provider sees it."""
    parts = [f"{counts[kind]} {FACT_LABELS[kind]}" for kind in EVENT_KINDS if counts.get(kind)]
    return f"Server log: {', '.join(parts)}." if parts else None
