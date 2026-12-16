"""The "local" AI provider is only trusted with unmasked data when its
endpoint really is inside the network (security audit 2026-12-14, L14).
Name lookups use the fixed table in conftest.py (FAKE_DNS)."""

import uuid
from datetime import datetime, timezone

import pytest
from fastapi import BackgroundTasks

from app import ai_providers, explain_slots
from app.ai_providers import endpoint_is_internal, is_cloud_provider
from app.routers import ai_settings, assistant, query_analysis
from app.schemas import QueryAnalysisRequest

TARGET_ID = uuid.UUID("8b0f4c1e-1111-4222-8333-944455556666")
ANALYSIS_ID = uuid.UUID("2c9d7f00-aaaa-4bbb-8ccc-dddddddddddd")
NOW = datetime(2026, 12, 16, tzinfo=timezone.utc)
PUBLIC_ENDPOINT = "https://api.openai.com/v1/chat/completions"
INTERNAL_ENDPOINT = "http://ollama:11434/v1/chat/completions"


@pytest.fixture(autouse=True)
def clean_slots(monkeypatch):
    monkeypatch.setattr(explain_slots, "_active", {})
    monkeypatch.setattr(explain_slots, "_connections", {})
    monkeypatch.setattr(explain_slots, "_stopped", set())


@pytest.mark.parametrize(
    "url",
    [
        INTERNAL_ENDPOINT,
        "http://localhost:11434/v1/chat/completions",
        "https://llm.internal.example/v1/chat/completions",
        "http://10.1.2.3:8000/v1/chat/completions",
        "http://172.16.0.1/v1",
        "http://172.31.255.254/v1",
        "http://192.168.1.10/v1",
        "http://127.0.0.1:11434/v1",
        "http://169.254.10.10/v1",
        "http://[::1]:11434/v1",
        "http://[fd12:3456::1]/v1",
        "http://[fe80::1%25eth0]/v1",
        "http://[::ffff:10.0.0.1]/v1",
    ],
)
def test_internal_endpoints(url):
    assert endpoint_is_internal(url)
    assert not is_cloud_provider("local", url)


@pytest.mark.parametrize(
    "url",
    [
        PUBLIC_ENDPOINT,
        "http://104.18.6.192/v1",
        "http://172.32.0.1/v1",  # just past 172.16.0.0/12
        "http://100.64.1.1/v1",  # carrier-grade NAT: not assumed to be ours
        "http://[2606:4700::1111]/v1",
        "https://does-not-resolve.example/v1",  # unresolvable: masked, not trusted
        "https://split.example/v1",  # one public address among private ones
        "not a url",
        "",
        None,
    ],
)
def test_outside_or_unknown_endpoints_are_treated_as_cloud(url):
    assert not endpoint_is_internal(url)
    assert is_cloud_provider("local", url)


def test_gemini_is_always_cloud_and_no_provider_never_is():
    assert is_cloud_provider("gemini", INTERNAL_ENDPOINT)
    assert not is_cloud_provider(None, PUBLIC_ENDPOINT)


def test_a_lookup_that_raises_counts_as_outside(monkeypatch):
    def broken(_host):
        raise UnicodeError("label too long")

    monkeypatch.setattr(ai_providers, "_resolve", broken)
    assert not endpoint_is_internal(INTERNAL_ENDPOINT)


# --- Every AI path applies it ------------------------------------------------------


class FakeStore:
    def __init__(self, answer=lambda sql, params: None):
        self.answer = answer
        self.executed = []
        self._last = None

    def __call__(self):
        return self

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def cursor(self):
        return self

    def commit(self):
        pass

    def execute(self, sql, params=()):
        sql = " ".join(sql.split())
        self.executed.append((sql, params))
        self._last = self.answer(sql, params)

    def fetchone(self):
        return self._last


def settings_row_for(endpoint):
    return ("local", endpoint, "gpt-4o", None, NOW)


@pytest.mark.parametrize("endpoint, forced", [(PUBLIC_ENDPOINT, True), (INTERNAL_ENDPOINT, False)])
def test_settings_say_whether_masking_is_forced(endpoint, forced):
    out = ai_settings._row_to_out(settings_row_for(endpoint))
    assert out.masking_forced is forced


@pytest.mark.parametrize("endpoint, stored", [(PUBLIC_ENDPOINT, True), (INTERNAL_ENDPOINT, False)])
def test_query_analysis_forces_anonymize_for_an_outside_endpoint(monkeypatch, endpoint, stored):
    def answer(sql, params):
        if sql.startswith("SELECT provider, endpoint_url"):
            return ("local", endpoint)
        if sql.startswith("INSERT INTO query_analyses"):
            return (ANALYSIS_ID, TARGET_ID, params[1], params[2], None, None, None, None, "pending", None, None, NOW, None)
        return None

    store = FakeStore(answer)
    monkeypatch.setattr(query_analysis, "store_conn", store)

    out = query_analysis.create_query_analysis(
        TARGET_ID, QueryAnalysisRequest(query="SELECT 1", anonymize=False), BackgroundTasks()
    )

    assert out.anonymize is stored


def test_query_analysis_run_masks_for_an_outside_endpoint(monkeypatch):
    """Anonymize was off when the analysis was created; the endpoint turns
    out to be public when it runs, so the AI still only gets masked text."""

    def answer(sql, _params):
        if sql.startswith("SELECT target_id, original_query"):
            return (TARGET_ID, "SELECT * FROM orders WHERE email = 'bob@example.com'", False, "pending")
        if sql.startswith("SELECT provider"):
            return ("local", PUBLIC_ENDPOINT, "gpt-4o", None)
        if sql.startswith("SELECT status FROM query_analyses"):
            return ("pending",)
        return None

    monkeypatch.setattr(query_analysis, "store_conn", FakeStore(answer))

    class FakeTarget:
        def __enter__(self):
            return self

        def __exit__(self, *exc):
            return False

        def cursor(self):
            return self

        def execute(self, *_args):
            pass

        def fetchall(self):
            return [("public", "orders", "r", "email")]

    monkeypatch.setattr(query_analysis, "connect_to_target", lambda *_a, **_k: FakeTarget())
    monkeypatch.setattr(query_analysis, "run_explain_analyze", lambda *_a: "Seq Scan on orders")
    prompts = []

    def fake_ai(_provider, _key, _url, _model, prompt):
        prompts.append(prompt)
        return "ok"

    monkeypatch.setattr(query_analysis, "call_ai", fake_ai)

    query_analysis._run_analysis(ANALYSIS_ID)

    (prompt,) = prompts
    assert "bob@example.com" not in prompt and "orders" not in prompt and "email" not in prompt


def test_assistant_masks_for_an_outside_endpoint_or_sends_nothing(monkeypatch):
    job_id = "job-1"
    assistant._jobs[job_id] = {"status": "pending", "created": NOW}
    monkeypatch.setattr(assistant, "gather_facts", lambda *_a: "orders blocked by billing-worker")

    def masking_unavailable(*_a):
        raise RuntimeError("target unreachable")

    monkeypatch.setattr(assistant, "mask_facts_for_cloud", masking_unavailable)
    sent = []
    monkeypatch.setattr(assistant, "call_ai", lambda *a: sent.append(a) or "answer")

    try:
        assistant._run(job_id, TARGET_ID, "Why was it slow?", None, ("local", PUBLIC_ENDPOINT, "gpt-4o", None))
        job = assistant._jobs[job_id]
    finally:
        assistant._jobs.pop(job_id, None)

    assert sent == []
    assert job["status"] == "error" and "outside your network" in job["error"]
