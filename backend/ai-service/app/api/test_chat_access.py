"""Chat access rules over HTTP. With TEST_DATABASE_URL (throwaway, migrated with
`alembic upgrade head`) the same rules also run against the Postgres counters."""

import os
from datetime import UTC, datetime
from uuid import uuid4

import httpx
import pytest
from fastapi import FastAPI

from app.adapters.postgres.chat_usage import PostgresChatUsage
from app.adapters.postgres.session import create_engine, create_session_factory
from app.api.routes import chat
from app.config import Settings
from app.domain.ports import DependencyUnavailable
from app.services.chat_quota import ChatQuota, Reservation

DB_URL = os.getenv("TEST_DATABASE_URL", "")
USER = uuid4()


class MemoryUsage:
    def __init__(self):
        self.counts = {}

    async def take(self, limits):
        for lim in limits:
            if self.counts.get(lim.key, 0) >= lim.max:
                return Reservation(refused=lim, retry_after_s=60)
        for lim in limits:
            self.counts[lim.key] = self.counts.get(lim.key, 0) + 1
        now = datetime.now(UTC)
        return Reservation(
            taken=[(lim.key, now) for lim in limits],
            remaining=min(lim.max - self.counts[lim.key] for lim in limits),
        )

    async def give_back(self, reservation):
        for key, _ in reservation.taken:
            self.counts[key] -= 1


class FakeIdentity:
    down = False

    async def user_id(self, token):
        if self.down:
            raise DependencyUnavailable("down")
        return USER if token == "good" else None


class FakeChat:
    fail = False

    async def chat(self, message, *, history=None):
        if self.fail:
            raise RuntimeError("llm down")
        return {"reply": "hi", "model": "m", "sources": []}


@pytest.fixture(params=["memory", "postgres"])
async def api(request):
    engine = None
    if request.param == "postgres":
        if not DB_URL:
            pytest.skip("TEST_DATABASE_URL not set")
        engine = create_engine(Settings(database_url=DB_URL))
        store = PostgresChatUsage(create_session_factory(engine))
    else:
        store = MemoryUsage()
    app = FastAPI()
    app.include_router(chat.router)
    app.state.chat = FakeChat()
    app.state.identity = FakeIdentity()
    app.state.service_token = "svc"
    app.state.chat_quota = ChatQuota(
        store, hash_key=uuid4().hex, visitor_messages=3, ip_messages_per_day=5,
        user_messages=4, user_window_s=86_400,
    )
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://t") as client:
        client.app = app
        yield client
    if engine is not None:
        await engine.dispose()


def visitor(ip="1.2.3.4", vid=None):
    return {"x-service-token": "svc", "x-visitor-id": str(vid or uuid4()), "x-client-ip": ip}


async def send(api, headers):
    return await api.post("/chat", json={"message": "hello"}, headers=headers)


@pytest.mark.asyncio
async def test_visitor_gets_three_then_must_sign_in(api):
    me = visitor()
    left = [(await send(api, me)).json()["free_messages_left"] for _ in range(3)]
    assert left == [2, 1, 0]
    res = await send(api, me)
    assert (res.status_code, res.json()["error"]["code"]) == (403, "LOGIN_REQUIRED")


@pytest.mark.asyncio
async def test_clearing_cookies_is_bounded_by_ip(api):
    codes = [(await send(api, visitor())).status_code for _ in range(6)]
    assert codes == [200] * 5 + [403]
    assert (await send(api, visitor(ip="9.9.9.9"))).status_code == 200


@pytest.mark.asyncio
async def test_failed_reply_is_not_counted(api):
    me = visitor()
    api.app.state.chat.fail = True
    assert (await send(api, me)).status_code == 502
    api.app.state.chat.fail = False
    assert (await send(api, me)).json()["free_messages_left"] == 2


@pytest.mark.asyncio
async def test_signed_in_user_is_rate_limited(api):
    global USER
    USER = uuid4()
    auth = {"authorization": "Bearer good"}
    for _ in range(4):
        res = await send(api, auth)
        assert res.status_code == 200 and res.json()["free_messages_left"] is None
    res = await send(api, auth)
    assert res.status_code == 429 and int(res.headers["retry-after"]) > 0


@pytest.mark.asyncio
async def test_untrusted_callers_are_refused(api):
    no_service_token = visitor() | {"x-service-token": "guess"}
    for headers in ({}, no_service_token, {"authorization": "Bearer bad"},
                    {"authorization": "anything"}, visitor() | {"authorization": "Bearer bad"}):
        assert (await send(api, headers)).status_code == 401
    api.app.state.identity.down = True
    assert (await send(api, {"authorization": "Bearer good"})).status_code == 503


def test_ipv6_neighbours_share_a_bucket():
    q = ChatQuota(MemoryUsage(), hash_key="k")
    assert q._ip_key("2001:db8::1") == q._ip_key("2001:db8::ffff")
    assert q._ip_key("1.2.3.4") != q._ip_key("1.2.3.5")
