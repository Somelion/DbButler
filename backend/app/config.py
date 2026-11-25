from pydantic_settings import BaseSettings

INSECURE_DEFAULT_SECRET_KEY = "dev-only-insecure-key-change-me"

# example.env used to ship this exact value as APP_AUTH_TOKEN, so anyone who
# copied it unchanged had an API "protected" by a publicly known token.
KNOWN_INSECURE_AUTH_TOKENS = {INSECURE_DEFAULT_SECRET_KEY, "changeme", "change-me", "secret", "token"}
# `openssl rand -hex 32` (what README/example.env suggest) gives 64 chars;
# anything under 32 is short enough to be guessable or hand-typed.
MIN_AUTH_TOKEN_LENGTH = 32


class Settings(BaseSettings):
    """Backend configuration, sourced from environment variables set in docker-compose.yml."""

    store_database_url: str = "postgresql://pgdba:pgdba@pgdba-store:5432/pgdba_store"

    # Store connection pool (app/db/store.py). Request handlers and the
    # scheduler's per-target workers share it; a caller waits up to the
    # timeout for a free connection instead of opening an unbounded number.
    store_pool_max_size: int = 20
    store_pool_timeout_seconds: float = 30.0

    # How many targets each scheduler job works on at the same time
    # (app/scheduler.py), so one slow or unreachable target no longer holds
    # up every other target's collection.
    scheduler_max_parallel_targets: int = 4

    # Refactoring Advisor's partitioning rule (app/refactoring_advisor.py):
    # a table smaller than this is never suggested for partitioning — below
    # roughly a gigabyte, partition management usually costs more than it
    # saves. Lower it to try the rule on the small demo tables.
    refactor_partition_min_table_mb: int = 1024

    # Index Advisor only suggests dropping an index with zero scans once the
    # usage counters cover at least this many days (app/index_analysis.py).
    # 30 by default so month-end and other monthly jobs have had a chance to
    # use it; a week was too short (Sprint 9). Lower it only on a demo.
    unused_index_min_stats_age_days: int = 30

    # Encrypts stored target credentials (and AI provider keys, webhook
    # URLs) at rest. The insecure default below is only ever accepted if
    # allow_insecure_secret_key is also set — see the check below.
    secret_key: str = INSECURE_DEFAULT_SECRET_KEY

    # Explicit, named escape hatch for a genuinely disposable local
    # instance (e.g. a one-off look at the demo data) — anything else
    # should set a real secret_key instead of flipping this.
    allow_insecure_secret_key: bool = False

    # Sprint 16: people log in as local users (app/users.py). AUTH_TOKEN
    # stays as an API token for scripts (it acts as an admin and shows as
    # "api-token" in the audit log) and as the proof of access the one-time
    # setup screen asks for. Optional: leave it empty to allow user logins
    # only (then the first admin must come from ADMIN_USERNAME/PASSWORD).
    auth_token: str = ""

    # The first admin, created once at startup while there are no users.
    # Ignored after that; remove the password from .env once you've logged in.
    admin_username: str = ""
    admin_password: str = ""

    # A login session ends after this long without a request, and at the
    # latest this many hours after logging in.
    session_idle_minutes: int = 30
    session_max_hours: int = 12
    # The session cookie is marked Secure when the request came over HTTPS
    # (nginx sets X-Forwarded-Proto). Set true to always mark it Secure.
    session_cookie_always_secure: bool = False

    # Separate, narrower tokens for the machine integrations (app/auth.py):
    # MCP_TOKEN opens only the read-only MCP endpoint (/api/mcp) an AI agent
    # talks to, METRICS_TOKEN only the Prometheus scrape endpoint. Neither
    # can reach the rest of the API (Apply DDL, settings, ...). Unset = that
    # endpoint is off (404).
    mcp_token: str = ""
    metrics_token: str = ""

    # The address people open DbButler at (e.g. https://dbbutler.example.com),
    # used for links in the weekly report's webhook message. Optional: the
    # message simply has no link without it.
    public_url: str = ""

    # Feature flags (FEATURE_* in docker-compose.yml, APP_FEATURE_* in .env),
    # read by the UI from /api/features. Off by default.
    #   feature_workload_3d: the Workload Map's "3D map" view.
    feature_workload_3d: bool = False

    # Comma-separated list of origins the UI is allowed to call the API from.
    cors_allowed_origins: str = "http://localhost:5173"

    # Server log directories (Sprint 15) are only read from under this
    # path: mount each target's log directory read-only below it (e.g.
    # /pglogs/db1). The backend never reads files anywhere else.
    server_log_root: str = "/pglogs"
    # Largest server log file accepted by the upload on the Time Machine
    # (also the limit for a gzip file's unpacked size).
    max_log_upload_mb: int = 50

    # When true, the backend also writes its log to {log_dir}/backend.log
    # (rotating). Controlled by LOG_TO_FILE in .env.
    log_to_file: bool = False
    log_dir: str = "/logs"
    # DEBUG | INFO | WARNING | ERROR. INFO logs lifecycle events and each
    # problem once (app/logging_setup.py); DEBUG adds the repeats.
    log_level: str = "INFO"


