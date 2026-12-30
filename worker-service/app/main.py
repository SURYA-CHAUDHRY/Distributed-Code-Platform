import asyncio
import json
import logging

import aio_pika
from pydantic import ValidationError

from app.config import settings
from app.database import Database
from app.executor import DockerExecutor
from app.queue_topology import (
    declare_topology,
    next_retry_headers,
    retry_count,
    should_retry,
)
from app.redis_pub import RedisPublisher
from app.schemas import QueueJobMessage, SubmissionStatus

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)


async def process_job(job: QueueJobMessage) -> None:
    submission_id = job.submissionId
    logger.info("Processing job submissionId=%s", submission_id)

    await Database.update_status(submission_id, SubmissionStatus.RUNNING)
    await RedisPublisher.publish_status(submission_id, SubmissionStatus.RUNNING)

    executor = DockerExecutor()
    result = await asyncio.to_thread(executor.run, job.language, job.code)

    if result.timed_out:
        status = SubmissionStatus.TIMEOUT
    elif result.error:
        status = SubmissionStatus.FAILED
    elif result.exit_code == 0:
        status = SubmissionStatus.COMPLETED
    else:
        status = SubmissionStatus.FAILED

    await Database.update_status(
        submission_id,
        status,
        stdout=result.stdout or None,
        stderr=result.stderr or None,
        exit_code=result.exit_code,
        error=result.error,
    )
    await RedisPublisher.publish_status(
        submission_id,
        status,
        stdout=result.stdout or None,
        stderr=result.stderr or None,
        exit_code=result.exit_code,
        error=result.error,
    )
    logger.info("Finished job submissionId=%s status=%s", submission_id, status.value)


async def _mark_failed_best_effort(submission_id: str | None, error: str) -> None:
    """Terminal update for dead-lettered jobs so they never stay QUEUED."""
    if not submission_id:
        return
    try:
        await Database.update_status(
            submission_id, SubmissionStatus.FAILED, error=error
        )
        await RedisPublisher.publish_status(
            submission_id, SubmissionStatus.FAILED, error=error
        )
    except Exception:
        logger.exception(
            "Failed to mark dead-lettered submission FAILED submissionId=%s",
            submission_id,
        )


async def _dead_letter(message, submission_id: str | None, reason: str) -> None:
    """Reject without requeue: the DLX routes this to the DLQ."""
    logger.error(
        "Dead-lettering message submissionId=%s reason=%s",
        submission_id,
        reason,
    )
    await _mark_failed_best_effort(submission_id, reason)
    await message.reject(requeue=False)


async def _republish_for_retry(channel, message, headers: dict) -> None:
    retry_message = aio_pika.Message(
        body=message.body,
        delivery_mode=aio_pika.DeliveryMode.PERSISTENT,
        headers=next_retry_headers(headers),
        content_type=message.content_type,
    )
    await channel.default_exchange.publish(
        retry_message, routing_key=settings.queue_name
    )


async def consume() -> None:
    connection = await aio_pika.connect_robust(settings.rabbitmq_url)
    channel = await connection.channel()
    await channel.set_qos(prefetch_count=1)
    queue = await declare_topology(channel)

    logger.info(
        "Worker listening on queue=%s dlq=%s max_retries=%s",
        settings.queue_name,
        settings.dlq_name,
        settings.max_job_retries,
    )

    async with queue.iterator() as queue_iter:
        async for message in queue_iter:
            headers = dict(message.headers or {})
            attempts = retry_count(headers)
            submission_id: str | None = None
            try:
                payload = json.loads(message.body.decode())
                job = QueueJobMessage(**payload)
                submission_id = job.submissionId
                await process_job(job)
                await message.ack()
            except (json.JSONDecodeError, UnicodeDecodeError, ValidationError) as exc:
                # Poison message: retrying cannot fix malformed payloads.
                await _dead_letter(
                    message, submission_id, f"Invalid job message: {exc}"
                )
            except Exception as exc:
                logger.exception(
                    "Failed to process message submissionId=%s attempt=%s/%s",
                    submission_id,
                    attempts,
                    settings.max_job_retries,
                )
                if should_retry(headers):
                    # Republish a copy with x-retry-count+1, then ack the
                    # original so it is not redelivered in a tight loop
                    # beyond the retry budget.
                    try:
                        await _republish_for_retry(channel, message, headers)
                        await message.ack()
                        logger.warning(
                            "Requeued submissionId=%s for retry %s/%s",
                            submission_id,
                            attempts + 1,
                            settings.max_job_retries,
                        )
                    except Exception:
                        logger.exception("Failed to republish for retry")
                        await _dead_letter(
                            message,
                            submission_id,
                            f"Job failed and retry publish failed: {exc}",
                        )
                else:
                    await _dead_letter(
                        message,
                        submission_id,
                        f"Job failed after {attempts + 1} attempts: {exc}",
                    )


async def main() -> None:
    await Database.connect()
    await RedisPublisher.connect()
    try:
        await consume()
    finally:
        await RedisPublisher.disconnect()
        await Database.disconnect()


if __name__ == "__main__":
    asyncio.run(main())
