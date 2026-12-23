"""Who may send a chat message, and how many.

- Signed-in users: an allowance per account that renews every window.
- Public visitors: a few free messages, then they must sign in. The visitor id is a
  cookie, which anyone can clear, so a daily cap per IP bounds repeat visitors. The
  cap is generous because phones on one mobile network often share an IP.
"""

from __future__ import annotations

import hashlib
import hmac
import ipaddress
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Protocol
from uuid import UUID

DAY_S = 86_400
# Long enough that free messages effectively never renew.
VISITOR_WINDOW_S = 365 * DAY_S


@dataclass(frozen=True)
class Limit:
    key: str
    max: int
    window_s: int


@dataclass(frozen=True)
class Reservation:
    taken: list[tuple[str, datetime]] = field(default_factory=list)
    remaining: int = 0
    refused: Limit | None = None
    retry_after_s: int = 0


class UsageStore(Protocol):
    async def take(self, limits: Sequence[Limit]) -> Reservation: ...

    async def give_back(self, reservation: Reservation) -> None: ...


class LoginRequired(Exception):
    """A public visitor has used up the free messages."""


class RateLimited(Exception):
    def __init__(self, retry_after_s: int) -> None:
        super().__init__("too many messages")
        self.retry_after_s = retry_after_s


class ChatQuota:
    def __init__(
        self,
        store: UsageStore,
        *,
        hash_key: str,
        visitor_messages: int = 3,
        ip_messages_per_day: int = 30,
        user_messages: int = 20,
        user_window_s: int = 600,
    ) -> None:
        self._store = store
        self._hash_key = hash_key.encode()
        self._visitor_messages = visitor_messages
        self._ip_per_day = ip_messages_per_day
        self._user_messages = user_messages
        self._user_window_s = user_window_s

    async def take_for_user(self, user_id: UUID) -> Reservation:
        res = await self._store.take(
            [Limit(f"user:{user_id}", self._user_messages, self._user_window_s)]
        )
        if res.refused is not None:
            raise RateLimited(res.retry_after_s)
        return res

    async def take_for_visitor(self, visitor_id: UUID, ip: str) -> Reservation:
        res = await self._store.take(
            [
                Limit(f"ip:{self._ip_key(ip)}", self._ip_per_day, DAY_S),
                Limit(f"visitor:{visitor_id}", self._visitor_messages, VISITOR_WINDOW_S),
            ]
        )
        if res.refused is not None:
            raise LoginRequired
        return res

    async def give_back(self, reservation: Reservation) -> None:
        await self._store.give_back(reservation)

    def _ip_key(self, ip: str) -> str:
        """Keyed hash, so raw addresses are never stored."""
        try:
            addr = ipaddress.ip_address(ip.strip())
        except ValueError:
            network = "unknown"
        else:
            # One IPv6 customer controls a whole /64.
            prefix = 64 if addr.version == 6 else 32
            network = str(ipaddress.ip_network((addr, prefix), strict=False))
        return hmac.new(self._hash_key, network.encode(), hashlib.sha256).hexdigest()[:32]
