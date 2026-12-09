from collections.abc import AsyncGenerator, Generator
from contextlib import contextmanager

from sqlalchemy import create_engine
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker

from src.app.core.config import get_settings

settings = get_settings()

# `hide_parameters`: значения bind-параметров не попадают в текст `StatementError`
# (а через него — в логи и Sentry) и в echo: среди них FCM-токены (web_push),
# пароли, коды подтверждения.
engine = create_async_engine(settings.database_url, echo=settings.debug, hide_parameters=True)
async_session_factory = async_sessionmaker(engine, expire_on_commit=False)

sync_engine = create_engine(settings.database_url_sync, echo=settings.debug, hide_parameters=True)
sync_session_factory = sessionmaker(sync_engine, expire_on_commit=False)


class Base(DeclarativeBase):
    pass


async def get_session() -> AsyncGenerator[AsyncSession]:
    async with async_session_factory() as session:
        yield session


@contextmanager
def get_sync_session() -> Generator[Session]:
    session = sync_session_factory()
    try:
        yield session
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()
