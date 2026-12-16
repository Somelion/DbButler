import os

# app/config.py refuses to load with the insecure default secret key or a
# short auth token — give the test process real-looking values before any
# app module is imported. Nothing here connects to a database.
os.environ.setdefault("SECRET_KEY", "test-secret-key-" + "0" * 48)
os.environ.setdefault("AUTH_TOKEN", "test-auth-token-" + "0" * 48)

import pytest  # noqa: E402


@pytest.fixture(autouse=True)
def audit_rows(monkeypatch):
    """audit() also writes to the store's audit_log (Sprint 16); tests have
    no store, so the rows are collected here instead."""
    from app import logging_setup

    rows: list[dict] = []
    monkeypatch.setattr(logging_setup, "write_audit_row", rows.append)
    return rows


# Names the AI endpoint check (app/ai_providers.py::endpoint_is_internal)
# may look up in tests: a fixed answer instead of real DNS, so results don't
# depend on the machine. Anything else doesn't resolve.
FAKE_DNS = {
    "localhost": ["127.0.0.1", "::1"],
    "ollama": ["172.18.0.5"],
    "llm.internal.example": ["10.20.30.40"],
    "api.openai.com": ["104.18.6.192"],
    "split.example": ["10.0.0.7", "104.18.6.193"],
}


@pytest.fixture(autouse=True)
def fake_dns(monkeypatch):
    import ipaddress
    import socket

    from app import ai_providers

    def resolve(host):
        if host in FAKE_DNS:
            return set(FAKE_DNS[host])
        try:  # an address literal resolves to itself, as with real DNS
            ipaddress.ip_address(host.split("%", 1)[0])
        except ValueError:
            raise socket.gaierror(socket.EAI_NONAME, "Name or service not known") from None
        return {host}

    monkeypatch.setattr(ai_providers, "_resolve", resolve)
