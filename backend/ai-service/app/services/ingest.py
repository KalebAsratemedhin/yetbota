"""Content ingest: Postgres → embed → vector index (similar edges follow in similar_sync)."""

from __future__ import annotations

import logging
from collections.abc import Callable
from typing import Protocol
from uuid import UUID

from app.domain.content_doc import ContentDocument
from app.domain.ports import ContentReader, EmbeddingProvider, VectorIndex
from app.domain.post_doc import PostDocument

logger = logging.getLogger(__name__)


class InvalidEventError(ValueError):
    """The event payload itself is malformed; retrying cannot fix it."""


def _event_id(payload: dict, key: str) -> UUID:
    try:
        return UUID(str(payload[key]))
    except (KeyError, TypeError, ValueError) as exc:
        raise InvalidEventError(f"missing or invalid {key}") from exc


class PlaceAttachHook(Protocol):
    async def after_post_ingest(
        self, post: PostDocument, embedding: list[float]
    ) -> None: ...


class IngestService:
    def __init__(
        self,
        reader: ContentReader,
        embedder: EmbeddingProvider,
        index: VectorIndex,
        *,
        on_post_indexed: Callable[[], None] | None = None,
        place_attach: PlaceAttachHook | None = None,
    ) -> None:
        self._reader = reader
        self._embedder = embedder
        self._index = index
        self._on_post_indexed = on_post_indexed
        self._place_attach = place_attach

    async def handle_event(self, event: str, payload: dict) -> bool:
        """Dispatch thin domain events to the right ingest path."""
        if event in ("post.created", "post.updated"):
            return await self.ingest_post(
                _event_id(payload, "post_id"),
                attach_place=not payload.get("index_only"),
            )
        if event == "comment.created":
            return await self.ingest_comment(_event_id(payload, "comment_id"))
        if event == "question.created":
            return await self.ingest_question(_event_id(payload, "question_id"))
        if event == "question.updated":
            return await self.ingest_question(_event_id(payload, "question_id"))
        if event == "answer.created":
            return await self.ingest_answer(_event_id(payload, "answer_id"))
        if event == "answer.updated":
            return await self.ingest_answer(_event_id(payload, "answer_id"))
        logger.warning("ignored_event type=%s", event)
        return False

    async def ingest_post(self, post_id: UUID, *, attach_place: bool = True) -> bool:
        # Check first: a retry during an outage should not pay for an embedding.
        self._index.require_available()
        post = await self._reader.get_post(post_id)
        if post is None:
            logger.warning("ingest_post_not_found post_id=%s", post_id)
            return False
        text = post.embed_text()
        if not text.strip():
            logger.warning("ingest_post_empty_text post_id=%s", post_id)
            return False
        embedding = await self._embedder.embed(text, task="document")
        content = await self._reader.content_for_post(post_id)
        if content is None:
            logger.warning("ingest_post_not_found post_id=%s", post_id)
            return False
        await self._index.upsert(content, embedding, self._embedder.model_name)
        if self._on_post_indexed is not None:
            self._on_post_indexed()
        logger.info(
            "ingest_post_ok post_id=%s model=%s", post_id, self._embedder.model_name
        )
        if attach_place and self._place_attach is not None:
            await self._place_attach.after_post_ingest(post, embedding)
        return True

    async def ingest_comment(self, comment_id: UUID) -> bool:
        return await self._ingest_content_only(
            await self._reader.content_for_comment(comment_id),
            label="comment",
            entity_id=comment_id,
        )

    async def ingest_question(self, question_id: UUID) -> bool:
        return await self._ingest_content_only(
            await self._reader.content_for_question(question_id),
            label="question",
            entity_id=question_id,
        )

    async def ingest_answer(self, answer_id: UUID) -> bool:
        return await self._ingest_content_only(
            await self._reader.content_for_answer(answer_id),
            label="answer",
            entity_id=answer_id,
        )

    async def _ingest_content_only(
        self,
        doc: ContentDocument | None,
        *,
        label: str,
        entity_id: UUID,
    ) -> bool:
        if doc is None:
            logger.warning("ingest_%s_not_found id=%s", label, entity_id)
            return False
        if not doc.text.strip():
            logger.warning("ingest_%s_empty_text id=%s", label, entity_id)
            return False
        self._index.require_available()
        embedding = await self._embedder.embed(doc.text, task="document")
        await self._index.upsert(doc, embedding, self._embedder.model_name)
        logger.info(
            "ingest_%s_ok id=%s model=%s",
            label,
            entity_id,
            self._embedder.model_name,
        )
        return True
