from __future__ import annotations

import asyncio
import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI
from sqlalchemy import text

from app.adapters.content.places import ContentPlacesClient
from app.adapters.embeddings.factory import build_embedding_provider
from app.adapters.falkor.graph import FalkorSimilarGraph
from app.adapters.identity.introspect import IdentityClient
from app.adapters.llm.factory import build_chat_llm
from app.adapters.postgres.chat_usage import PostgresChatUsage
from app.adapters.postgres.content import PostgresContentReader
from app.adapters.postgres.keyword_search import PostgresKeywordSearch
from app.adapters.postgres.session import create_engine, create_session_factory
from app.adapters.rabbitmq.consumer import run_consumer, safe_amqp_host
from app.adapters.weaviate.index import WeaviateConfig, WeaviateContentIndex
from app.api.routes import chat, health
from app.config import get_settings
from app.services.chat import ChatService
from app.services.chat_quota import ChatQuota
from app.services.ingest import IngestService
from app.services.place_attach import PlaceAttachService
from app.services.similar_sync import SimilarGraphSync

logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s %(message)s")
logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI):
    settings = get_settings()
    engine = create_engine(settings)
    sessions = create_session_factory(engine)
    embedder = build_embedding_provider(settings)
    warmup = getattr(embedder, "warmup", None)
    if callable(warmup):
        await warmup()
    # Neither of these connects here, so an outage never blocks startup.
    index = WeaviateContentIndex(WeaviateConfig.from_settings(settings))
    graph = FalkorSimilarGraph(settings.falkordb_url, settings.falkordb_graph)
    graph_sync = SimilarGraphSync(
        index,
        graph,
        top_k=settings.similarity_top_k,
        min_score=settings.similarity_min_score,
    )
    llm = build_chat_llm(settings)
    places_client = ContentPlacesClient(
        settings.content_base_url,
        settings.internal_service_token,
    )
    place_attach = PlaceAttachService(
        places_client,
        llm,
        radius_m=settings.place_match_radius_m,
        embed_min=settings.place_embed_min,
        name_min=settings.place_name_min,
        ambiguity_margin=settings.place_ambiguity_margin,
        summary_debounce_sec=settings.place_summary_debounce_sec,
    )
    ingest = IngestService(
        PostgresContentReader(sessions),
        embedder,
        index,
        on_post_indexed=graph_sync.nudge,
        place_attach=place_attach,
    )
    app.state.chat = ChatService(
        embedder,
        index,
        llm,
        top_k=settings.chat_top_k,
        min_score=settings.chat_min_score,
        soft_min_score=settings.chat_soft_min_score,
        fallback=PostgresKeywordSearch(sessions),
    )

    usage = PostgresChatUsage(sessions)
    app.state.identity = IdentityClient(settings.identity_base_url)
    app.state.service_token = settings.internal_service_token.strip()
    app.state.chat_quota = ChatQuota(
        usage,
        hash_key=settings.internal_service_token,
        visitor_messages=settings.chat_visitor_messages,
        ip_messages_per_day=settings.chat_ip_messages_per_day,
        user_messages=settings.chat_user_messages,
        user_window_s=settings.chat_user_window_sec,
    )

    async def check_postgres() -> None:
        async with engine.connect() as conn:
            await conn.execute(text("SELECT 1"))

    async def check_weaviate() -> None:
        index.require_available()

    app.state.required_checks = {"postgres": check_postgres}
    app.state.optional_checks = {"weaviate": check_weaviate, "falkordb": graph.ping}

    stop = asyncio.Event()
    tasks = [
        asyncio.create_task(usage.purge_expired(), name="chat-usage-purge"),
        asyncio.create_task(index.run(stop, graph_sync.nudge), name="weaviate-connection"),
        asyncio.create_task(graph_sync.run(stop), name="similar-graph-sync"),
        asyncio.create_task(
            run_consumer(settings, stop, ingest.handle_event), name="rabbitmq-consumer"
        ),
    ]
    logger.info(
        "ai_service_started rabbitmq=%s embed_provider=%s embed_model=%s dim=%s chat_provider=%s chat_llm=%s chat_configured=%s content=%s",
        safe_amqp_host(settings.rabbitmq_url),
        settings.embedding_provider,
        embedder.model_name,
        settings.embedding_dimensions,
        settings.chat_llm_provider,
        llm.model_name,
        llm.configured,
        settings.content_base_url,
    )
    try:
        yield
    finally:
        stop.set()
        graph_sync.nudge()  # wake it so it sees stop
        _, pending = await asyncio.wait(tasks, timeout=5)
        for t in pending:
            t.cancel()
        for t, result in zip(
            tasks, await asyncio.gather(*tasks, return_exceptions=True), strict=True
        ):
            if isinstance(result, Exception):
                logger.error("background_task_failed name=%s", t.get_name(), exc_info=result)
        await graph.close()
        await engine.dispose()


def create_app() -> FastAPI:
    app = FastAPI(
        title="YetBota AI Service",
        description=(
            "Ingests content events into a vector index and exposes RAG chat "
            "over posts, comments, questions, and answers."
        ),
        version="0.2.0",
        lifespan=lifespan,
    )
    app.include_router(health.router)
    app.include_router(chat.router)
    return app


app = create_app()
