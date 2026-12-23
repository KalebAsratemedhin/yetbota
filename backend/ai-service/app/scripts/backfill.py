"""Re-publish content events so the consumer re-ingests existing content.

Ingest is idempotent (upserts), so re-sending already-ingested items is safe;
each item costs one embedding call. Uses DATABASE_URL and RABBITMQ_URL.

    python -m app.scripts.backfill --since 2026-11-01            # posts only
    python -m app.scripts.backfill --since 2026-11-01 --kinds all
    python -m app.scripts.backfill --kinds all --index-only      # rebuild the vector index
    python -m app.scripts.backfill --dry-run                     # count only
    python -m app.scripts.backfill --replay-dead                 # retry dead letters
"""

from __future__ import annotations

import argparse
import asyncio
import json
from datetime import UTC, date, datetime

import aio_pika
from sqlalchemy import text

from app.adapters.postgres.session import create_engine
from app.adapters.rabbitmq.consumer import (
    EXCHANGE_EVENTS,
    QUEUE_CONTENT_DEAD,
    QUEUE_CONTENT_INGEST,
    safe_amqp_host,
)
from app.config import get_settings

# kind -> (event, SQL selecting id [+ parent id], payload builder)
_KINDS = {
    "posts": (
        "post.created",
        "SELECT id FROM posts WHERE created_at >= :since ORDER BY created_at",
        lambda r: {"post_id": str(r[0])},
    ),
    "comments": (
        "comment.created",
        "SELECT id, post_id FROM post_comments WHERE created_at >= :since ORDER BY created_at",
        lambda r: {"comment_id": str(r[0]), "post_id": str(r[1])},
    ),
    "questions": (
        "question.created",
        "SELECT id, post_id FROM questions WHERE created_at >= :since ORDER BY created_at",
        lambda r: {"question_id": str(r[0]), **({"post_id": str(r[1])} if r[1] else {})},
    ),
    "answers": (
        "answer.created",
        "SELECT id, question_id FROM answers WHERE created_at >= :since ORDER BY created_at",
        lambda r: {"answer_id": str(r[0]), "question_id": str(r[1])},
    ),
}


async def backfill(
    since: datetime, kinds: list[str], dry_run: bool, index_only: bool = False
) -> None:
    settings = get_settings()
    engine = create_engine(settings)
    batches: list[tuple[str, list[dict]]] = []
    try:
        async with engine.connect() as conn:
            for kind in kinds:
                event, sql, build = _KINDS[kind]
                rows = (await conn.execute(text(sql), {"since": since})).all()
                batches.append((event, [build(r) for r in rows]))
                print(f"{kind}: {len(rows)} since {since.date()}")
    finally:
        await engine.dispose()

    if dry_run:
        print("dry run: nothing published")
        return

    connection = await aio_pika.connect_robust(settings.rabbitmq_url)
    async with connection:
        channel = await connection.channel(publisher_confirms=True)
        exchange = await channel.declare_exchange(
            EXCHANGE_EVENTS, aio_pika.ExchangeType.TOPIC, durable=True
        )
        sent = 0
        for event, payloads in batches:
            for p in payloads:
                body = {"event": event, "occurred_at": datetime.now(UTC).isoformat(), **p}
                if index_only:
                    body["index_only"] = True
                await exchange.publish(
                    aio_pika.Message(
                        json.dumps(body).encode(),
                        content_type="application/json",
                        delivery_mode=aio_pika.DeliveryMode.PERSISTENT,
                    ),
                    routing_key=event,
                )
                sent += 1
    print(f"published {sent} events to {safe_amqp_host(settings.rabbitmq_url)}")


async def replay_dead() -> None:
    """Move every dead-lettered message back to the ingest queue (attempts reset)."""
    settings = get_settings()
    connection = await aio_pika.connect_robust(settings.rabbitmq_url)
    async with connection:
        channel = await connection.channel(publisher_confirms=True)
        dead = await channel.declare_queue(QUEUE_CONTENT_DEAD, durable=True)
        moved = 0
        while (msg := await dead.get(no_ack=False, fail=False)) is not None:
            await channel.default_exchange.publish(
                aio_pika.Message(
                    msg.body,
                    content_type=msg.content_type,
                    delivery_mode=aio_pika.DeliveryMode.PERSISTENT,
                ),
                routing_key=QUEUE_CONTENT_INGEST,
            )
            await msg.ack()
            moved += 1
    print(f"replayed {moved} dead-lettered events")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    ap.add_argument("--since", type=date.fromisoformat, default=date(1970, 1, 1),
                    help="only content created on/after this date (YYYY-MM-DD)")
    ap.add_argument("--kinds", default="posts",
                    help="comma list of posts,comments,questions,answers, or 'all'")
    ap.add_argument("--dry-run", action="store_true", help="count, don't publish")
    ap.add_argument("--index-only", action="store_true",
                    help="re-embed only; skip place matching and its LLM calls")
    ap.add_argument("--replay-dead", action="store_true",
                    help="re-queue messages from the dead-letter queue instead")
    args = ap.parse_args()

    if args.replay_dead:
        asyncio.run(replay_dead())
        return
    kinds = list(_KINDS) if args.kinds == "all" else [k.strip() for k in args.kinds.split(",")]
    unknown = [k for k in kinds if k not in _KINDS]
    if unknown:
        ap.error(f"unknown kinds: {', '.join(unknown)}")
    since = datetime(args.since.year, args.since.month, args.since.day, tzinfo=UTC)
    asyncio.run(backfill(since, kinds, args.dry_run, args.index_only))


if __name__ == "__main__":
    main()
