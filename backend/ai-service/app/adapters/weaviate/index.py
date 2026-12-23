"""Weaviate vector index that tolerates the cluster being paused or unreachable.

`run()` owns the connection: it connects in the background, health-checks it and
reconnects. Calls never connect or wait for a reconnect; while there is no working
connection they raise DependencyUnavailable at once.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from typing import Any, TypeVar
from urllib.parse import urlsplit
from uuid import NAMESPACE_URL, UUID, uuid4, uuid5

import grpc
import httpx
import weaviate
from weaviate.classes.config import Configure, DataType, Property, VectorDistances
from weaviate.classes.data import DataObject
from weaviate.classes.init import AdditionalConfig, Auth, Timeout
from weaviate.classes.query import Filter, MetadataQuery
from weaviate.exceptions import (
    WeaviateBaseError,
    WeaviateInsertManyAllFailedError,
    WeaviateInvalidInputError,
)

from app.config import Settings
from app.domain.chat import ContentHit
from app.domain.content_doc import ContentDocument
from app.domain.ports import DependencyUnavailable, IndexedPost
from app.domain.similarity import SimilarHit

logger = logging.getLogger(__name__)

T = TypeVar("T")

CONNECT_TIMEOUT_S = 20.0
# Hard limit per call: the client library retries internally for up to a minute.
CALL_TIMEOUT_S = 6.0
HEALTH_INTERVAL_S = 60.0
BACKOFF_MIN_S = 2.0
BACKOFF_MAX_S = 60.0
FAILURES_BEFORE_RECONNECT = 2

_HIT_PROPS = ["kind", "entity_id", "parent_id", "post_id", "title", "text"]


def object_uuid(kind: str, entity_id: UUID) -> UUID:
    """Stable id, so re-ingesting an item overwrites it."""
    return uuid5(NAMESPACE_URL, f"yetbota:{kind}:{entity_id}")


@dataclass(frozen=True)
class WeaviateConfig:
    url: str
    api_key: str
    collection: str
    grpc_port: int = 50051  # self-hosted only; Weaviate Cloud derives its own

    @classmethod
    def from_settings(cls, s: Settings) -> WeaviateConfig:
        return cls(
            url=s.weaviate_url.strip(),
            api_key=s.weaviate_api_key.strip(),
            collection=s.weaviate_collection,
            grpc_port=s.weaviate_grpc_port,
        )


def _build_client(cfg: WeaviateConfig) -> weaviate.WeaviateAsyncClient:
    extra = AdditionalConfig(timeout=Timeout(init=10, query=5, insert=5))
    parts = urlsplit(cfg.url if "://" in cfg.url else f"https://{cfg.url}")
    host = parts.hostname or ""
    if parts.scheme == "https":
        return weaviate.use_async_with_weaviate_cloud(
            host, auth_credentials=Auth.api_key(cfg.api_key), additional_config=extra
        )
    return weaviate.use_async_with_custom(
        http_host=host,
        http_port=parts.port or 8080,
        http_secure=False,
        grpc_host=host,
        grpc_port=cfg.grpc_port,
        grpc_secure=False,
        auth_credentials=Auth.api_key(cfg.api_key) if cfg.api_key else None,
        additional_config=extra,
    )


class WeaviateContentIndex:
    def __init__(self, config: WeaviateConfig) -> None:
        self._config = config
        self._client: weaviate.WeaviateAsyncClient | None = None
        self._failures = 0
        self._wake = asyncio.Event()
        # Serializes post upserts with mark_synced (see there).
        self._post_lock = asyncio.Lock()

    @property
    def available(self) -> bool:
        return self._client is not None

    def require_available(self) -> None:
        if self._client is None:
            raise DependencyUnavailable("weaviate is not connected")

    # --- connection -----------------------------------------------------------

    async def run(
        self, stop: asyncio.Event, on_connect: Callable[[], None] | None = None
    ) -> None:
        if not self._config.url:
            logger.warning("weaviate_disabled detail=WEAVIATE_URL empty")
            return
        backoff = BACKOFF_MIN_S
        try:
            while not stop.is_set():
                if self._client is None:
                    try:
                        await self._connect()
                    except Exception as exc:
                        logger.warning(
                            "weaviate_connect_failed retry_in_s=%.0f error=%s: %s",
                            backoff, type(exc).__name__, _first_line(exc),
                        )
                        await _sleep(stop, backoff)
                        backoff = min(backoff * 2, BACKOFF_MAX_S)
                        continue
                    backoff = BACKOFF_MIN_S
                    if on_connect is not None:
                        on_connect()
                self._wake.clear()
                await _wait_any(stop, self._wake, HEALTH_INTERVAL_S)
                if self._client is not None and not stop.is_set():
                    try:
                        await self._call(self._is_ready)
                    except DependencyUnavailable:
                        await self._drop()
        finally:
            await self._drop()

    async def _connect(self) -> None:
        client = _build_client(self._config)
        try:
            async with asyncio.timeout(CONNECT_TIMEOUT_S):
                await client.connect()
                await self._ensure_collection(client)
        except BaseException:
            await _close_quietly(client)
            raise
        self._client, self._failures = client, 0
        logger.info("weaviate_connected collection=%s", self._config.collection)

    async def _ensure_collection(self, client: weaviate.WeaviateAsyncClient) -> None:
        if await client.collections.exists(self._config.collection):
            return

        def text(name: str) -> Property:
            # Stored for retrieval only: search is by vector.
            return Property(
                name=name, data_type=DataType.TEXT,
                index_filterable=False, index_searchable=False,
            )

        await client.collections.create(
            self._config.collection,
            vector_config=Configure.Vectors.self_provided(
                vector_index_config=Configure.VectorIndex.hnsw(
                    distance_metric=VectorDistances.COSINE
                )
            ),
            properties=[
                Property(name="kind", data_type=DataType.TEXT, index_searchable=False),
                Property(name="edges_synced", data_type=DataType.BOOL),
                *(text(n) for n in (
                    "entity_id", "parent_id", "post_id", "author_id",
                    "title", "text", "model", "revision",
                )),
            ],
        )
        logger.info("weaviate_collection_created name=%s", self._config.collection)

    async def _is_ready(self, _: Any) -> None:
        assert self._client is not None
        if not await self._client.is_ready():
            raise ConnectionError("weaviate not ready")

    async def _drop(self) -> None:
        client, self._client = self._client, None
        if client is not None:
            await _close_quietly(client)

    async def _call(self, op: Callable[[Any], Awaitable[T]]) -> T:
        client = self._client
        if client is None:
            raise DependencyUnavailable("weaviate is not connected")
        try:
            async with asyncio.timeout(CALL_TIMEOUT_S):
                result = await op(client.collections.get(self._config.collection))
        except (WeaviateInvalidInputError, WeaviateInsertManyAllFailedError):
            raise  # the request is wrong, not the server
        except (
            WeaviateBaseError, httpx.HTTPError, grpc.RpcError, OSError, TimeoutError,
        ) as exc:
            self._failures += 1
            if self._failures >= FAILURES_BEFORE_RECONNECT and self._client is client:
                logger.warning("weaviate_connection_lost error=%s", _first_line(exc))
                self._client = None
                self._wake.set()
                await _close_quietly(client)
            raise DependencyUnavailable(f"weaviate: {type(exc).__name__}") from exc
        self._failures = 0
        return result

    # --- operations -----------------------------------------------------------

    async def upsert(
        self, doc: ContentDocument, embedding: Sequence[float], model: str
    ) -> None:
        obj = DataObject(
            uuid=object_uuid(doc.kind, doc.entity_id),
            vector=list(embedding),
            properties={
                "kind": doc.kind,
                "entity_id": str(doc.entity_id),
                "parent_id": str(doc.parent_id) if doc.parent_id else None,
                "post_id": str(doc.post_id) if doc.post_id else None,
                "author_id": str(doc.author_id),
                "title": doc.title,
                "text": doc.text,
                "model": model,
                "revision": uuid4().hex,
                # Only posts have graph edges.
                "edges_synced": doc.kind != "post",
            },
        )

        async def op(c: Any) -> None:
            # insert_many overwrites existing ids; insert() would reject them.
            result = await c.data.insert_many([obj])
            if result.has_errors:
                first = next(iter(result.errors.values()))
                raise RuntimeError(f"weaviate rejected {doc.kind}: {first.message}")

        if doc.kind == "post":
            async with self._post_lock:
                await self._call(op)
        else:
            await self._call(op)

    async def search_content(
        self, embedding: Sequence[float], *, top_k: int, min_score: float
    ) -> list[ContentHit]:
        objects = await self._near(embedding, top_k, min_score, None, _HIT_PROPS)
        return [
            ContentHit(
                kind=o.properties["kind"],
                entity_id=UUID(o.properties["entity_id"]),
                score=1.0 - o.metadata.distance,
                text=o.properties.get("text") or "",
                title=o.properties.get("title") or "",
                parent_id=_optional_uuid(o.properties.get("parent_id")),
                post_id=_optional_uuid(o.properties.get("post_id")),
            )
            for o in objects
        ]

    async def similar_posts(
        self,
        embedding: Sequence[float],
        exclude_post_id: UUID,
        *,
        top_k: int,
        min_score: float,
    ) -> list[SimilarHit]:
        filters = Filter.by_property("kind").equal("post") & Filter.by_id().not_equal(
            object_uuid("post", exclude_post_id)
        )
        objects = await self._near(embedding, top_k, min_score, filters, ["entity_id"])
        return [
            SimilarHit(
                post_id=UUID(o.properties["entity_id"]), score=1.0 - o.metadata.distance
            )
            for o in objects
        ]

    async def _near(
        self,
        embedding: Sequence[float],
        top_k: int,
        min_score: float,
        filters: Any,
        props: list[str],
    ) -> list[Any]:
        if top_k <= 0:
            return []

        async def op(c: Any) -> list[Any]:
            res = await c.query.near_vector(
                near_vector=list(embedding),
                limit=top_k,
                distance=1.0 - min_score,
                filters=filters,
                return_properties=props,
                return_metadata=MetadataQuery(distance=True),
            )
            return res.objects

        return await self._call(op)

    async def posts_needing_edges(self, limit: int) -> list[IndexedPost]:
        filters = Filter.by_property("kind").equal("post") & Filter.by_property(
            "edges_synced"
        ).equal(False)

        async def op(c: Any) -> list[IndexedPost]:
            res = await c.query.fetch_objects(
                filters=filters, limit=limit, include_vector=True,
                return_properties=["entity_id", "revision"],
            )
            return [_indexed_post(o) for o in res.objects]

        return await self._call(op)

    async def scan_posts(
        self, after: UUID | None, limit: int
    ) -> tuple[list[IndexedPost], UUID | None]:
        """One page of the whole index: its posts, and the cursor for the next page
        (None at the end). Weaviate's cursor cannot be combined with a filter."""

        async def op(c: Any) -> list[Any]:
            res = await c.query.fetch_objects(
                limit=limit, after=after, include_vector=True,
                return_properties=["kind", "entity_id", "revision"],
            )
            return res.objects

        objects = await self._call(op)
        posts = [_indexed_post(o) for o in objects if o.properties["kind"] == "post"]
        return posts, objects[-1].uuid if len(objects) == limit else None

    async def mark_synced(self, post: IndexedPost) -> None:
        """Flag a post's edges as written, unless it was re-indexed meanwhile."""

        async def op(c: Any) -> None:
            uid = object_uuid("post", post.post_id)
            current = await c.query.fetch_object_by_id(uid, return_properties=["revision"])
            if current is not None and current.properties["revision"] == post.revision:
                await c.data.update(uid, properties={"edges_synced": True})

        async with self._post_lock:
            await self._call(op)


def _indexed_post(o: Any) -> IndexedPost:
    return IndexedPost(
        post_id=UUID(o.properties["entity_id"]),
        embedding=o.vector["default"],
        revision=o.properties["revision"],
    )


def _optional_uuid(value: Any) -> UUID | None:
    return UUID(str(value)) if value else None


def _first_line(exc: BaseException) -> str:
    return (str(exc).strip().splitlines() or [""])[0][:300]


async def _close_quietly(client: weaviate.WeaviateAsyncClient) -> None:
    try:
        async with asyncio.timeout(5):
            await client.close()
    except Exception:
        logger.debug("weaviate_close_failed", exc_info=True)


async def _sleep(stop: asyncio.Event, seconds: float) -> None:
    try:
        await asyncio.wait_for(stop.wait(), seconds)
    except TimeoutError:
        pass


async def _wait_any(a: asyncio.Event, b: asyncio.Event, seconds: float) -> None:
    tasks = [asyncio.create_task(a.wait()), asyncio.create_task(b.wait())]
    try:
        await asyncio.wait(tasks, timeout=seconds, return_when=asyncio.FIRST_COMPLETED)
    finally:
        for t in tasks:
            t.cancel()
