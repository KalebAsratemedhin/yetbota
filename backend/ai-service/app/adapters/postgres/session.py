from collections.abc import AsyncGenerator
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from app.config import Settings, get_settings


# libpq-only query params that asyncpg.connect() rejects.
_LIBPQ_ONLY_PARAMS = {"channel_binding", "gssencmode", "target_session_attrs"}


def _asyncpg_query(url: str) -> str:
    """Translate libpq query params (sslmode=...) into asyncpg's (ssl=...)."""
    parts = urlsplit(url)
    if not parts.query:
        return url
    params: list[tuple[str, str]] = []
    for key, value in parse_qsl(parts.query, keep_blank_values=True):
        if key == "sslmode":
            key = "ssl"
        elif key in _LIBPQ_ONLY_PARAMS:
            continue
        params.append((key, value))
    return urlunsplit(parts._replace(query=urlencode(params)))


def asyncpg_database_url(url: str) -> str:
    """Normalize Render/Go-style postgres URLs to SQLAlchemy asyncpg."""
    u = (url or "").strip()
    if u.startswith("postgres://"):
        u = "postgresql://" + u[len("postgres://") :]
    if u.startswith("postgresql+asyncpg://"):
        pass
    elif u.startswith("postgresql+"):
        # e.g. postgresql+psycopg:// → postgresql+asyncpg://
        u = "postgresql+asyncpg://" + u.split("://", 1)[1]
    elif u.startswith("postgresql://"):
        u = "postgresql+asyncpg://" + u[len("postgresql://") :]
    else:
        return u
    return _asyncpg_query(u)


def create_engine(settings: Settings | None = None) -> AsyncEngine:
    settings = settings or get_settings()
    return create_async_engine(
        asyncpg_database_url(settings.database_url),
        pool_pre_ping=True,
    )


def create_session_factory(engine: AsyncEngine) -> async_sessionmaker[AsyncSession]:
    return async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)


async def session_scope(
    factory: async_sessionmaker[AsyncSession],
) -> AsyncGenerator[AsyncSession, None]:
    async with factory() as session:
        yield session
