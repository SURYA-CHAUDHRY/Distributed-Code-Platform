"""Queue topology shared by publisher (API) and consumer (worker).

Main queue dead-letters to `code_jobs.dlq` via the `code_jobs.dlx`
direct exchange. The worker additionally republishes a failed job to
the main queue with an incremented `x-retry-count` header, up to
`max_job_retries` times; after that it rejects without requeue, which
routes the message to the DLQ, and marks the submission FAILED so it
never sits in QUEUED forever.

NOTE: adding queue `arguments` to an already-declared queue makes
RabbitMQ reject the new declaration (PRECONDITION_FAILED). On first
deploy of this topology the old `code_jobs` queue must be deleted once
(e.g. `rabbitmqctl delete_queue code_jobs`) so it is recreated with
the dead-letter arguments. Publishing is durable/persistent, so do
this with the stack stopped or accept losing queued jobs.
"""

import logging

import aio_pika
from aio_pika.abc import AbstractChannel

from app.config import settings

logger = logging.getLogger(__name__)

RETRY_HEADER = "x-retry-count"


def retry_count(headers: dict | None) -> int:
    try:
        return max(0, int((headers or {}).get(RETRY_HEADER, 0)))
    except (TypeError, ValueError):
        return 0


def should_retry(headers: dict | None, max_retries: int | None = None) -> bool:
    limit = settings.max_job_retries if max_retries is None else max_retries
    return retry_count(headers) < limit


def next_retry_headers(headers: dict | None) -> dict:
    return {**(headers or {}), RETRY_HEADER: retry_count(headers) + 1}


async def declare_topology(channel: AbstractChannel):
    dlx = await channel.declare_exchange(
        settings.dlx_name,
        aio_pika.ExchangeType.DIRECT,
        durable=True,
    )
    dlq = await channel.declare_queue(settings.dlq_name, durable=True)
    await dlq.bind(dlx, routing_key=settings.dlq_name)
    main_queue = await channel.declare_queue(
        settings.queue_name,
        durable=True,
        arguments={
            "x-dead-letter-exchange": settings.dlx_name,
            "x-dead-letter-routing-key": settings.dlq_name,
        },
    )
    logger.info(
        "Declared queue topology queue=%s dlx=%s dlq=%s max_retries=%s",
        settings.queue_name,
        settings.dlx_name,
        settings.dlq_name,
        settings.max_job_retries,
    )
    return main_queue
