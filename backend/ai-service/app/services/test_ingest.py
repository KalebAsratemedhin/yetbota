from uuid import uuid4

import pytest

from app.domain.content_doc import ContentDocument
from app.domain.ports import DependencyUnavailable
from app.domain.post_doc import PostDocument
from app.services.ingest import IngestService


class FakeReader:
    def __init__(
        self,
        post: PostDocument | None = None,
        *,
        comment: ContentDocument | None = None,
        question: ContentDocument | None = None,
        answer: ContentDocument | None = None,
    ) -> None:
        self.post = post
        self.comment = comment
        self.question = question
        self.answer = answer

    async def get_post(self, post_id):
        return self.post

    async def content_for_post(self, post_id):
        if self.post is None:
            return None
        return ContentDocument(
            kind="post",
            entity_id=self.post.id,
            author_id=self.post.author_id,
            text=self.post.embed_text(),
            post_id=self.post.id,
            title=self.post.title,
            lat=self.post.lat,
            lng=self.post.lng,
        )

    async def content_for_comment(self, comment_id):
        return self.comment

    async def content_for_question(self, question_id):
        return self.question

    async def content_for_answer(self, answer_id):
        return self.answer


class FakeEmbedder:
    model_name = "fake"
    dimensions = 3

    def __init__(self) -> None:
        self.calls = 0

    async def embed(self, text: str, *, task: str | None = None) -> list[float]:
        self.calls += 1
        return [0.1, 0.2, 0.3]


class FakeIndex:
    def __init__(self, available: bool = True) -> None:
        self.available = available
        self.docs: list[ContentDocument] = []

    def require_available(self) -> None:
        if not self.available:
            raise DependencyUnavailable("down")

    async def upsert(self, doc, embedding, model):
        self.docs.append(doc)


class FakePlaces:
    def __init__(self) -> None:
        self.posts = []

    async def after_post_ingest(self, post, embedding):
        self.posts.append(post.id)


def _post() -> PostDocument:
    return PostDocument(
        id=uuid4(),
        author_id=uuid4(),
        title="Tomoca",
        caption="Great coffee",
        lat=9.0,
        lng=38.0,
        hashtags="cafe addis",
    )


@pytest.mark.asyncio
async def test_ingest_post_indexes_once_and_requests_edges():
    post, index, places, nudges = _post(), FakeIndex(), FakePlaces(), []
    svc = IngestService(
        FakeReader(post), FakeEmbedder(), index,
        on_post_indexed=lambda: nudges.append(1), place_attach=places,
    )
    assert await svc.handle_event("post.created", {"post_id": str(post.id)}) is True
    assert [(d.kind, d.entity_id) for d in index.docs] == [("post", post.id)]
    assert nudges == [1]
    assert places.posts == [post.id]


@pytest.mark.asyncio
async def test_index_only_skips_place_attach():
    post, index, places = _post(), FakeIndex(), FakePlaces()
    svc = IngestService(FakeReader(post), FakeEmbedder(), index, place_attach=places)
    await svc.handle_event("post.created", {"post_id": str(post.id), "index_only": True})
    assert len(index.docs) == 1
    assert places.posts == []


@pytest.mark.asyncio
async def test_index_outage_raises_before_paying_for_an_embedding():
    post, embedder = _post(), FakeEmbedder()
    comment = ContentDocument(kind="comment", entity_id=uuid4(), author_id=uuid4(), text="x")
    svc = IngestService(FakeReader(post, comment=comment), embedder, FakeIndex(available=False))
    with pytest.raises(DependencyUnavailable):
        await svc.ingest_post(post.id)
    with pytest.raises(DependencyUnavailable):
        await svc.ingest_comment(comment.entity_id)
    assert embedder.calls == 0


@pytest.mark.asyncio
async def test_ingest_post_missing():
    index = FakeIndex()
    svc = IngestService(FakeReader(None), FakeEmbedder(), index)
    assert await svc.ingest_post(uuid4()) is False
    assert index.docs == []


@pytest.mark.asyncio
async def test_ingest_comment_content_only():
    cid = uuid4()
    pid = uuid4()
    comment = ContentDocument(
        kind="comment",
        entity_id=cid,
        author_id=uuid4(),
        text="Post: Tomoca\nComment: Try the macchiato",
        parent_id=pid,
        post_id=pid,
    )
    index = FakeIndex()
    svc = IngestService(FakeReader(comment=comment), FakeEmbedder(), index)
    assert await svc.ingest_comment(cid) is True
    assert len(index.docs) == 1
    assert index.docs[0].kind == "comment"


@pytest.mark.asyncio
async def test_ingest_answer_prepends_via_reader_text():
    aid = uuid4()
    qid = uuid4()
    answer = ContentDocument(
        kind="answer",
        entity_id=aid,
        author_id=uuid4(),
        text="Q:\nIs it open?\nA:\nYes until 10",
        parent_id=qid,
    )
    index = FakeIndex()
    svc = IngestService(FakeReader(answer=answer), FakeEmbedder(), index)
    assert await svc.handle_event("answer.created", {"answer_id": str(aid)}) is True
    assert index.docs[0].text.startswith("Q:\n")


def test_embed_text_joins_fields():
    doc = PostDocument(
        id=uuid4(),
        author_id=uuid4(),
        title=" A ",
        caption=" B ",
        lat=0,
        lng=0,
        hashtags=" c ",
    )
    assert doc.embed_text() == "A\nB\nc"
