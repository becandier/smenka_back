from datetime import datetime
from typing import Annotated

from pydantic import BaseModel, Field, StringConstraints, field_validator

from src.app.models.push_device import (
    MAX_TOKEN_LENGTH,
    MAX_USER_AGENT_LENGTH,
    PushApp,
    PushPlatform,
)


class PushConfigResponse(BaseModel):
    enabled: bool = Field(
        description=(
            "Push включён на сервере: заданы учётные данные Firebase и VAPID-ключ. "
            "false — клиент не предлагает подписку"
        )
    )
    web_vapid_key: str | None = Field(
        default=None,
        description=(
            "Публичный VAPID-ключ для getToken(vapidKey) в браузере; null при enabled=false"
        ),
    )


class PushDeviceCreate(BaseModel):
    token: Annotated[
        str,
        StringConstraints(strip_whitespace=True, min_length=1, max_length=MAX_TOKEN_LENGTH),
    ] = Field(description="FCM registration token из getToken()")
    app: PushApp = Field(description="Приложение: mobile — app.smenka.space, admin — админка")
    platform: PushPlatform = Field(description="Платформа клиента; пока только web")
    user_agent: str | None = Field(
        default=None,
        description=(
            f"User-Agent браузера для диагностики; длиннее {MAX_USER_AGENT_LENGTH} — обрезается"
        ),
    )

    @field_validator("user_agent")
    @classmethod
    def _trim_user_agent(cls, value: str | None) -> str | None:
        if value is None:
            return None
        value = value.strip()[:MAX_USER_AGENT_LENGTH]
        return value or None


class PushDeviceResponse(BaseModel):
    id: str
    app: PushApp
    platform: PushPlatform
    created_at: datetime
