"""Keeps the FalkorDB similar-post graph in step with the vector index.

Ingest only writes to Weaviate, leaving `edges_synced=false` on the post. This loop
writes the edges and sets the flag, so a FalkorDB outage delays edges but never
fails ingest. If the graph comes back empty it is rebuilt from the stored vectors,
with no new embedding calls.
"""

from __future__ import annotations

import asyncio
import logging
from uuid import UUID

from app.domain.ports import DependencyUnavailable, IndexedPost, SimilarGraph, VectorIndex

logger = logging.getLogger(__name__)

INTERVAL_S = 60.0
BATCH = 50


class SimilarGraphSync:
    def __init__(
        self,
        index: VectorIndex,
        graph: SimilarGraph,
        *,
        top_k: int = 10,
        min_score: float = 0.55,
    ) -> None:
        self._index = index
        self._graph = graph
        self._top_k = top_k
        self._min_score = min_score
        self._wake = asyncio.Event()

    def nudge(self) -> None:
        self._wake.set()

    async def run(self, stop: asyncio.Event) -> None:
        if not self._graph.configured:
            logger.warning("similar_graph_sync_disabled detail=FALKORDB_URL empty")
            return
        healthy = True
        while not stop.is_set():
            self._wake.clear()
            try:
                await self.sync()
                if not healthy:
                    logger.info("similar_graph_sync_recovered")
                healthy = True
            except DependencyUnavailable as exc:
                if healthy:
                    logger.warning("similar_graph_sync_paused error=%s", exc)
                healthy = False
            except Exception:
                logger.exception("similar_graph_sync_failed")
                healthy = False
            try:
                await asyncio.wait_for(self._wake.wait(), INTERVAL_S)
            except TimeoutError:
                pass

    async def sync(self) -> None:
        self._index.require_available()
        if not await self._graph.is_loaded():
            await self._rebuild()
        while posts := await self._index.posts_needing_edges(BATCH):
            synced = 0
            for post in posts:
                synced += await self._sync_post(post)
            if synced == 0 or len(posts) < BATCH:
                return  # leave failures for the next pass

    async def _rebuild(self) -> None:
        await self._graph.prepare()
        cursor: UUID | None = None
        total = 0
        while True:
            posts, cursor = await self._index.scan_posts(cursor, BATCH)
            for post in posts:
                total += await self._sync_post(post)
            if cursor is None:
                break
        await self._graph.mark_loaded()
        logger.info("similar_graph_rebuilt posts=%s", total)

    async def _sync_post(self, post: IndexedPost) -> bool:
        try:
            hits = await self._index.similar_posts(
                post.embedding, post.post_id, top_k=self._top_k, min_score=self._min_score
            )
            await self._graph.replace_edges(post.post_id, hits)
            await self._index.mark_synced(post)
        except DependencyUnavailable:
            raise
        except Exception:
            # One bad post must not block the rest.
            logger.exception("similar_edges_failed post_id=%s", post.post_id)
            return False
        logger.info("similar_edges_replaced post_id=%s count=%s", post.post_id, len(hits))
        return True
