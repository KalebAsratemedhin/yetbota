from uuid import uuid4

import pytest

from app.domain.chat import ContentHit
from app.domain.ports import DependencyUnavailable
from app.services.chat import SYSTEM_PROMPT, ChatService, _format_context, _split_sources


class FakeEmbedder:
    model_name = "fake"
    dimensions = 3

    async def embed(self, text: str, *, task: str | None = None) -> list[float]:
        return [0.1, 0.2, 0.3]


class FakeSearcher:
    def __init__(self, hits: list[ContentHit] | None = None) -> None:
        self.hits = hits or []
        self.last_min_score: float | None = None

    def require_available(self) -> None:
        pass

    async def search_content(self, embedding, *, top_k, min_score):
        self.last_min_score = min_score
        return [h for h in self.hits if h.score >= min_score][:top_k]


class FakeLLM:
    configured = True
    model_name = "fake-llm"
    answer = "Try Mama's kitchen nearby.\nSOURCES: 1"
    last_system: str | None = None
    last_messages: list[dict[str, str]] | None = None

    async def complete(self, *, system: str, messages: list[dict[str, str]], json_mode: bool = False) -> str:
        self.last_system = system
        self.last_messages = messages
        assert system
        assert messages
        return self.answer


@pytest.mark.asyncio
async def test_chat_returns_reply_and_sources():
    hit = ContentHit(
        kind="post",
        entity_id=uuid4(),
        score=0.9,
        text="Great injera",
        title="Mama's kitchen",
    )
    svc = ChatService(FakeEmbedder(), FakeSearcher([hit]), FakeLLM(), min_score=0.5)
    out = await svc.chat("Where should I eat?")
    assert out["reply"] == "Try Mama's kitchen nearby."
    assert out["model"] == "fake-llm"
    assert len(out["sources"]) == 1
    assert out["sources"][0]["kind"] == "post"


@pytest.mark.asyncio
async def test_chat_rejects_empty_message():
    svc = ChatService(FakeEmbedder(), FakeSearcher(), FakeLLM())
    with pytest.raises(ValueError):
        await svc.chat("   ")


@pytest.mark.asyncio
async def test_chat_requires_llm_config():
    class NoKey(FakeLLM):
        configured = False

    svc = ChatService(FakeEmbedder(), FakeSearcher(), NoKey())
    with pytest.raises(RuntimeError, match="not configured"):
        await svc.chat("hello")


@pytest.mark.asyncio
async def test_chat_soft_fallback_when_below_min_score():
    hit = ContentHit(
        kind="post",
        entity_id=uuid4(),
        score=0.15,
        text="Brisket bowl",
        title="Chanoly Carnivore",
    )
    llm = FakeLLM()
    searcher = FakeSearcher([hit])
    svc = ChatService(
        FakeEmbedder(),
        searcher,
        llm,
        min_score=0.22,
        soft_min_score=0.12,
    )
    out = await svc.chat("carnivore?")
    assert len(out["sources"]) == 1
    assert searcher.last_min_score == 0.12
    assert "Brisket bowl" in (llm.last_messages or [])[-1]["content"]


@pytest.mark.asyncio
async def test_chat_prefers_strict_hits_when_available():
    low = ContentHit(
        kind="post",
        entity_id=uuid4(),
        score=0.15,
        text="unrelated",
        title="Noise",
    )
    high = ContentHit(
        kind="post",
        entity_id=uuid4(),
        score=0.4,
        text="Great injera",
        title="Mama's kitchen",
    )
    llm = FakeLLM()
    svc = ChatService(
        FakeEmbedder(),
        FakeSearcher([low, high]),
        llm,
        min_score=0.22,
        soft_min_score=0.12,
    )
    out = await svc.chat("food?")
    assert len(out["sources"]) == 1
    assert out["sources"][0]["title"] == "Mama's kitchen"


def test_format_context_omits_ids():
    eid = uuid4()
    text = _format_context(
        [
            ContentHit(
                kind="post",
                entity_id=eid,
                score=0.9,
                text="Hello",
                title="Place",
            )
        ]
    )
    assert str(eid) not in text
    assert "id=" not in text
    assert "kind=post" in text
    assert "Place" in text


def test_system_prompt_forbids_ids():
    assert "UUID" in SYSTEM_PROMPT or "uuid" in SYSTEM_PROMPT.lower()
    assert "Never mention internal IDs" in SYSTEM_PROMPT


class DownSearcher(FakeSearcher):
    """Looks connected, then fails mid-request."""

    async def search_content(self, embedding, *, top_k, min_score):
        raise DependencyUnavailable("down")


class FakeKeywordSearch:
    async def search_text(self, query, *, top_k):
        # ts_rank scores are far below the cosine thresholds and must still be kept.
        return [ContentHit(kind="post", entity_id=uuid4(), score=0.06, text="Great injera")]


@pytest.mark.asyncio
async def test_chat_uses_keyword_search_when_index_is_down():
    llm = FakeLLM()
    svc = ChatService(FakeEmbedder(), DownSearcher(), llm, fallback=FakeKeywordSearch())
    out = await svc.chat("injera?")
    assert len(out["sources"]) == 1
    assert "Great injera" in (llm.last_messages or [])[-1]["content"]


def _hits(n: int) -> list[ContentHit]:
    return [
        ContentHit(kind="post", entity_id=uuid4(), score=0.6, text="t", title=str(i))
        for i in range(1, n + 1)
    ]


@pytest.mark.parametrize(
    ("raw", "reply", "titles"),
    [
        ("Go to Tomoca.\n\nSOURCES: 1, 3", "Go to Tomoca.", ["1", "3"]),
        ("Go.\n**Sources:** [2], [2]\n", "Go.", ["2"]),
        ("Hello!\nSOURCES: none", "Hello!", []),
        ("SOURCES: none", "", []),
        ("Go.\nSOURCES: 9, 0", "Go.", []),
        ("No marker, but sources: vary by town", "No marker, but sources: vary by town", []),
    ],
)
def test_only_cited_snippets_become_sources(raw, reply, titles):
    got_reply, used = _split_sources(raw, _hits(3))
    assert got_reply == reply
    assert [h.title for h in used] == titles
