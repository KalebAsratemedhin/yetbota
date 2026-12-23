"""Similar-post graph in FalkorDB: (:Post {id})-[:SIMILAR {score}]->(:Post).

Uses redis.asyncio directly; the official falkordb client opens a blocking
connection in its constructor. Nothing here connects until the first query.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any
from uuid import UUID

import redis.asyncio as redis
from redis.exceptions import RedisError, ResponseError

from app.domain.ports import DependencyUnavailable
from app.domain.similarity import SimilarHit


class FalkorSimilarGraph:
    def __init__(self, url: str, graph: str) -> None:
        self._graph = graph
        self._db: redis.Redis | None = None
        if url.strip():
            try:
                self._db = redis.from_url(
                    url.strip(),
                    decode_responses=True,
                    socket_connect_timeout=3,
                    socket_timeout=5,
                    health_check_interval=30,
                    max_connections=4,
                )
            except ValueError:
                # The original error can quote the URL, which contains the password.
                raise ValueError(
                    "invalid FALKORDB_URL (expected redis://user:password@host:port)"
                ) from None

    @property
    def configured(self) -> bool:
        return self._db is not None

    async def close(self) -> None:
        if self._db is not None:
            await self._db.aclose()

    async def ping(self) -> None:
        await self._do("PING")

    async def is_loaded(self) -> bool:
        """False when the graph is new or was wiped (free tier has no persistence)."""
        reply = await self._query("MATCH (m:Meta {key:'similar'}) RETURN m.key")
        return bool(reply[1])

    async def prepare(self) -> None:
        try:
            await self._query("CREATE INDEX FOR (p:Post) ON (p.id)")
        except ResponseError:
            pass  # already indexed

    async def mark_loaded(self) -> None:
        await self._query("MERGE (:Meta {key:'similar'})")

    async def replace_edges(self, post_id: UUID, hits: Sequence[SimilarHit]) -> None:
        """Replace the post's outbound edges."""
        frm = f"'{UUID(str(post_id))}'"
        await self._query(f"MATCH (:Post {{id: {frm}}})-[s:SIMILAR]->() DELETE s")
        if not hits:
            return
        # Only UUIDs and floats are interpolated, so there is nothing to escape.
        rows = ",".join(f"{{id:'{UUID(str(h.post_id))}',score:{float(h.score)!r}}}" for h in hits)
        await self._query(
            f"MERGE (a:Post {{id: {frm}}}) WITH a UNWIND [{rows}] AS r "
            "MERGE (b:Post {id: r.id}) MERGE (a)-[s:SIMILAR]->(b) SET s.score = r.score"
        )

    async def _query(self, cypher: str) -> Any:
        return await self._do("GRAPH.QUERY", self._graph, cypher)

    async def _do(self, *args: str) -> Any:
        if self._db is None:
            raise DependencyUnavailable("falkordb is not configured")
        try:
            return await self._db.execute_command(*args)
        except ResponseError:
            raise  # healthy server rejected this query
        except (RedisError, OSError, TimeoutError) as exc:
            raise DependencyUnavailable(f"falkordb: {type(exc).__name__}") from exc
