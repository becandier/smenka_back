"""Устройства пользователя для push (`web_push`): регистрация, удаление.

Токен ищется по `md5(token)` (уникальный индекс `uq_push_devices_token_md5`) и
сверяется целиком. Полный токен не логируется: в логах — `device_id`.
"""

import uuid
from datetime import UTC, datetime

from sqlalchemy import ColumnElement, and_, case, delete, func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from src.app.core.logging import get_logger
from src.app.models.push_device import (
    MAX_DEVICES_PER_USER,
    TOKEN_KEY,
    PushApp,
    PushDevice,
    PushPlatform,
)

logger = get_logger(__name__)


class PushError(Exception):
    def __init__(self, code: str, message: str, status_code: int = 400):
        self.code = code
        self.message = message
        self.status_code = status_code


def _token_matches(token: str) -> ColumnElement[bool]:
    # `md5(token)` — чтобы сработал уникальный индекс, сравнение целиком — защита
    # от коллизии md5.
    return and_(func.md5(PushDevice.token) == func.md5(token), PushDevice.token == token)


async def register_device(
    session: AsyncSession,
    user_id: uuid.UUID,
    *,
    token: str,
    app: PushApp,
    platform: PushPlatform,
    user_agent: str | None,
) -> PushDevice:
    """Upsert устройства по токену. Не коммитит.

    - Новый токен — новое устройство.
    - Токен уже есть у этого пользователя — идемпотентно: обновляются `app`,
      `platform`, `user_agent`, `last_seen_at`.
    - Токен есть у другого пользователя (вход под другим аккаунтом в том же
      браузере) — устройство переходит к текущему, `last_success_at` сбрасывается.
    В любом случае `failure_count = 0`: клиент только что получил токен из FCM.
    Свыше `MAX_DEVICES_PER_USER` удаляются устройства с самым старым `last_seen_at`.

    Регистрации одного пользователя сериализуются advisory-блокировкой транзакции,
    иначе две параллельные регистрации обе видели бы 10 устройств и лимит
    поплыл бы."""
    now = datetime.now(UTC)
    await session.execute(
        select(func.pg_advisory_xact_lock(func.hashtextextended(f"push_devices:{user_id}", 0)))
    )
    previous_owner = (
        await session.execute(select(PushDevice.user_id).where(_token_matches(token)))
    ).scalar_one_or_none()

    insert_stmt = pg_insert(PushDevice).values(
        id=uuid.uuid4(),
        user_id=user_id,
        token=token,
        app=app,
        platform=platform,
        user_agent=user_agent,
        created_at=now,
        last_seen_at=now,
        failure_count=0,
    )
    upsert = insert_stmt.on_conflict_do_update(
        index_elements=[TOKEN_KEY],
        set_={
            "user_id": insert_stmt.excluded.user_id,
            "app": insert_stmt.excluded.app,
            "platform": insert_stmt.excluded.platform,
            "user_agent": insert_stmt.excluded.user_agent,
            "last_seen_at": insert_stmt.excluded.last_seen_at,
            "failure_count": 0,
            "last_success_at": case(
                (PushDevice.user_id == insert_stmt.excluded.user_id, PushDevice.last_success_at),
                else_=None,
            ),
        },
        # Конфликт по md5 при другом токене (коллизия) не должен переписать чужое
        # устройство на текущего пользователя: такая вставка падает, а не угоняет push.
        where=PushDevice.token == insert_stmt.excluded.token,
    ).returning(PushDevice)
    device = (await session.scalars(upsert, execution_options={"populate_existing": True})).one()

    evicted_ids = list(
        (
            await session.execute(
                delete(PushDevice)
                .where(
                    PushDevice.id.in_(
                        select(PushDevice.id)
                        .where(PushDevice.user_id == user_id, PushDevice.id != device.id)
                        .order_by(
                            PushDevice.last_seen_at.desc(),
                            PushDevice.created_at.desc(),
                            PushDevice.id,
                        )
                        .offset(MAX_DEVICES_PER_USER - 1)
                    )
                )
                .returning(PushDevice.id)
                .execution_options(synchronize_session=False)
            )
        ).scalars()
    )

    logger.info(
        "push_device_registered",
        device_id=str(device.id),
        user_id=str(user_id),
        app=app.value,
        platform=platform.value,
        transferred=previous_owner is not None and previous_owner != user_id,
        evicted=[str(i) for i in evicted_ids],
    )
    return device


async def delete_device(session: AsyncSession, user_id: uuid.UUID, device_id: uuid.UUID) -> None:
    """Удалить своё устройство. Чужое или несуществующее — 404 (существование чужого
    не раскрывается). Не коммитит."""
    deleted = (
        await session.execute(
            delete(PushDevice)
            .where(PushDevice.id == device_id, PushDevice.user_id == user_id)
            .returning(PushDevice.id)
            .execution_options(synchronize_session=False)
        )
    ).scalar_one_or_none()
    if deleted is None:
        raise PushError("PUSH_DEVICE_NOT_FOUND", "Устройство не найдено", 404)
    logger.info("push_device_deleted", device_id=str(device_id), user_id=str(user_id))


async def delete_device_by_token(session: AsyncSession, user_id: uuid.UUID, token: str) -> bool:
    """Удалить устройство пользователя по токену (выход из аккаунта). Чужой или
    неизвестный токен — тихо `False`. Не коммитит."""
    deleted = (
        await session.execute(
            delete(PushDevice)
            .where(_token_matches(token), PushDevice.user_id == user_id)
            .returning(PushDevice.id)
            .execution_options(synchronize_session=False)
        )
    ).scalar_one_or_none()
    if deleted is not None:
        logger.info("push_device_deleted", device_id=str(deleted), user_id=str(user_id))
    return deleted is not None
