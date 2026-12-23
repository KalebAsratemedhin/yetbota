"""Ports used by ingest / similarity (implemented in adapters)."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol, Sequence
from uuid import UUID

from app.domain.chat import ContentHit
from app.domain.content_doc import ContentDocument
from app.domain.post_doc import PostDocument
from app.domain.similarity import SimilarHit


class ContentReader(Protocol):
    async def get_post(self, post_id: UUID) -> PostDocument | None: ...

    async def content_for_post(self, post_id: UUID) -> ContentDocument | None: ...

    async def content_for_comment(self, comment_id: UUID) -> ContentDocument | None: ...

    async def content_for_question(self, question_id: UUID) -> ContentDocument | None: ...

    async def content_for_answer(self, answer_id: UUID) -> ContentDocument | None: ...


# Back-compat alias used by older post-only wiring.
PostReader = ContentReader


class EmbeddingProvider(Protocol):
    @property
    def model_name(self) -> str: ...

    @property
    def dimensions(self) -> int: ...

    async def embed(self, text: str, *, task: str | None = None) -> list[float]: ...


class DependencyUnavailable(Exception):
    """An external service is down, paused or unconfigured: fall back or retry later."""


@dataclass(frozen=True)
class IndexedPost:
    post_id: UUID
    embedding: Sequence[float]
    revision: str  # changes on every re-index


class VectorIndex(Protocol):
    """Methods raise DependencyUnavailable when the index cannot be reached."""

    @property
    def available(self) -> bool: ...

    def require_available(self) -> None: ...

    async def upsert(
        self, doc: ContentDocument, embedding: Sequence[float], model: str
    ) -> None: ...

    async def search_content(
        self, embedding: Sequence[float], *, top_k: int, min_score: float
    ) -> list[ContentHit]: ...

    async def similar_posts(
        self,
        embedding: Sequence[float],
        exclude_post_id: UUID,
        *,
        top_k: int,
        min_score: float,
    ) -> list[SimilarHit]: ...

    async def posts_needing_edges(self, limit: int) -> list[IndexedPost]: ...

    async def scan_posts(
        self, after: UUID | None, limit: int
    ) -> tuple[list[IndexedPost], UUID | None]: ...

    async def mark_synced(self, post: IndexedPost) -> None: ...


class SimilarGraph(Protocol):
    @property
    def configured(self) -> bool: ...

    async def is_loaded(self) -> bool: ...

    async def prepare(self) -> None: ...

    async def mark_loaded(self) -> None: ...

    async def replace_edges(self, post_id: UUID, hits: Sequence[SimilarHit]) -> None: ...