settings = Settings()

if settings.secret_key == INSECURE_DEFAULT_SECRET_KEY and not settings.allow_insecure_secret_key:
    raise RuntimeError(
        "SECRET_KEY is still the well-known insecure default. Every stored credential (target "
        "passwords, AI provider keys, webhook URLs) is encrypted with this key, so leaving it "
        "unchanged means anyone who knows the default can decrypt them. Set APP_SECRET_KEY in "
        ".env to a random value, e.g.:\n"
        "    openssl rand -hex 32\n"
        "For a genuinely disposable local instance only, set APP_ALLOW_INSECURE_SECRET_KEY=true "
        "in .env to bypass this check."
    )

# An empty token just means "no API token" (Sprint 16: people log in as
# users) — but a token that's set to a known or trivially short value
# would silently "work", so it's refused at startup instead.
if settings.auth_token and (
    settings.auth_token in KNOWN_INSECURE_AUTH_TOKENS or len(settings.auth_token) < MIN_AUTH_TOKEN_LENGTH
):
    raise RuntimeError(
        f"AUTH_TOKEN is a well-known default or shorter than {MIN_AUTH_TOKEN_LENGTH} characters. It's an "
        "admin-level API token, so it must be a long random value. Set APP_AUTH_TOKEN in .env, "
        "e.g.:\n"
        "    openssl rand -hex 32"
    )

# The integration tokens get the same rule, and must not repeat AUTH_TOKEN:
# the point of a separate token is that leaking it (it sits in an AI agent's
# or Prometheus' config) can't unlock the rest of the API.
for _name, _token in (("MCP_TOKEN", settings.mcp_token), ("METRICS_TOKEN", settings.metrics_token)):
    if not _token:
        continue
    if _token in KNOWN_INSECURE_AUTH_TOKENS or len(_token) < MIN_AUTH_TOKEN_LENGTH:
        raise RuntimeError(
            f"{_name} is a well-known default or shorter than {MIN_AUTH_TOKEN_LENGTH} characters. Set "
            f"APP_{_name} in .env to a long random value (openssl rand -hex 32), or leave it empty to "
            "keep that endpoint off."
        )
    if _token == settings.auth_token:
        raise RuntimeError(
            f"{_name} is the same as AUTH_TOKEN. It must be a different value, so whoever holds it "
            "(an AI agent, a Prometheus server) can't use the rest of the API."
        )
if settings.mcp_token and settings.mcp_token == settings.metrics_token:
    raise RuntimeError(
        "MCP_TOKEN and METRICS_TOKEN are the same value. Give each its own, so a Prometheus "
        "server's token can't also query the MCP endpoint."
    )
