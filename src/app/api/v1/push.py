import uuid

from fastapi import APIRouter, Response

from src.app.api.deps import CurrentUserDep, SessionDep
from src.app.core import firebase
from src.app.schemas.base import ApiResponse
from src.app.schemas.push import PushConfigResponse, PushDeviceCreate, PushDeviceResponse
from src.app.services import push_device as push_device_service

router = APIRouter(prefix="/push", tags=["push"])


@router.get(
    "/config",
    summary="Настройки push",
    description=(
        "enabled=true, когда на сервере заданы учётные данные Firebase и VAPID-ключ; "
        "web_vapid_key — для getToken(vapidKey) в браузере."
    ),
)
async def get_push_config(user: CurrentUserDep) -> ApiResponse:
    enabled, vapid_key = firebase.web_push_config()
    return ApiResponse.success(
        PushConfigResponse(enabled=enabled, web_vapid_key=vapid_key).model_dump()
    )


@router.post(
    "/devices",
    status_code=201,
    summary="Зарегистрировать устройство",
    description=(
        "Upsert по token: новый токен — новое устройство; повтор тем же пользователем "
        "идемпотентен (тот же id, 201); токен другого пользователя переходит к текущему. "
        "У пользователя не больше 10 устройств: лишние с самым старым last_seen_at удаляются."
    ),
)
async def register_device(
    body: PushDeviceCreate,
    user: CurrentUserDep,
    session: SessionDep,
) -> ApiResponse:
    device = await push_device_service.register_device(
        session,
        user.id,
        token=body.token,
        app=body.app,
        platform=body.platform,
        user_agent=body.user_agent,
    )
    await session.commit()
    return ApiResponse.success(
        PushDeviceResponse(
            id=str(device.id),
            app=device.app,
            platform=device.platform,
            created_at=device.created_at,
        ).model_dump(mode="json")
    )


@router.delete(
    "/devices/{device_id}",
    status_code=204,
    response_class=Response,
    summary="Удалить устройство",
    description="Только своё устройство. Чужое или несуществующее — 404 PUSH_DEVICE_NOT_FOUND.",
)
async def delete_device(
    device_id: uuid.UUID,
    user: CurrentUserDep,
    session: SessionDep,
) -> Response:
    await push_device_service.delete_device(session, user.id, device_id)
    await session.commit()
    return Response(status_code=204)
