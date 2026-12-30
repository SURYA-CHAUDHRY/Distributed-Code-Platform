from datetime import datetime, timedelta, timezone
from typing import Any, Optional

from bson import ObjectId
from motor.motor_asyncio import AsyncIOMotorClient, AsyncIOMotorDatabase

from app.config import settings
from app.schemas import SubmissionStatus


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


class Database:
    client: Optional[AsyncIOMotorClient] = None
    db: Optional[AsyncIOMotorDatabase] = None

    @classmethod
    async def connect(cls) -> None:
        cls.client = AsyncIOMotorClient(settings.mongodb_uri)
        cls.db = cls.client.get_default_database()

    @classmethod
    async def disconnect(cls) -> None:
        if cls.client:
            cls.client.close()

    @classmethod
    def submissions(cls):
        assert cls.db is not None
        return cls.db.submissions

    @classmethod
    def doc_to_response(cls, doc: dict[str, Any]) -> dict[str, Any]:
        return {
            "submissionId": str(doc["_id"]),
            "language": doc["language"],
            "code": doc["code"],
            "status": doc["status"],
            "stdout": doc.get("stdout"),
            "stderr": doc.get("stderr"),
            "exitCode": doc.get("exitCode"),
            "error": doc.get("error"),
            "createdAt": doc["createdAt"],
            "updatedAt": doc["updatedAt"],
        }

    @classmethod
    async def create_submission(cls, language: str, code: str) -> dict[str, Any]:
        now = utc_now()
        doc = {
            "language": language,
            "code": code,
            "status": SubmissionStatus.QUEUED.value,
            "stdout": None,
            "stderr": None,
            "exitCode": None,
            "error": None,
            "createdAt": now,
            "updatedAt": now,
        }
        result = await cls.submissions().insert_one(doc)
        doc["_id"] = result.inserted_id
        return doc

    @classmethod
    async def get_submission(cls, submission_id: str) -> Optional[dict[str, Any]]:
        if not ObjectId.is_valid(submission_id):
            return None
        return await cls.submissions().find_one({"_id": ObjectId(submission_id)})

    @classmethod
    async def list_submissions(cls, limit: int = 50) -> list[dict[str, Any]]:
        cursor = cls.submissions().find().sort("createdAt", -1).limit(limit)
        return await cursor.to_list(length=limit)

    @classmethod
    async def update_status(
        cls,
        submission_id: str,
        status: SubmissionStatus,
        error: Optional[str] = None,
    ) -> None:
        """Minimal terminal update used when a job cannot be enqueued."""
        update: dict[str, Any] = {"status": status.value, "updatedAt": utc_now()}
        if error is not None:
            update["error"] = error
        await cls.submissions().update_one(
            {"_id": ObjectId(submission_id)},
            {"$set": update},
        )

    @classmethod
    async def mark_stale_submissions_failed(
        cls, stale_after_sec: int, now: Optional[datetime] = None
    ) -> int:
        """Mark long-untouched QUEUED/RUNNING submissions FAILED.

        Safety net for terminal updates that could not be written when they
        were attempted — e.g. MongoDB down during the worker's dead-letter
        update or the API's enqueue-failure update. Without a sweep, such
        submissions would sit in QUEUED/RUNNING forever.

        The status/age filter is evaluated by Mongo at update time, so a
        submission that reached a terminal state in the meantime is never
        touched. If a worker is somehow still running a job beyond the
        staleness threshold (far past execution timeouts), its eventual
        terminal update simply overwrites this FAILED.

        Returns the number of submissions modified.
        """
        now = now or utc_now()
        cutoff = now - timedelta(seconds=stale_after_sec)
        result = await cls.submissions().update_many(
            {
                "status": {
                    "$in": [
                        SubmissionStatus.QUEUED.value,
                        SubmissionStatus.RUNNING.value,
                    ]
                },
                "updatedAt": {"$lt": cutoff},
            },
            {
                "$set": {
                    "status": SubmissionStatus.FAILED.value,
                    "updatedAt": now,
                    "error": (
                        f"Stale submission cleanup: no progress for over "
                        f"{stale_after_sec}s, marking FAILED (the job may "
                        f"have been lost during an outage). "
                        f"Please resubmit to run again."
                    ),
                }
            },
        )
        return result.modified_count
