"""Fixed-window message counters in Postgres (survive restarts, shared by instances)."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import UTC, datetime, timedelta

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.services.chat_quota import Limit, Reservation

# Atomic: returns no row once the limit is reached, even under concurrent requests.
_TAKE = text(
    """
    INSERT INTO chat_usage AS u (key, window_start, count, expires_at)
    VALUES (:key, :start, 1, :expires)
    ON CONFLICT (key, window_start) DO UPDATE SET count = u.count + 1
    WHERE u.count < :max
    RETURNING count
    """
)
_GIVE_BACK = text(
    "UPDATE chat_usage SET count = count - 1 "
    "WHERE key = :key AND window_start = :start AND count > 0"
)


def _window_start(limit: Limit, now: datetime) -> datetime:
    epoch = int(now.timestamp())
    return datetime.fromtimestamp(epoch - epoch % limit.window_s, UTC)


class PostgresChatUsage:
    def __init__(self, sessions: async_sessionmaker[AsyncSession]) -> None:
        self._sessions = sessions

    async def take(self, limits: Sequence[Limit]) -> Reservation:
        """Count one message against every limit, or against none if any is used up."""
        now = datetime.now(UTC)
        taken: list[tuple[str, datetime]] = []
        remaining: list[int] = []
        async with self._sessions() as session:
            for limit in limits:
                start = _window_start(limit, now)
                end = start + timedelta(seconds=limit.window_s)
                count = (
                    await session.execute(
                        _TAKE,
                        {"key": limit.key, "start": start, "expires": end, "max": limit.max},
                    )
                ).scalar()
                if count is None:
                    await session.rollback()
                    retry = max(1, int((end - now).total_seconds()))
                    return Reservation(refused=limit, retry_after_s=retry)
                taken.append((limit.key, start))
                remaining.append(limit.max - count)
            await session.commit()
        return Reservation(taken=taken, remaining=min(remaining))

    async def give_back(self, reservation: Reservation) -> None:
        async with self._sessions() as session:
            for key, start in reservation.taken:
                await session.execute(_GIVE_BACK, {"key": key, "start": start})
            await session.commit()

    async def purge_expired(self) -> None:
        async with self._sessions() as session:
            await session.execute(text("DELETE FROM chat_usage WHERE expires_at < now()"))
            await session.commit()
