"""Stale QUEUED/RUNNING cleanup sweep.

The one path the best-effort terminal updates cannot cover: MongoDB is
down at the moment the API (enqueue failure) or the worker (dead-letter)
tries to mark a submission FAILED. The scheduled sweep in
app/stale_cleanup.py retries periodically and marks anything stranded in
QUEUED/RUNNING past the staleness threshold as FAILED.

Run with:  cd api-service && python -m pytest tests/test_stale_cleanup.py -q
"""

import asyncio
from contextlib import suppress
from datetime import timedelta

from app import stale_cleanup
from app.config import settings
from app.database import Database, utc_now
from conftest import FakeDatabase

# The real (unpatched) implementation, captured at import time before the
# autouse fixture swaps in the fake, for the query-construction test.
_REAL_MARK_STALE = Database.__dict__["mark_stale_submissions_failed"].__func__


def _seed(status: str, age_sec: int):
    """Create a fake doc with the given status, backdated by age_sec."""
    doc = asyncio.run(FakeDatabase.create_submission("python", "print('hi')"))
    doc["status"] = status
    doc["updatedAt"] = utc_now() - timedelta(seconds=age_sec)
    return doc


def test_old_queued_and_running_marked_failed(client):
    old_queued = _seed("QUEUED", age_sec=7200)
    old_running = _seed("RUNNING", age_sec=7200)
    fresh_queued = _seed("QUEUED", age_sec=0)
    old_completed = _seed("COMPLETED", age_sec=7200)

    count = asyncio.run(stale_cleanup.cleanup_stale_submissions_once())

    assert count == 2
    assert old_queued["status"] == "FAILED"
    assert "Stale submission cleanup" in old_queued["error"]
    assert old_running["status"] == "FAILED"
    # Fresh and already-terminal submissions are untouched.
    assert fresh_queued["status"] == "QUEUED"
    assert old_completed["status"] == "COMPLETED"

    # The stranded submission is now visibly FAILED through the API,
    # instead of sitting in QUEUED forever.
    resp = client.get(f"/submissions/{old_queued['_id']}")
    assert resp.status_code == 200
    assert resp.json()["status"] == "FAILED"


def test_staleness_threshold_respected_and_overridable():
    doc = _seed("QUEUED", age_sec=300)

    # Default threshold is 900s: a 5-minute-old QUEUED doc is not stale.
    assert asyncio.run(stale_cleanup.cleanup_stale_submissions_once()) == 0
    assert doc["status"] == "QUEUED"

    # A shorter explicit threshold sweeps it.
    count = asyncio.run(stale_cleanup.cleanup_stale_submissions_once(60))
    assert count == 1
    assert doc["status"] == "FAILED"


class _FakeResult:
    modified_count = 3


class _FakeCollection:
    def __init__(self):
        self.calls = []

    async def update_many(self, filt, update):
        self.calls.append((filt, update))
        return _FakeResult()


def test_database_query_targets_only_stale_non_terminal(monkeypatch):
    fake = _FakeCollection()
    monkeypatch.setattr(
        Database, "submissions", classmethod(lambda cls: fake)
    )
    monkeypatch.setattr(
        Database,
        "mark_stale_submissions_failed",
        classmethod(_REAL_MARK_STALE),
    )

    now = utc_now()
    count = asyncio.run(Database.mark_stale_submissions_failed(900, now=now))

    assert count == 3
    filt, update = fake.calls[0]
    assert filt["status"] == {"$in": ["QUEUED", "RUNNING"]}
    assert filt["updatedAt"] == {"$lt": now - timedelta(seconds=900)}
    assert update["$set"]["status"] == "FAILED"
    assert update["$set"]["updatedAt"] == now
    assert "Stale submission cleanup" in update["$set"]["error"]
    assert "900s" in update["$set"]["error"]


def test_cleanup_loop_survives_mongodb_outage_and_recovers(monkeypatch):
    doc = _seed("QUEUED", age_sec=3600)
    attempts = {"n": 0}

    async def flaky_mark_stale(cls, stale_after_sec, now=None):
        attempts["n"] += 1
        if attempts["n"] < 3:
            raise RuntimeError("MongoDB is down")
        return await FakeDatabase.mark_stale_submissions_failed(
            stale_after_sec, now
        )

    monkeypatch.setattr(
        Database, "mark_stale_submissions_failed", classmethod(flaky_mark_stale)
    )
    monkeypatch.setattr(settings, "stale_cleanup_interval_sec", 0.01)
    monkeypatch.setattr(settings, "stale_submission_after_sec", 60)

    async def run_loop_briefly():
        task = asyncio.create_task(stale_cleanup.stale_cleanup_loop())
        await asyncio.sleep(0.3)
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task

    # Must not raise: failed sweeps are logged and retried, and once Mongo
    # is "back" the stranded submission is swept to FAILED on its own.
    asyncio.run(run_loop_briefly())

    assert attempts["n"] >= 3
    assert doc["status"] == "FAILED"
