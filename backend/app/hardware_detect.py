import psutil

# On Docker Desktop (Windows/Mac) this reads the Docker VM's allocated memory,
# not the real host machine's — the architecture doc's own flagged risk. There
# is no reliable way to tell that apart from a genuine bare-metal Linux host
# from inside the container, so the caveat is always shown rather than only
# when some fragile heuristic fires.
DOCKER_CAVEAT = (
    "Detected from inside the backend's own container. On Docker Desktop (Windows/Mac) this is "
    "the Docker VM's allocated memory, not necessarily your real machine's — check it matches "
    "before saving."
)


HOST_METRICS_NOTE = (
    "Read from this database's host metrics source (node_exporter) — the database server's own RAM and "
    "CPU count."
)


def detect_hardware() -> dict:
    ram_mb = int(psutil.virtual_memory().total / (1024 * 1024))
    cpu_cores = psutil.cpu_count(logical=True) or 1
    return {"detected_ram_mb": ram_mb, "detected_cpu_cores": cpu_cores, "caveat": DOCKER_CAVEAT, "source": "container"}


def detection_from_host_metrics(memory_total_bytes: float | None, cpu_cores: float | None) -> dict | None:
    """Sprint 14: the database server's real RAM and CPUs from its host
    metrics (app/host_metrics.py), when both are known — better than the
    backend container, which may not even run on the same machine."""
    if not memory_total_bytes or not cpu_cores:
        return None
    return {
        "detected_ram_mb": int(memory_total_bytes / (1024 * 1024)),
        "detected_cpu_cores": int(cpu_cores),
        "caveat": HOST_METRICS_NOTE,
        "source": "host_metrics",
    }
