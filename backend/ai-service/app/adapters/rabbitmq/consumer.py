"""RabbitMQ consumer for content *.created → typed ingest.

Failure handling:
- Malformed payloads (bad JSON, missing/invalid ids) are logged and dropped.
- DependencyUnavailable (vector index paused or unreachable) waits in the delay
  queue for as long as the outage lasts, without using up attempts.
- Any other failure (DB down, embedding API error, …) is retried: the message
  is re-published to a delay queue whose TTL dead-letters it back onto the main
  queue, so retries never block other messages.
- After MAX_ATTEMPTS the message is parked in a dead-letter queue for manual
  inspection / replay instead of looping forever.
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Awaitable, Callable
from typing import Any
from urllib.parse import urlsplit

import aio_pika
from aio_pika.abc import AbstractExchange, AbstractIncomingMessage

from app.config import Settings
from app.domain.ports import DependencyUnavailable
from app.services.ingest import InvalidEventError

logger = logging.getLogger(__name__)

EXCHANGE_EVENTS = "yetbota.events"
QUEUE_CONTENT_INGEST = "ai.content.ingest"
QUEUE_CONTENT_RETRY = "ai.content.ingest.retry"
QUEUE_CONTENT_DEAD = "ai.content.ingest.dead"

RETRY_DELAY_MS = 30_000
CONNECT_RETRY_MAX_S = 60.0
MAX_ATTEMPTS = 8  # ~4 minutes of retries at RETRY_DELAY_MS
ATTEMPT_HEADER = "x-attempt"

ROUTING_KEYS = (
    "post.created",
    "post.updated",
    "comment.created",
    "question.created",
    "question.updated",
    "answer.created",
    "answer.updated",
)

EventHandler = Callable[[str, dict[str, Any]], Awaitable[bool]]


def safe_amqp_host(url: str) -> str:
    """Host:port only, so credentials never reach logs."""
    try:
        parts = urlsplit(url)
        return parts.hostname + (f":{parts.port}" if parts.port else "") if parts.hostname else "?"
    except ValueError:
        return "?"


def _attempt(message: AbstractIncomingMessage) -> int:
    raw = (message.headers or {}).get(ATTEMPT_HEADER, 1)
    try:
        return max(1, int(raw))  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return 1


async def _reroute(
    default_exchange: AbstractExchange,
    message: AbstractIncomingMessage,
    queue: str,
    attempt: int,
    error: str,
) -> None:
    headers = dict(message.headers or {})
    headers[ATTEMPT_HEADER] = attempt
    headers["x-last-error"] = error[:500]
    await default_exchange.publish(
        aio_pika.Message(
            body=message.body,
            content_type=message.content_type,
            delivery_mode=aio_pika.DeliveryMode.PERSISTENT,
            headers=headers,
        ),
        routing_key=queue,
    )


async def _on_message(
    message: AbstractIncomingMessage,
    handle: EventHandler,
    default_exchange: AbstractExchange,
) -> None:
    attempt = _attempt(message)
    try:
        payload = json.loads(message.body.decode("utf-8"))
        if not isinstance(payload, dict):
            raise InvalidEventError("payload is not an object")
    except (UnicodeDecodeError, json.JSONDecodeError, InvalidEventError):
        logger.exception("invalid_content_event_payload body=%r", message.body[:500])
        await message.ack()
        return

    event = str(payload.get("event") or "")
    logger.info(
        "event_received event=%s attempt=%s payload=%s", event, attempt, payload
    )
    if event not in ROUTING_KEYS:
        logger.warning("ignored_event type=%s", event)
        await message.ack()
        return

    try:
        await handle(event, payload)
    except InvalidEventError:
        logger.exception("invalid_content_event event=%s payload=%s", event, payload)
        await message.ack()
        return
    except Exception as exc:
        error = f"{type(exc).__name__}: {exc}"
        try:
            if isinstance(exc, DependencyUnavailable):
                logger.warning(
                    "ingest_waiting_for_dependency event=%s retry_in_s=%s reason=%s",
                    event, RETRY_DELAY_MS // 1000, exc,
                )
                await _reroute(
                    default_exchange, message, QUEUE_CONTENT_RETRY, attempt, error
                )
            elif attempt >= MAX_ATTEMPTS:
                logger.exception(
                    "ingest_dead_lettered event=%s attempt=%s payload=%s",
                    event, attempt, payload,
                )
                await _reroute(default_exchange, message, QUEUE_CONTENT_DEAD, attempt, error)
            else:
                logger.exception(
                    "ingest_failed_will_retry event=%s attempt=%s/%s retry_in_s=%s payload=%s",
                    event, attempt, MAX_ATTEMPTS, RETRY_DELAY_MS // 1000, payload,
                )
                await _reroute(
                    default_exchange, message, QUEUE_CONTENT_RETRY, attempt + 1, error
                )
        except Exception:
            # Could not hand off: put it back on the queue rather than lose it.
            logger.exception("ingest_retry_handoff_failed event=%s", event)
            await message.nack(requeue=True)
            return
        await message.ack()
        return

    await message.ack()


async def run_consumer(
    settings: Settings,
    stop: asyncio.Event,
    handle: EventHandler,
) -> None:
    """Consume until stop is set, retrying if RabbitMQ is down at startup.

    Once connected, aio_pika's robust connection handles later disconnects.
    """
    delay = 2.0
    while not stop.is_set():
        try:
            await _consume(settings, stop, handle)
            return
        except Exception as exc:
            logger.warning(
                "rabbitmq_connect_failed host=%s retry_in_s=%.0f error=%s",
                safe_amqp_host(settings.rabbitmq_url), delay, type(exc).__name__,
            )
        try:
            await asyncio.wait_for(stop.wait(), delay)
        except TimeoutError:
            pass
        delay = min(delay * 2, CONNECT_RETRY_MAX_S)


async def _consume(
    settings: Settings,
    stop: asyncio.Event,
    handle: EventHandler,
) -> None:
    """Declare topology and consume until stop is set."""
    connection = await aio_pika.connect_robust(settings.rabbitmq_url)
    async with connection:
        channel = await connection.channel()
        await channel.set_qos(prefetch_count=2)
        exchange = await channel.declare_exchange(
            EXCHANGE_EVENTS, aio_pika.ExchangeType.TOPIC, durable=True
        )
        queue = await channel.declare_queue(QUEUE_CONTENT_INGEST, durable=True)
        for key in ROUTING_KEYS:
            await queue.bind(exchange, routing_key=key)
        # Delay queue: no consumers; expired messages dead-letter back to the main queue.
        await channel.declare_queue(
            QUEUE_CONTENT_RETRY,
            durable=True,
            arguments={
                "x-message-ttl": RETRY_DELAY_MS,
                "x-dead-letter-exchange": "",
                "x-dead-letter-routing-key": QUEUE_CONTENT_INGEST,
            },
        )
        await channel.declare_queue(QUEUE_CONTENT_DEAD, durable=True)
        logger.info(
            "rabbitmq_consumer_ready host=%s queue=%s routing_keys=%s",
            safe_amqp_host(settings.rabbitmq_url),
            QUEUE_CONTENT_INGEST,
            ",".join(ROUTING_KEYS),
        )

        async def handler(message: AbstractIncomingMessage) -> None:
            await _on_message(message, handle, channel.default_exchange)

        await queue.consume(handler)
        await stop.wait()
