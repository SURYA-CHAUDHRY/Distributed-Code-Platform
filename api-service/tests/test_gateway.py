"""Auth, rate-limiting, circuit-breaker, enqueue-failure and cache tests.

Run with:  cd api-service && python -m pytest tests -q
(Fakes in conftest.py replace MongoDB/RabbitMQ; no infra needed.)
"""

import asyncio
import uuid

import pytest

from app.circuit_breaker import CircuitBreaker, CircuitOpenError
from app.config import settings

from conftest import FakeDatabase, FakeQueue

PAYLOAD = {"language": "python", "code": "print('hi')"}
# NOTE: POST /submissions returns 200 (FastAPI default), as before these tests.


def _post(client, **headers):
    return client.post("/submissions", json=PAYLOAD, headers=headers)


# ---------------------------------------------------------------- auth

def test_anonymous_allowed_when_no_keys_configured(client):
    resp = _post(client)
    assert resp.status_code == 200
    assert resp.json()["status"] == "QUEUED"
    assert len(FakeQueue.published) == 1


def test_missing_and_wrong_keys_rejected_when_configured(client):
    settings.api_keys = "alice-secret:alice,bob-secret:bob"
    assert _post(client).status_code == 401
    assert _post(client, **{"X-API-Key": "wrong"}).status_code == 401
    assert _post(client, Authorization="Bearer wrong").status_code == 401
    assert FakeQueue.published == []


def test_valid_key_accepted_via_header_and_bearer(client):
    settings.api_keys = "alice-secret:alice"
    assert _post(client, **{"X-API-Key": "alice-secret"}).status_code == 200
    assert _post(client, Authorization="Bearer alice-secret").status_code == 200


def test_https_required_when_enabled(client):
    settings.api_keys = "alice-secret:alice"
    settings.require_https = True
    # Header absent and TestClient scheme is http -> rejected before auth.
    resp = _post(client, **{"X-API-Key": "alice-secret"})
    assert resp.status_code == 403
    # Behind the nginx gateway X-Forwarded-Proto reports https.
    resp = _post(
        client,
        **{"X-API-Key": "alice-secret", "X-Forwarded-Proto": "https"},
    )
    assert resp.status_code == 200


# ---------------------------------------------------------- rate limiting

def test_per_user_rate_limit(client):
    settings.api_keys = "alice-secret:alice,bob-secret:bob"
    settings.submission_rate_limit_per_minute = 3

    for _ in range(3):
        assert _post(client, **{"X-API-Key": "alice-secret"}).status_code == 200
    limited = _post(client, **{"X-API-Key": "alice-secret"})
    assert limited.status_code == 429
    assert int(limited.headers["Retry-After"]) >= 1

    # A different user has an independent budget.
    assert _post(client, **{"X-API-Key": "bob-secret"}).status_code == 200


def test_per_ip_rate_limit_when_anonymous(client):
    settings.submission_rate_limit_per_minute = 2
    assert _post(client).status_code == 200
    assert _post(client).status_code == 200
    assert _post(client).status_code == 429


# ------------------------------------------------------- circuit breaker

def test_circuit_breaker_opens_and_fails_fast():
    clock = {"now": 0.0}
    breaker = CircuitBreaker(failure_threshold=2, reset_timeout_sec=30,
                               clock=lambda: clock["now"])
    calls = {"n": 0}

    async def fail():
        calls["n"] += 1
        raise RuntimeError("boom")

    async def scenario():
        for _ in range(2):
            with pytest.raises(RuntimeError):
                await breaker.call(fail)
        assert breaker.state == "open"
        with pytest.raises(CircuitOpenError):
            await breaker.call(fail)
        assert calls["n"] == 2  # fail-fast: downstream not called

    asyncio.run(scenario())


def test_circuit_breaker_half_open_success_closes():
    clock = {"now": 0.0}
    breaker = CircuitBreaker(failure_threshold=1, reset_timeout_sec=10,
                               clock=lambda: clock["now"])

    async def fail():
        raise RuntimeError("boom")

    async def ok():
        return "fine"

    async def scenario():
        with pytest.raises(RuntimeError):
            await breaker.call(fail)
        assert breaker.state == "open"
        clock["now"] = 11.0
        assert breaker.state == "half_open"
        assert await breaker.call(ok) == "fine"
        assert breaker.state == "closed"

    asyncio.run(scenario())


# ------------------------------------------------- enqueue failure != QUEUED

def test_enqueue_failure_marks_submission_failed(client):
    FakeQueue.fail_with = RuntimeError("rabbit down")
    resp = _post(client)
    assert resp.status_code == 503
    doc = next(iter(FakeDatabase.docs.values()))
    assert doc["status"] == "FAILED"
    assert "rabbit down" in doc["error"]


# ------------------------------------------------------------------ cache

def test_cache_miss_then_hit_and_bypass(client):
    q = f"?probe={uuid.uuid4()}"
    first = client.get(f"/health{q}")
    assert first.headers.get("x-cache") == "MISS"
    second = client.get(f"/health{q}")
    assert second.headers.get("x-cache") == "HIT"
    assert second.json() == first.json()

    bypassed = client.get(f"/health{q}", headers={"X-Bypass-Cache": "1"})
    assert bypassed.headers.get("x-cache") == "BYPASS"


def test_queued_submission_response_not_cached(client):
    created = _post(client)
    sid = created.json()["submissionId"]
    q = f"?probe={uuid.uuid4()}"
    assert client.get(f"/submissions/{sid}{q}").json()["status"] == "QUEUED"
    doc = FakeDatabase.docs[sid]
    doc["status"] = "COMPLETED"
    # QUEUED was not cached, so the transition is visible immediately.
    assert client.get(f"/submissions/{sid}{q}").json()["status"] == "COMPLETED"
