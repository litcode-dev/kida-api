from sqlalchemy.ext.asyncio import create_async_engine, async_sessionmaker, AsyncSession
from sqlalchemy.orm import DeclarativeBase
from sqlalchemy.pool import NullPool
from app.config import get_settings

settings = get_settings()

# Render (and some other hosts) provide postgresql:// URLs — convert to asyncpg dialect.
_db_url = settings.database_url.replace("postgresql://", "postgresql+asyncpg://", 1)

engine = create_async_engine(
    _db_url,
    pool_pre_ping=True,
    pool_size=10,
    max_overflow=20,
    echo=settings.app_env == "development",
)

AsyncSessionLocal = async_sessionmaker(
    bind=engine,
    class_=AsyncSession,
    expire_on_commit=False,
)


def use_null_pool() -> None:
    """Rebind sessions to an engine that keeps no connections between uses.

    Celery tasks each run their coroutine with ``asyncio.run``, which makes a
    new event loop every time. asyncpg connections belong to the loop that
    opened them, so a pooled connection handed back by one task fails in the
    next with "attached to a different loop", and that task does nothing
    (an app-download email silently never sent, for instance). Without a pool
    every session opens its connection on the current loop and closes it.
    Called once when a worker starts; the API process keeps its pool.
    """
    AsyncSessionLocal.configure(bind=create_async_engine(_db_url, poolclass=NullPool))


class Base(DeclarativeBase):
    pass


async def get_db() -> AsyncSession:
    async with AsyncSessionLocal() as session:
        yield session
