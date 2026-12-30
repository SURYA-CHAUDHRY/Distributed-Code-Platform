"""In-memory fakes for MongoDB/RabbitMQ so API tests need no infra."""

import os
import sys
from datetime import datetime, timedelta, timezone

import pytest
from bson import ObjectId

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

# Prevent the repo-root .env (copied during local dev) from leaking keys in.
os.environ.setdefault("API_KEYS", "")
os.environ.setdefault("API_KEY", "")

from app import main as main_module  # noqa: E402
from app.circuit_breaker import publish_breaker  # noqa: E402
from app.config import settings  # noqa: E402
from app.ratelimit import submission_limiter  # noqa: E402


class FakeDatabase:
    docs: dict = {}
    updated: list = []

    @classmethod
    def reset(cls):
        cls.docs = {}
        cls.updated = []

    @classmethod
    async def create_submission(cls, language, code):
        doc = {
            "_id": ObjectId(),
            "language": language,
            "code": code,
            "status": "QUEUED",
            "stdout": None,
            "stderr": None,
            "exitCode": None,
            "error": None,
            "createdAt": datetime.now(timezone.utc),
            "updatedAt": datetime.now(timezone.utc),
        }
        cls.docs[str(doc["_id"])] = doc
        return doc

    @classmethod
    async def get_submission(cls, submission_id):
        return cls.docs.get(submission_id)

    @classmethod
    async def list_submissions(cls, limit=50):
        return list(cls.docs.values())[:limit]

    @classmethod
    async def update_status(cls, submission_id, status, error=None):
        cls.updated.append((submission_id, status, error))
        doc = cls.docs.get(submission_id)
        if doc:
            doc["status"] = status.value
            if error is not None:
                doc["error"] = error

    @classmethod
    async def mark_stale_submissions_failed(cls, stale_after_sec, now=None):
        """In-memory mirror of Database.mark_stale_submissions_failed."""
        now = now or datetime.now(timezone.utc)
        cutoff = now - timedelta(seconds=stale_after_sec)
        count = 0
        for doc in cls.docs.values():
            if doc["status"] in ("QUEUED", "RUNNING") and doc["updatedAt"] < cutoff:
                doc["status"] = "FAILED"
                doc["updatedAt"] = now
                doc["error"] = (
                    f"Stale submission cleanup: no progress for over "
                    f"{stale_after_sec}s, marking FAILED (the job may "
                    f"have been lost during an outage). "
                    f"Please resubmit to run again."
                )
                count += 1
        return count


class FakeQueue:
    published: list = []
    fail_with: Exception | None = None

    @classmethod
    def reset(cls):
        cls.published = []
        cls.fail_with = None

    @classmethod
    async def publish_job(cls, job):
        if cls.fail_with is not None:
            raise cls.fail_with
        cls.published.append(job)


@pytest.fixture(autouse=True)
def fake_infra(monkeypatch):
    FakeDatabase.reset()
    FakeQueue.reset()
    submission_limiter.reset()
    publish_breaker.reset()

    saved = (settings.api_key, settings.api_keys, settings.require_https,
             settings.submission_rate_limit_per_minute)
    settings.api_key = ""
    settings.api_keys = ""
    settings.require_https = False
    settings.submission_rate_limit_per_minute = 10

    monkeypatch.setattr(main_module.Database, "create_submission", FakeDatabase.create_submission)
    monkeypatch.setattr(main_module.Database, "get_submission", FakeDatabase.get_submission)
    monkeypatch.setattr(main_module.Database, "list_submissions", FakeDatabase.list_submissions)
    monkeypatch.setattr(main_module.Database, "update_status", FakeDatabase.update_status)
    monkeypatch.setattr(
        main_module.Database,
        "mark_stale_submissions_failed",
        FakeDatabase.mark_stale_submissions_failed,
    )
    monkeypatch.setattr(main_module.JobQueue, "publish_job", FakeQueue.publish_job)

    yield

    (settings.api_key, settings.api_keys, settings.require_https,
     settings.submission_rate_limit_per_minute) = saved
    submission_limiter.reset()
    publish_breaker.reset()


@pytest.fixture()
def client():
    from fastapi.testclient import TestClient

    return TestClient(main_module.app, raise_server_exceptions=False)
