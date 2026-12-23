"""RAG chat: embed query → vector search (or keyword fallback) → LLM answer with sources."""

from __future__ import annotations

import logging
import re
from typing import Protocol, Sequence

from app.domain.chat import ContentHit
from app.domain.ports import DependencyUnavailable, EmbeddingProvider

logger = logging.getLogger(__name__)

SYSTEM_PROMPT = """You are YetBota's local guide assistant for crowdsourced place discovery.
Answer using ONLY the provided context snippets (posts, comments, Q&A about places).
Prefer the closest relevant matches — do not require exact wording or a perfect match.
If several snippets are related, summarize the best ones. If none are on-topic, say so
briefly and suggest what the user could ask instead.
Be concise, friendly, and specific about places (use titles / place names from context).
Never invent venues, hours, or facts that are not in the context.
Never mention internal IDs, UUIDs, database keys, or phrases like "post ID …".
When helpful, say whether you used a post, comment, question, or answer — by name/topic only.
Never write snippet numbers such as [1] in the answer itself.

After the answer, always add one last line listing the numbers of the snippets the
answer actually relies on, for example:
SOURCES: 1, 3
Leave out snippets that are off-topic or that you did not use. If you used none
(greetings, small talk, nothing relevant), write:
SOURCES: none"""

# Tolerates markdown around the marker, e.g. "**SOURCES:** [1], [3]".
_SOURCES_LINE = re.compile(r"\n?^[ \t*_#>-]*SOURCES?[ \t*_]*:(.*)\Z", re.I | re.M | re.S)


class ContentSearcher(Protocol):
    def require_available(self) -> None: ...

    async def search_content(
        self,
        embedding: Sequence[float],
        *,
        top_k: int,
        min_score: float,
    ) -> list[ContentHit]: ...


class KeywordSearcher(Protocol):
    async def search_text(self, query: str, *, top_k: int) -> list[ContentHit]: ...


class ChatLLM(Protocol):
    @property
    def configured(self) -> bool: ...

    @property
    def model_name(self) -> str: ...

    async def complete(
        self,
        *,
        system: str,
        messages: list[dict[str, str]],
        json_mode: bool = False,
    ) -> str: ...


class ChatService:
    def __init__(
        self,
        embedder: EmbeddingProvider,
        searcher: ContentSearcher,
        llm: ChatLLM,
        *,
        top_k: int = 8,
        min_score: float = 0.22,
        soft_min_score: float = 0.12,
        fallback: KeywordSearcher | None = None,
    ) -> None:
        self._embedder = embedder
        self._searcher = searcher
        self._llm = llm
        self._top_k = top_k
        self._min_score = min_score
        self._soft_min_score = soft_min_score
        self._fallback = fallback

    async def chat(
        self,
        message: str,
        *,
        history: list[dict[str, str]] | None = None,
    ) -> dict:
        text = (message or "").strip()
        if not text:
            raise ValueError("message is required")
        if not self._llm.configured:
            raise RuntimeError(
                "chat LLM is not configured (set GEMINI_API_KEY or OPENAI_API_KEY)"
            )

        try:
            self._searcher.require_available()
            embedding = await self._embedder.embed(text, task="query")
            hits = await self._retrieve(embedding)
        except DependencyUnavailable as exc:
            logger.warning("chat_keyword_fallback reason=%s", exc)
            hits = await self._keyword_hits(text)
        context = _format_context(hits)
        user_block = (
            f"Context:\n{context}\n\nUser question:\n{text}"
            if context
            else f"Context:\n(none)\n\nUser question:\n{text}"
        )

        messages: list[dict[str, str]] = []
        for turn in history or []:
            role = (turn.get("role") or "").strip()
            content = (turn.get("content") or "").strip()
            if role in ("user", "assistant") and content:
                messages.append({"role": role, "content": content})
        messages.append({"role": "user", "content": user_block})

        raw = await self._llm.complete(system=SYSTEM_PROMPT, messages=messages)
        reply, used = _split_sources(raw, hits)
        logger.info(
            "chat_ok model=%s hits=%s used=%s reply_chars=%s",
            self._llm.model_name,
            len(hits),
            len(used),
            len(reply),
        )
        return {
            "reply": reply,
            "model": self._llm.model_name,
            "sources": [_source_dict(h) for h in used],
        }

    async def _keyword_hits(self, text: str) -> list[ContentHit]:
        if self._fallback is None:
            return []
        return await self._fallback.search_text(text, top_k=self._top_k)

    async def _retrieve(self, embedding: Sequence[float]) -> list[ContentHit]:
        """Prefer hits above min_score; else closest above soft_min_score."""
        floor = min(self._soft_min_score, self._min_score)
        candidates = await self._searcher.search_content(
            embedding, top_k=self._top_k, min_score=floor
        )
        if not candidates:
            return []
        strict = [h for h in candidates if h.score >= self._min_score]
        if strict:
            return strict
        logger.info(
            "chat_soft_retrieve hits=%s top_score=%.3f floor=%.3f",
            len(candidates),
            candidates[0].score,
            floor,
        )
        return candidates


def _split_sources(raw: str, hits: list[ContentHit]) -> tuple[str, list[ContentHit]]:
    """Separate the answer from its SOURCES line; return only the snippets it used.

    Retrieval always returns the nearest snippets, relevant or not, and embedding
    scores do not separate the two. The model has read them, so it decides. Without
    a SOURCES line, no source is claimed.
    """
    match = _SOURCES_LINE.search(raw)
    if match is None:
        logger.warning("chat_sources_line_missing")
        return raw.strip(), []
    numbers = dict.fromkeys(int(n) for n in re.findall(r"\d+", match.group(1)))
    used = [hits[n - 1] for n in numbers if 1 <= n <= len(hits)]
    return raw[: match.start()].strip(), used


def _format_context(hits: list[ContentHit]) -> str:
    if not hits:
        return ""
    parts: list[str] = []
    for i, h in enumerate(hits, start=1):
        title = f" — {h.title}" if h.title else ""
        parts.append(f"[{i}] kind={h.kind}{title}\n{h.text}")
    return "\n\n".join(parts)


def _source_dict(h: ContentHit) -> dict:
    out: dict = {
        "kind": h.kind,
        "entity_id": str(h.entity_id),
        "score": round(h.score, 4),
        "title": h.title,
        "text": h.text[:500],
    }
    if h.parent_id is not None:
        out["parent_id"] = str(h.parent_id)
    if h.post_id is not None:
        out["post_id"] = str(h.post_id)
    return out
