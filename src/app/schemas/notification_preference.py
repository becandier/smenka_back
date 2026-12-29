from typing import Literal, Self

from pydantic import BaseModel, Field, model_validator

from src.app.models.notification import NotificationGroup

NotificationOrgRole = Literal["owner", "admin", "employee"]


class NotificationPreferenceOrgOut(BaseModel):
    organization_id: str
    organization_name: str
    my_role: NotificationOrgRole
    enabled: bool = Field(description="Общий тумблер уведомлений от этой организации")
    available_groups: list[NotificationGroup] = Field(
        description="Группы событий, релевантные роли/правам пользователя в организации",
    )
    groups: dict[str, bool] = Field(
        description=(
            "Индивидуальные флаги групп ровно по ключам available_groups "
            "(независимо от общего флага enabled)"
        ),
    )


class NotificationPreferenceListResponse(BaseModel):
    items: list[NotificationPreferenceOrgOut]


class NotificationPreferenceUpdate(BaseModel):
    enabled: bool | None = None
    groups: dict[NotificationGroup, bool] | None = None

    @model_validator(mode="after")
    def _require_non_empty_update(self) -> Self:
        if self.enabled is None and not self.groups:
            raise ValueError("Необходимо передать enabled или непустой groups")
        return self
