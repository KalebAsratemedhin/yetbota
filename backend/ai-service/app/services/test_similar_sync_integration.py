"""Index + graph against real servers (throwaway ones: it writes test data).

TEST_WEAVIATE_URL=http://localhost:8085 TEST_FALKORDB_URL=redis://localhost:6380 \
    pytest app/services/test_similar_sync_integration.py
"""

import asyncio
import os
from uuid import uuid4

import pytest

from app.adapters.falkor.graph import FalkorSimilarGraph
from app.adapters.weaviate.index import WeaviateConfig, WeaviateContentIndex
from app.domain.content_doc import ContentDocument
from app.domain.ports import DependencyUnavailable
from app.services.similar_sync import SimilarGraphSync

WEAVIATE_URL = os.getenv("TEST_WEAVIATE_URL", "")
FALKORDB_URL = os.getenv("TEST_FALKORDB_URL", "")


def _doc(kind="post", **kw):
    eid = uuid4()
    return ContentDocument(kind=kind, entity_id=eid, author_id=uuid4(), text=f"{kind} text",
                           title="T", post_id=eid if kind == "post" else None, **kw)


@pytest.mark.asyncio
async def test_unreachable_servers_never_raise_at_startup():
    index = WeaviateContentIndex(WeaviateConfig("http://127.0.0.1:1", "", "X", 1))
    graph = FalkorSimilarGraph("redis://127.0.0.1:1", "x")
    stop = asyncio.Event()
    task = asyncio.create_task(index.run(stop))
    await asyncio.sleep(0.5)
    with pytest.raises(DependencyUnavailable):
        await index.search_content([1.0], top_k=1, min_score=0)
    with pytest.raises(DependencyUnavailable):
        await graph.is_loaded()
    stop.set()
    await asyncio.wait_for(task, 15)
    await graph.close()


@pytest.mark.skipif(not (WEAVIATE_URL and FALKORDB_URL), reason="TEST_* URLs not set")
@pytest.mark.asyncio
async def test_index_edges_and_rebuild():
    name = "Test" + uuid4().hex
    grpc_port = int(os.getenv("TEST_WEAVIATE_GRPC_PORT", "50051"))
    index = WeaviateContentIndex(WeaviateConfig(WEAVIATE_URL, "", name, grpc_port))
    graph = FalkorSimilarGraph(FALKORDB_URL, name)
    sync = SimilarGraphSync(index, graph, top_k=5, min_score=0.6)
    stop, connected = asyncio.Event(), asyncio.Event()
    task = asyncio.create_task(index.run(stop, connected.set))
    try:
        await asyncio.wait_for(connected.wait(), 20)

        async def edges():
            reply = await graph._query(
                "MATCH (a:Post)-[s:SIMILAR]->(b:Post) RETURN a.id, b.id, s.score"
            )
            return {(r[0], r[1]): round(float(r[2]), 3) for r in reply[1]}

        a, b, far = _doc(), _doc(), _doc()
        comment = _doc("comment", parent_id=a.entity_id)
        await index.upsert(a, [1.0, 0.0, 0.0], "m")
        await index.upsert(b, [0.8, 0.6, 0.0], "m")
        await index.upsert(far, [0.0, 0.0, 1.0], "m")
        await index.upsert(comment, [1.0, 0.0, 0.0], "m")
        await index.upsert(a, [1.0, 0.0, 0.0], "m")  # overwrite, not duplicate

        hits = await index.search_content([1.0, 0.0, 0.0], top_k=10, min_score=0.5)
        assert {h.entity_id for h in hits} == {a.entity_id, b.entity_id, comment.entity_id}
        scores = {h.entity_id: h.score for h in hits}
        assert scores[a.entity_id] == pytest.approx(1.0, abs=1e-4)
        assert scores[b.entity_id] == pytest.approx(0.8, abs=1e-4)
        got = next(h for h in hits if h.kind == "comment")
        assert (got.parent_id, got.post_id, got.text) == (a.entity_id, None, "comment text")

        pair = (str(a.entity_id), str(b.entity_id))
        expected = {pair: 0.8, pair[::-1]: 0.8}
        await sync.sync()
        assert await edges() == expected
        assert await index.posts_needing_edges(10) == []

        # Graph wiped (free-tier restart) → rebuilt from stored vectors.
        await graph._query("MATCH (n) DELETE n")
        await sync.sync()
        assert await edges() == expected

        # Re-indexed while its edges were being written → stays pending.
        await index.upsert(b, [0.8, 0.6, 0.0], "m")
        [stale] = await index.posts_needing_edges(10)
        await index.upsert(b, [0.0, 0.0, 1.0], "m")
        await index.mark_synced(stale)
        [pending] = await index.posts_needing_edges(10)
        assert pending.post_id == b.entity_id
        await sync.sync()
        assert (str(b.entity_id), str(far.entity_id)) in await edges()
        assert (pair[1], pair[0]) not in await edges()
    finally:
        if index._client is not None:
            await index._client.collections.delete(name)
        stop.set()
        await task
        await graph.close()
