"""Scheduled cleanup of stale QUEUED/RUNNING submissions.

Why this exists: every path that finishes a submission writes a terminal
status exactly once, at the moment it happens — the API when enqueueing
fails (app/main.py) and the worker when a job dead-letters
(worker-service). Both are best-effort: if MongoDB is down at that moment,
the update raises, gets logged, and the submission stays QUEUED (or
RUNNING) forever — the frontend polls a badge that never changes.

This sweep closes that gap: periodically, any submission still
QUEUED/RUNNING and untouched for longer than
``stale_submission_after_sec`` is marked FAILED. If MongoDB is still down
when a sweep runs, the sweep itself fails, gets logged, and simply retries
on the next interval — so submissions recover on their own once MongoDB is
back, with no manual intervention.
"""

import asyncio
import logging
from typing import Optional

from app.config import settings
from app.database import Database

logger = logging.getLogger(__name__)


async def cleanup_stale_submissions_once(
    stale_after_sec: Optional[int] = None,
) -> int:
    """Run one sweep. Returns how many submissions were marked FAILED."""
    threshold = (
        settings.stale_submission_after_sec
        if stale_after_sec is None
        else stale_after_sec
    )
    count = await Database.mark_stale_submissions_failed(threshold)
    if count:
        logger.warning(
            "Stale cleanup marked %d submission(s) FAILED (untouched > %ss)",
            count,
            threshold,
        )
    return count


async def stale_cleanup_loop() -> None:
    """Sweep immediately, then every stale_cleanup_interval_sec.

    A failed sweep (e.g. MongoDB still down) is logged and retried on the
    next sweep; this retry loop is what makes the cleanup a safety net
    rather than another one-shot best-effort update. An interval of 0 (or
    less) disables the sweep.
    """
    interval = settings.stale_cleanup_interval_sec
    if interval <= 0:
        logger.info("Stale submission cleanup disabled (interval=%ss)", interval)
        return
    while True:
        try:
            await cleanup_stale_submissions_once()
        except Exception:
            logger.exception(
                "Stale submission cleanup sweep failed; retrying next sweep"
            )
        await asyncio.sleep(interval)
