"""Human-readable sizes and durations for text the backend writes itself
(the migration linter's impact sentences, the weekly report)."""


def format_bytes(value: int | float | None) -> str:
    if value is None:
        return "unknown size"
    size = float(value)
    sign = "-" if size < 0 else ""
    size = abs(size)
    for unit in ("bytes", "kB", "MB", "GB", "TB"):
        if size < 1024 or unit == "TB":
            return f"{sign}{size:.0f} {unit}" if unit == "bytes" else f"{sign}{size:.1f} {unit}"
        size /= 1024
    return f"{value} bytes"


def format_count_short(value: int | float | None) -> str:
    """A large count in a short form for a Dashboard tile: 950, 45 k,
    160 M, 1.2 B (one decimal below 10 of a unit)."""
    if value is None:
        return "—"
    number = float(value)
    for divisor, suffix in ((1_000_000_000, "B"), (1_000_000, "M"), (1_000, "k")):
        if abs(number) >= divisor:
            scaled = number / divisor
            return f"{scaled:.1f} {suffix}" if abs(scaled) < 10 else f"{scaled:.0f} {suffix}"
    return f"{number:.0f}"


def format_seconds(seconds: int | float | None) -> str:
    seconds = int(seconds or 0)
    if seconds < 60:
        return f"{seconds}s"
    if seconds < 3600:
        return f"{seconds // 60}m{seconds % 60:02d}s"
    return f"{seconds // 3600}h{(seconds % 3600) // 60:02d}m"
