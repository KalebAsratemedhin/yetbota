"""Verify access tokens with identity-service (the only authority on them)."""

from __future__ import annotations

from uuid import UUID

import httpx

from app.domain.ports import DependencyUnavailable


class IdentityClient:
    def __init__(self, base_url: str, *, timeout_s: float = 10.0) -> None:
        self._url = f"{base_url.rstrip('/')}/auth/introspect"
        self._timeout = timeout_s

    async def user_id(self, token: str) -> UUID | None:
        """The token's user, or None if the token is invalid, expired or revoked."""
        try:
            async with httpx.AsyncClient(timeout=self._timeout) as client:
                resp = await client.post(self._url, json={"token": token})
                resp.raise_for_status()
                data = resp.json()
            if not data.get("active"):
                return None
            return UUID(data["user_id"])
        except (httpx.HTTPError, ValueError, KeyError) as exc:
            raise DependencyUnavailable(f"identity-service: {type(exc).__name__}") from exc
