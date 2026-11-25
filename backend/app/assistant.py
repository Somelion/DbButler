"""In-app assistant (Sprint 16): pure helpers. routers/assistant.py runs it.

"Why was it slow at 03:12?" -> a time window around 03:12 -> the Time
Machine's facts for that window plus what the MCP tools report (top
queries, open findings) -> the AI provider -> an answer. Any index the
answer suggests is costed with HypoPG before it's shown.

The AI rules are those of Sprint 14 (14.4.2): the local model, or Gemini
only when an admin entered its key, and then only with masked facts.
"""

import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from app.sql_ident import QUALIFIED_NAME_PATTERN, parse_qualified_name

# A point in time ("at 03:12") becomes a window this wide around it.
POINT_WINDOW = timedelta(minutes=15)
DEFAULT_WINDOW = timedelta(hours=1)
MAX_WINDOW = timedelta(hours=24)
MAX_FACTS_CHARS = 12_000
MAX_INDEX_CHECKS = 5

_TIME = re.compile(r"(?<![\d:])([01]?\d|2[0-3])[:.]([0-5]\d)(?![\d:])")
_DATE = re.compile(r"\b(\d{4})-(\d{2})-(\d{2})\b")
_LAST = re.compile(r"\b(?:last|past)\s+(\d{1,3})?\s*(minute|min|hour|day)s?\b", re.IGNORECASE)
_YESTERDAY = re.compile(r"\b(yesterday|eile)\b", re.IGNORECASE)


@dataclass(frozen=True)
class Window:
    start: datetime
    end: datetime
    # What the question was read as, for the facts and the screen.
    described_as: str


def question_window(question: str, now: datetime, tz_offset_minutes: int = 0) -> Window:
    """Reads the time the question is about. Understands "03:12" (today,
    or yesterday if that's still ahead), "yesterday 14:00", "2026-11-20
    09:30", "last 3 hours", "past day". Anything else: the last hour."""
    tz = timezone(timedelta(minutes=tz_offset_minutes))
    local_now = now.astimezone(tz)

    last = _LAST.search(question)
    if last:
        amount = int(last.group(1) or 1)
        unit = last.group(2).lower()
        span = {"minute": timedelta(minutes=amount), "min": timedelta(minutes=amount)}.get(
            unit, timedelta(hours=amount) if unit == "hour" else timedelta(days=amount)
        )
        span = min(max(span, timedelta(minutes=5)), MAX_WINDOW)
        return Window(now - span, now, f"the last {_describe_span(span)}")

    time_match = _TIME.search(question)
    if time_match is None:
        return Window(now - DEFAULT_WINDOW, now, "the last hour")
    hour, minute = int(time_match.group(1)), int(time_match.group(2))
    date_match = _DATE.search(question)
    if date_match:
        day = datetime(int(date_match.group(1)), int(date_match.group(2)), int(date_match.group(3)), tzinfo=tz)
    else:
        day = local_now.replace(hour=0, minute=0, second=0, microsecond=0)
        if _YESTERDAY.search(question):
            day -= timedelta(days=1)
    point = day.replace(hour=hour, minute=minute)
    if not date_match and not _YESTERDAY.search(question) and point > local_now:
        point -= timedelta(days=1)  # "03:12" asked at 01:00 means last night
    start, end = point - POINT_WINDOW, min(point + POINT_WINDOW, now)
    if end <= start:
        end = start + timedelta(minutes=1)
    return Window(start.astimezone(timezone.utc), end.astimezone(timezone.utc), f"around {point:%Y-%m-%d %H:%M}")


