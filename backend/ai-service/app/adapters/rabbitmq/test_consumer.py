import json

import pytest

from app.adapters.rabbitmq import consumer
from app.adapters.rabbitmq.consumer import (
    ATTEMPT_HEADER,
    MAX_ATTEMPTS,
    QUEUE_CONTENT_DEAD,
    QUEUE_CONTENT_RETRY,
    _on_message,
    safe_amqp_host,
)
from app.domain.ports import DependencyUnavailable
from app.services.ingest import InvalidEventError


class FakeMessage:
    def __init__(self, payload, attempt=None):
        self.body = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
        self.headers = {ATTEMPT_HEADER: attempt} if attempt else {}
        self.content_type = "application/json"
        self.acked = False
        self.nacked = None

    async def ack(self):
        self.acked = True

    async def nack(self, requeue=False):
        self.nacked = requeue


class FakeExchange:
    def __init__(self, fail=False):
        self.published = []
        self.fail = fail

    async def publish(self, message, routing_key):
        if self.fail:
            raise ConnectionError("broker gone")
        self.published.append((routing_key, message.headers))


POST_EVENT = {"event": "post.created", "post_id": "709b559f-b4ac-46e4-8011-2ede813067f4"}


async def ok_handler(event, payload):
    return True


async def infra_failure(event, payload):
    # e.g. the asyncpg `sslmode` TypeError — must be retried, not dropped.
    raise TypeError("connect() got an unexpected keyword argument 'sslmode'")


async def invalid_payload(event, payload):
    raise InvalidEventError("missing or invalid post_id")


@pytest.mark.asyncio
async def test_success_acks_without_reroute():
    msg, ex = FakeMessage(POST_EVENT), FakeExchange()
    await _on_message(msg, ok_handler, ex)
    assert msg.acked and ex.published == []


@pytest.mark.asyncio
async def test_infra_error_goes_to_retry_queue_with_next_attempt():
    msg, ex = FakeMessage(POST_EVENT), FakeExchange()
    await _on_message(msg, infra_failure, ex)
    assert msg.acked
    assert ex.published[0][0] == QUEUE_CONTENT_RETRY
    assert ex.published[0][1][ATTEMPT_HEADER] == 2
    assert "sslmode" in ex.published[0][1]["x-last-error"]


@pytest.mark.asyncio
async def test_last_attempt_goes_to_dead_letter_queue():
    msg, ex = FakeMessage(POST_EVENT, attempt=MAX_ATTEMPTS), FakeExchange()
    await _on_message(msg, infra_failure, ex)
    assert msg.acked
    assert ex.published[0][0] == QUEUE_CONTENT_DEAD


@pytest.mark.asyncio
async def test_dependency_outage_never_uses_up_attempts():
    async def index_down(event, payload):
        raise DependencyUnavailable("weaviate is not connected")

    msg, ex = FakeMessage(POST_EVENT, attempt=MAX_ATTEMPTS), FakeExchange()
    await _on_message(msg, index_down, ex)
    assert msg.acked
    assert ex.published[0][0] == QUEUE_CONTENT_RETRY
    assert ex.published[0][1][ATTEMPT_HEADER] == MAX_ATTEMPTS


@pytest.mark.asyncio
async def test_invalid_payload_is_dropped_not_retried():
    msg, ex = FakeMessage(POST_EVENT), FakeExchange()
    await _on_message(msg, invalid_payload, ex)
    assert msg.acked and ex.published == []

    bad_json = FakeMessage(b"{not json")
    await _on_message(bad_json, ok_handler, ex)
    assert bad_json.acked and ex.published == []


@pytest.mark.asyncio
async def test_failed_handoff_requeues_instead_of_losing():
    msg, ex = FakeMessage(POST_EVENT), FakeExchange(fail=True)
    await _on_message(msg, infra_failure, ex)
    assert not msg.acked and msg.nacked is True


def test_safe_amqp_host_strips_credentials():
    assert safe_amqp_host("amqps://user:secret@rabbit.example.com/vhost") == "rabbit.example.com"
    assert safe_amqp_host("amqp://u:p@localhost:5672/") == "localhost:5672"
    assert "secret" not in consumer.safe_amqp_host("amqps://user:secret@h/")
