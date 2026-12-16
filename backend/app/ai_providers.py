"""Thin REST clients for the two AI providers the AI Query Analysis feature
supports (see docs/FUNCTIONAL_SPEC.md's Settings section) — Google Gemini's
free-tier API, and a self-hosted OpenAI-compatible chat/completions endpoint
(e.g. Ollama) for a local model. Deliberately plain `requests` calls rather
than the google-generativeai SDK — one dependency instead of a provider-
specific one, and the local-model path needs a generic HTTP client anyway.
"""

import ipaddress
import socket
from urllib.parse import urlsplit

import requests

from app.url_safety import redact_secret

AI_REQUEST_TIMEOUT_SECONDS = 120

# Providers outside the customer's network (Sprint 14: DbButler is on-prem).
# They are used only after an admin enters an API key, and only ever get
# masked data: AI Query Analysis forces Anonymize on, index coverage
# analysis is always masked, and the Time Machine's facts have every name
# replaced (app/query_anonymizer.py::anonymize_facts). The local provider
# stays inside the network and needs neither — as long as its endpoint
# really is inside it (see is_cloud_provider).
CLOUD_PROVIDERS = frozenset({"gemini"})

# Addresses that are inside an organisation's own network: RFC 1918,
# loopback, link-local, and their IPv6 counterparts (unique local, link-
# local, loopback). Deliberately a fixed list rather than ipaddress's
# is_private, whose meaning has shifted between Python releases. Carrier-
# grade NAT (100.64.0.0/10) is left out on purpose: it may be someone
# else's network, and a wrong "outside" verdict only means more masking.
INTERNAL_NETWORKS = tuple(
    ipaddress.ip_network(network)
    for network in (
        "10.0.0.0/8",
        "172.16.0.0/12",
        "192.168.0.0/16",
        "127.0.0.0/8",
        "169.254.0.0/16",
        "::1/128",
        "fc00::/7",
        "fe80::/10",
    )
)


def _is_internal_address(address: str) -> bool:
    try:
        ip = ipaddress.ip_address(address.split("%", 1)[0])  # drop an IPv6 zone id
    except ValueError:
        return False
    if ip.version == 6 and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    return any(ip in network for network in INTERNAL_NETWORKS)


def _resolve(host: str) -> set[str]:
    """Every address the host resolves to (the tests replace this)."""
    return {info[4][0] for info in socket.getaddrinfo(host, None, type=socket.SOCK_STREAM)}


def endpoint_is_internal(url: str | None) -> bool:
    """True only when the endpoint's host resolves, and every address it
    resolves to is inside the network (INTERNAL_NETWORKS). A host that
    doesn't resolve, a malformed URL, or one public address among private
    ones all count as outside — the safe direction, since "outside" only
    means the data is masked (security audit 2026-12-14, L14)."""
    if not url:
        return False
    try:
        host = urlsplit(url).hostname
    except ValueError:
        return False
    if not host:
        return False
    try:
        addresses = _resolve(host)
    except (OSError, UnicodeError):
        return False
    return bool(addresses) and all(_is_internal_address(address) for address in addresses)


def is_cloud_provider(provider: str | None, endpoint_url: str | None = None) -> bool:
    """Whether data sent to this provider leaves the network, so must be
    masked. Gemini always does. The "local" provider (any OpenAI-compatible
    endpoint) counts as cloud unless its endpoint resolves to internal
    addresses only — an admin pointing it at a public service such as
    api.openai.com gets masking, not a silent leak. Checked again before
    every call, so a DNS change is picked up. No provider: nothing is sent."""
    if provider in CLOUD_PROVIDERS:
        return True
    if provider == "local":
        return not endpoint_is_internal(endpoint_url)
    return False


# Shown on an AI analysis whose stored key fails to decrypt (cryptography's
# InvalidToken), which happens after SECRET_KEY changes.
UNDECRYPTABLE_API_KEY_MESSAGE = (
    "The stored AI API key can no longer be decrypted (SECRET_KEY changed?) — an admin must "
    "re-enter it in Settings → AI."
)

# Shown on an analysis that was still running when the backend stopped: its
# background task died with the process, so nothing else would ever finish it.
INTERRUPTED_MESSAGE = "DbButler restarted while this analysis was running. Run it again."

GEMINI_ENDPOINT_TEMPLATE = "https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"


class AiProviderError(Exception):
    """Raised on any failure to reach or parse a response from an AI
    provider — the background task in routers/query_analysis.py catches
    this and records it as the analysis's error, rather than letting it
    propagate and crash the background task silently."""


def _call_gemini(api_key: str, model_name: str, prompt: str) -> str:
    if not api_key:
        raise AiProviderError("No Gemini API key is configured. Add one in Settings.")

    url = GEMINI_ENDPOINT_TEMPLATE.format(model=model_name)
    try:
        # The key travels in a header, not the ?key= query parameter —
        # requests includes the full URL in its exception messages, which
        # end up stored in query_analyses.error and shown in the UI.
        response = requests.post(
            url,
            headers={"x-goog-api-key": api_key},
            json={"contents": [{"role": "user", "parts": [{"text": prompt}]}]},
            timeout=AI_REQUEST_TIMEOUT_SECONDS,
        )
        if response.status_code == 404:
            # Google retires model names fairly often (gemini-1.5-flash, this
            # app's original default, was retired) — a 404 here overwhelmingly
            # means the configured model name no longer exists, not that the
            # endpoint itself moved, so point the user at the fix directly
            # rather than surfacing a bare "404 Not Found".
            raise AiProviderError(
                f"Gemini model '{model_name}' was not found. It may have been retired — check "
                "https://ai.google.dev/gemini-api/docs/models for a current model name (e.g. "
                "gemini-2.5-flash) and update it in Settings."
            )
        response.raise_for_status()
        data = response.json()
        return data["candidates"][0]["content"]["parts"][0]["text"]
    except requests.RequestException as exc:
        raise AiProviderError(f"Gemini request failed: {redact_secret(str(exc), api_key)}") from exc
    except (KeyError, IndexError) as exc:
        raise AiProviderError(f"Unexpected Gemini response shape: {exc}") from exc


def _call_local(endpoint_url: str, api_key: str | None, model_name: str, prompt: str) -> str:
    if not endpoint_url:
        raise AiProviderError("No local model endpoint URL is configured. Add one in Settings.")

    headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
    try:
        response = requests.post(
            endpoint_url,
            headers=headers,
            json={"model": model_name, "messages": [{"role": "user", "content": prompt}]},
            timeout=AI_REQUEST_TIMEOUT_SECONDS,
        )
        response.raise_for_status()
        data = response.json()
        return data["choices"][0]["message"]["content"]
    except requests.RequestException as exc:
        raise AiProviderError(f"Local model request failed: {redact_secret(str(exc), api_key)}") from exc
    except (KeyError, IndexError) as exc:
        raise AiProviderError(f"Unexpected local model response shape: {exc}") from exc


def call_ai(provider: str, api_key: str | None, endpoint_url: str | None, model_name: str, prompt: str) -> str:
    if provider == "gemini":
        return _call_gemini(api_key, model_name, prompt)
    if provider == "local":
        return _call_local(endpoint_url, api_key, model_name, prompt)
    raise AiProviderError(f"Unknown AI provider: {provider}")
