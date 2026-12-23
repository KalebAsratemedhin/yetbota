"""Full-text search over posts: chat retrieval while the vector index is down."""

from __future__ import annotations

from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.domain.chat import ContentHit

# plainto_tsquery ANDs every word, which a natural question rarely satisfies;
# match any word and let ts_rank order the results.
_SEARCH = text(
    """
    WITH q AS (
        SELECT replace(plainto_tsquery('english', :query)::text, '&', '|')::tsquery AS tsq
    )
    SELECT p.id, p.title, p.caption, ts_rank(p.search_vector, q.tsq) AS rank
    FROM posts p, q
    WHERE p.search_vector @@ q.tsq
    ORDER BY rank DESC, p.id
    LIMIT :limit
    """
)


class PostgresKeywordSearch:
    def __init__(self, sessions: async_sessionmaker[AsyncSession]) -> None:
        self._sessions = sessions

    async def search_text(self, query: str, *, top_k: int) -> list[ContentHit]:
        async with self._sessions() as session:
            rows = (
                await session.execute(_SEARCH, {"query": query, "limit": top_k})
            ).mappings().all()
        return [
            ContentHit(
                kind="post",
                entity_id=UUID(str(r["id"])),
                score=float(r["rank"]),
                text="\n".join(p for p in (r["title"], r["caption"]) if p),
                title=r["title"] or "",
                post_id=UUID(str(r["id"])),
            )
            for r in rows
        ]
