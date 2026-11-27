from __future__ import annotations

import asyncio
import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI

from app.adapters.content.places import ContentPlacesClient
from app.adapters.embeddings.factory import build_embedding_provider
from app.adapters.llm.factory import build_chat_llm
from app.adapters.postgres.content import PostgresContentReader
from app.adapters.postgres.session import create_engine, create_session_factory
from app.adapters.rabbitmq.consumer import run_consumer, safe_amqp_host
from app.adapters.surreal.client import SurrealConfig
from app.adapters.surreal.store import SurrealPostEmbeddingStore
from app.api.routes import chat, health
from app.config import get_settings
from app.services.chat import ChatService
from app.services.ingest import IngestService
from app.services.place_attach import PlaceAttachService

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
    store = SurrealPostEmbeddingStore(
        SurrealConfig.from_settings(settings),
        embedding_dimensions=settings.embedding_dimensions,
    )
    await store.connect()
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
        store,
        similarity_top_k=settings.similarity_top_k,
        similarity_min_score=settings.similarity_min_score,
        place_attach=place_attach,
    )
    app.state.chat = ChatService(
        embedder,
        store,
        llm,
        top_k=settings.chat_top_k,
        min_score=settings.chat_min_score,
        soft_min_score=settings.chat_soft_min_score,
    )

    stop = asyncio.Event()
    task = asyncio.create_task(
        run_consumer(settings, stop, ingest.handle_event),
        name="rabbitmq-consumer",
    )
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
        try:
            await asyncio.wait_for(task, timeout=5)
        except asyncio.TimeoutError:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
        except Exception:
            logger.exception("rabbitmq_consumer_shutdown_error")
        await store.close()
        await engine.dispose()


def create_app() -> FastAPI:
    app = FastAPI(
        title="YetBota AI Service",
        description=(
            "Ingests content events into Surreal embeddings and exposes RAG chat "
            "over posts, comments, questions, and answers."
        ),
        version="0.2.0",
        lifespan=lifespan,
    )
    app.include_router(health.router)
    app.include_router(chat.router)
    return app


app = create_app()
