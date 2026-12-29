import uuid

from fastapi import APIRouter, Query

from src.app.api.deps import CurrentUserDep, SessionDep
from src.app.models.notification import Notification
from src.app.schemas.base import ApiResponse
from src.app.schemas.notification import (
    NotificationListResponse,
    NotificationOut,
    ReadAllResponse,
    UnreadCountResponse,
)
from src.app.schemas.notification_preference import (
    NotificationPreferenceListResponse,
    NotificationPreferenceUpdate,
)
from src.app.services import notification as notification_service
from src.app.services import notification_preference as notification_preference_service

router = APIRouter(prefix="/notifications", tags=["notifications"])


def _notification_to_response(notification: Notification) -> NotificationOut:
    return NotificationOut(
        id=str(notification.id),
        type=notification.type,
        title=notification.title,
        body=notification.body,
        organization_id=(
            str(notification.organization_id) if notification.organization_id is not None else None
        ),
        payload=notification.payload,
        is_read=notification.is_read,
        created_at=notification.created_at,
    )


@router.get(
    "",
    summary="Лента уведомлений",
    description=(
        "Свои уведомления, created_at DESC. Опционально только непрочитанные "
        "и/или фильтр по организации."
    ),
)
async def list_notifications(
    user: CurrentUserDep,
    session: SessionDep,
    limit: int = Query(20, ge=1, le=50),
    offset: int = Query(0, ge=0),
    unread: bool | None = Query(None, description="true — только непрочитанные"),
    organization_id: uuid.UUID | None = Query(None, description="Фильтр по организации"),
) -> ApiResponse:
    items, total = await notification_service.list_notifications(
        session,
        user.id,
        limit=limit,
        offset=offset,
        unread=unread,
        organization_id=organization_id,
    )
    return ApiResponse.success(
        NotificationListResponse(
            items=[_notification_to_response(n) for n in items],
            total=total,
            limit=limit,
            offset=offset,
        ).model_dump(mode="json")
    )


@router.get(
    "/unread-count",
    summary="Счётчик непрочитанных",
    description=(
        "Число непрочитанных уведомлений текущего пользователя (опционально по организации)."
    ),
)
async def unread_count(
    user: CurrentUserDep,
    session: SessionDep,
    organization_id: uuid.UUID | None = Query(None, description="Фильтр по организации"),
) -> ApiResponse:
    count = await notification_service.count_unread(
        session,
        user.id,
        organization_id=organization_id,
    )
    return ApiResponse.success(UnreadCountResponse(count=count).model_dump())


@router.get(
    "/preferences",
    summary="Настройки уведомлений по организациям",
    description=(
        "Личные настройки уведомлений текущего пользователя по всем его активным "
        "организациям с группами событий, релевантными роли и правам доступа."
    ),
)
async def get_notification_preferences(
    user: CurrentUserDep,
    session: SessionDep,
) -> ApiResponse:
    items = await notification_preference_service.list_user_notification_preferences(
        session,
        user.id,
    )
    return ApiResponse.success(
        NotificationPreferenceListResponse(items=items).model_dump(mode="json")
    )


@router.patch(
    "/preferences/{organization_id}",
    summary="Обновить настройки уведомлений организации",
    description=(
        "Частичное обновление тумблера организации и/или отдельных групп событий. "
        "Атомарный upsert, не блокируется неактивной подпиской."
    ),
)
async def update_notification_preference(
    organization_id: uuid.UUID,
    body: NotificationPreferenceUpdate,
    user: CurrentUserDep,
    session: SessionDep,
) -> ApiResponse:
    item = await notification_preference_service.update_user_notification_preference(
        session,
        user.id,
        organization_id,
        enabled=body.enabled,
        groups=body.groups,
    )
    await session.commit()
    return ApiResponse.success(item.model_dump(mode="json"))


@router.get(
    "/{notification_id}",
    summary="Одно уведомление",
    description=(
        "Своё уведомление в формате элемента ленты. Нужен клиенту, чтобы открыть "
        "уведомление по нажатию на push. Чужое или несуществующее — 404 NOTIFICATION_NOT_FOUND."
    ),
)
async def get_notification(
    notification_id: uuid.UUID,
    user: CurrentUserDep,
    session: SessionDep,
) -> ApiResponse:
    notification = await notification_service.get_notification(session, user.id, notification_id)
    return ApiResponse.success(_notification_to_response(notification).model_dump(mode="json"))


@router.post(
    "/{notification_id}/read",
    summary="Пометить прочитанным",
    description="Идемпотентно: повторный вызов на уже прочитанном — no-op, 200.",
)
async def mark_read(
    notification_id: uuid.UUID,
    user: CurrentUserDep,
    session: SessionDep,
) -> ApiResponse:
    notification = await notification_service.mark_read(session, user.id, notification_id)
    await session.commit()
    return ApiResponse.success(_notification_to_response(notification).model_dump(mode="json"))


@router.post(
    "/read-all",
    summary="Пометить все прочитанными",
    description=(
        "Ставит read_at=now() только непрочитанным уведомлениям текущего пользователя "
        "(опционально только одной организации)."
    ),
)
async def mark_all_read(
    user: CurrentUserDep,
    session: SessionDep,
    organization_id: uuid.UUID | None = Query(None, description="Фильтр по организации"),
) -> ApiResponse:
    updated = await notification_service.mark_all_read(
        session,
        user.id,
        organization_id=organization_id,
    )
    await session.commit()
    return ApiResponse.success(ReadAllResponse(updated=updated).model_dump())