def _describe_span(span: timedelta) -> str:
    minutes = int(span.total_seconds() // 60)
    if minutes % (24 * 60) == 0:
        days = minutes // (24 * 60)
        return "day" if days == 1 else f"{days} days"
    if minutes % 60 == 0:
        hours = minutes // 60
        return "hour" if hours == 1 else f"{hours} hours"
    return f"{minutes} minutes"


def top_queries_text(result: dict, limit: int = 10) -> str:
    """The MCP get_top_queries result as a few lines (literals already
    masked there)."""
    lines = []
    for query in result.get("queries", [])[:limit]:
        text = " ".join((query.get("query") or "").split())[:300]
        lines.append(
            f"- {query.get('calls', 0)} calls, total {query.get('total_ms', 0):.0f} ms, "
            f"mean {query.get('mean_ms') or 0:.1f} ms: {text}"
        )
    return "\n".join(lines) or "- none recorded"


def findings_text(result: dict, limit: int = 10) -> str:
    lines = []
    for finding in result.get("findings", [])[:limit]:
        lines.append(f"- [{finding.get('severity')}] {finding.get('title')}")
    return "\n".join(lines) or "- none open"


def build_facts(window: Window, timeline_facts: str, top_queries: str, findings: str) -> str:
    text = (
        f"Window: {window.start:%Y-%m-%d %H:%M} to {window.end:%Y-%m-%d %H:%M} UTC ({window.described_as}).\n"
        f"{timeline_facts}\n\n"
        f"Heaviest statements in DbButler's query history since the window began (literals masked):\n{top_queries}\n\n"
        f"Open findings now:\n{findings}"
    )
    return text[:MAX_FACTS_CHARS]


ASSISTANT_PROMPT = """You are a PostgreSQL DBA assistant inside DbButler, a monitoring tool.
Answer the user's question about their database using ONLY the facts below. Don't invent numbers,
names or events. If the facts don't explain it, say so and say what to check next.

Keep it short: a direct answer first, then the evidence (two to five bullets), then what to do.
If an index would help, write each one on its own line exactly in this form, with plain column names:
CREATE INDEX CONCURRENTLY ON schema.table (column1, column2);
DbButler tests every suggested index with HypoPG before it is shown.

Question: {question}

Facts:
{facts}
"""

_INDEX_SUGGESTION = re.compile(
    rf"CREATE\s+(?:UNIQUE\s+)?INDEX(?:\s+CONCURRENTLY)?(?:\s+IF\s+NOT\s+EXISTS)?(?:\s+(?!ON\b)[\w\"$]+)?\s+ON\s+"
    rf"(?:ONLY\s+)?({QUALIFIED_NAME_PATTERN})\s*(?:USING\s+btree\s*)?\(([^()]+)\)\s*;?",
    re.IGNORECASE,
)
_PLAIN_COLUMN = re.compile(r'^(?:"(?:[^"]|"")+"|[A-Za-z_][A-Za-z0-9_$]*)(?:\s+(?:ASC|DESC))?$', re.IGNORECASE)


@dataclass(frozen=True)
class IndexSuggestion:
    text: str
    schema_name: str
    table_name: str
    columns: tuple[str, ...]


def index_suggestions(answer: str) -> list[IndexSuggestion]:
    """CREATE INDEX statements in an answer that HypoPG can cost: on a
    table, plain columns only (an expression or partial index is shown as
    not checked). At most MAX_INDEX_CHECKS, no duplicates."""
    found: list[IndexSuggestion] = []
    seen = set()
    for match in _INDEX_SUGGESTION.finditer(answer):
        parts = parse_qualified_name(match.group(1))
        schema, table = (parts[-2] if len(parts) > 1 else "public"), parts[-1]
        raw_columns = [c.strip() for c in match.group(2).split(",")]
        if not raw_columns or not all(_PLAIN_COLUMN.match(c) for c in raw_columns):
            continue
        columns = tuple(parse_qualified_name(re.sub(r"\s+(ASC|DESC)$", "", c, flags=re.IGNORECASE))[-1] for c in raw_columns)
        key = (schema, table, columns)
        if key in seen:
            continue
        seen.add(key)
        found.append(IndexSuggestion(match.group(0).strip(), schema, table, columns))
        if len(found) == MAX_INDEX_CHECKS:
            break
    return found


VERDICT_NOTES = {
    "recommended": "HypoPG: helps ({pct:+.0f}% weighted cost)",
    "mixed": "HypoPG: mixed — some queries get slower ({pct:+.0f}%)",
    "no_gain": "HypoPG: no real gain — not recommended",
    "unused": "HypoPG: the planner wouldn't use it — not recommended",
    "not_checked": "not checked with HypoPG",
    "error": "HypoPG check failed",
}


def annotate_answer(answer: str, checks: list[tuple[IndexSuggestion, str, float | None]]) -> str:
    """Adds the HypoPG verdict after each suggested index in the answer, so
    an index that wouldn't help is never shown as a recommendation."""
    for suggestion, verdict, pct in checks:
        note = VERDICT_NOTES.get(verdict, verdict).format(pct=pct or 0.0)
        answer = answer.replace(suggestion.text, f"{suggestion.text}  -- {note}", 1)
    return answer
