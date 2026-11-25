# Demo target: PostgreSQL 16 plus HypoPG, so the What-if Indexes screen can
# cost hypothetical indexes against the demo workload. The Debian-based
# official image keeps the apt.postgresql.org repository configured, where
# HypoPG is packaged per PostgreSQL major version.
FROM postgres:16-bookworm

RUN apt-get update \
    && apt-get install -y --no-install-recommends "postgresql-${PG_MAJOR}-hypopg" \
    && rm -rf /var/lib/apt/lists/*

# The server log directory (docker-compose.yml, Sprint 15). Created here so
# the empty pgdba_demo_logs volume mounted on it takes over postgres as its
# owner; 0755 so the backend's read-only mount can list and read the files.
RUN mkdir -p /var/log/postgresql/server \
    && chown postgres:postgres /var/log/postgresql/server \
    && chmod 0755 /var/log/postgresql/server
