"""Личные настройки уведомлений по организациям и группам событий (`notification_preferences`).

Opt-out модель хранения: отсутствие строки в `user_notification_preferences`
означает `enabled=True` и `disabled_groups=[]`. При выключении настройки строка
`Notification` не создаётся вовсе — поэтому отключаются одновременно и лента,
и push (`web_push`).
"""

import uuid
from collections.abc import Collection, Iterable, Mapping
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import and_, case, cast, func, literal, or_, select, tuple_
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session, joinedload

from src.app.core.access_catalog import LEVEL_VIEW, level_covers
from src.app.models.notification import TYPE_TO_GROUP, NotificationGroup
from src.app.models.notification_preference import UserNotificationPreference
from src.app.models.organization import MemberRole, Organization, OrganizationMember
from src.app.schemas.notification_preference import (
    NotificationOrgRole,
    NotificationPreferenceOrgOut,
)
from src.app.services.common import AccessError, profile_permissions
from src.app.services.organization import OrgError

ORDERED_GROUPS: tuple[NotificationGroup, ...] = tuple(NotificationGroup)
_OWNER_GROUPS: tuple[NotificationGroup, ...] = (
    NotificationGroup.manager_checklists,
    NotificationGroup.subscription,
)
_EMPLOYEE_GROUPS: tuple[NotificationGroup, ...] = (
    NotificationGroup.employee_checklists,
    NotificationGroup.employee_shifts,
    NotificationGroup.employee_tests,
    NotificationGroup.employee_adjustments,
    NotificationGroup.employee_penalties,
)
_CHECKLIST_VIEW_SECTION = "checklist_instances"


def normalize_disabled_groups(groups: Iterable[str]) -> list[str]:
    """Оставить только уникальные валидные `NotificationGroup` в каноническом порядке."""
    raw = set(groups)
    return [g.value for g in ORDERED_GROUPS if g.value in raw]


def available_groups_for_role(
    my_role: NotificationOrgRole,
    *,
    can_view_checklists: bool = False,
) -> list[NotificationGroup]:
    """Доступные группы уведомлений в фиксированном порядке таблицы домена."""
    if my_role == "owner":
        return list(_OWNER_GROUPS)
    if my_role == "admin":
        return list(ORDERED_GROUPS)
    if can_view_checklists:
        return [NotificationGroup.manager_checklists, *_EMPLOYEE_GROUPS]
    return list(_EMPLOYEE_GROUPS)


def resolve_role_and_groups(
    org: Organization,
    user_id: uuid.UUID,
    member: OrganizationMember | None,
) -> tuple[NotificationOrgRole, list[NotificationGroup]]:
    """Определить роль пользователя в организации и релевантные ей группы событий."""
    if org.owner_id == user_id:
        return "owner", available_groups_for_role("owner")
    if member is None:
        raise AccessError("FORBIDDEN", "Нет доступа к организации", 403)
    if member.role == MemberRole.admin:
        return "admin", available_groups_for_role("admin")
    can_view_checklists = level_covers(
        profile_permissions(member).get(_CHECKLIST_VIEW_SECTION),
        LEVEL_VIEW,
    )
    return "employee", available_groups_for_role(
        "employee",
        can_view_checklists=can_view_checklists,
    )


def build_preference_org_out(
    org: Organization,
    user_id: uuid.UUID,
    member: OrganizationMember | None,
    pref: UserNotificationPreference | None,
) -> NotificationPreferenceOrgOut:
    my_role, available_groups = resolve_role_and_groups(org, user_id, member)
    enabled = pref.enabled if pref is not None else True
    disabled = set(pref.disabled_groups) if pref is not None else set()
    groups = {group.value: (group.value not in disabled) for group in available_groups}
    return NotificationPreferenceOrgOut(
        organization_id=str(org.id),
        organization_name=org.name,
        my_role=my_role,
        enabled=enabled,
        available_groups=available_groups,
        groups=groups,
    )


def is_notification_allowed(
    *,
    organization_id: uuid.UUID | None,
    notification_type: str,
    pref: tuple[bool, Collection[str]] | None,
) -> bool:
    """Проверить разрешение создания уведомления по сохранённым настройкам.

    - `organization_id is None` → всегда True (персональные/платформенные не фильтруются).
    - `pref is None` → True (opt-out: строки нет = всё включено).
    - `enabled is False` → False.
    - неизвестный `notification_type` вне `TYPE_TO_GROUP` → fail-open при `enabled=True`.
    - проверка не зависит от `available_groups` (право получения уже проверил производитель).
    """
    if organization_id is None or pref is None:
        return True
    enabled, disabled_groups = pref
    if not enabled:
        return False
    group = TYPE_TO_GROUP.get(notification_type)
    if group is None:
        return True
    return group.value not in disabled_groups


async def is_notification_allowed_async(
    session: AsyncSession,
    *,
    user_id: uuid.UUID,
    organization_id: uuid.UUID | None,
    notification_type: str,
) -> bool:
    """Async-проверка для одиночного создания уведомления (`create_notification`)."""
    if organization_id is None:
        return True
    row = (
        await session.execute(
            select(
                UserNotificationPreference.enabled,
                UserNotificationPreference.disabled_groups,
            ).where(
                UserNotificationPreference.user_id == user_id,
                UserNotificationPreference.organization_id == organization_id,
            )
        )
    ).one_or_none()
    pref: tuple[bool, list[str]] | None = (row[0], row[1]) if row is not None else None
    return is_notification_allowed(
        organization_id=organization_id,
        notification_type=notification_type,
        pref=pref,
    )


async def load_preferences_batch_async(
    session: AsyncSession,
    pairs: set[tuple[uuid.UUID, uuid.UUID]],
) -> dict[tuple[uuid.UUID, uuid.UUID], tuple[bool, list[str]]]:
    """Один batch-запрос настроек по набору пар `(user_id, organization_id)` без N+1."""
    if not pairs:
        return {}
    org_ids = {org_id for _, org_id in pairs}
    if len(org_ids) == 1:
        [single_org_id] = org_ids
        condition = and_(
            UserNotificationPreference.organization_id == single_org_id,
            UserNotificationPreference.user_id.in_([uid for uid, _ in pairs]),
        )
    else:
        condition = tuple_(
            UserNotificationPreference.organization_id,
            UserNotificationPreference.user_id,
        ).in_([(org_id, uid) for uid, org_id in pairs])

    rows = (
        await session.execute(
            select(
                UserNotificationPreference.user_id,
                UserNotificationPreference.organization_id,
                UserNotificationPreference.enabled,
                UserNotificationPreference.disabled_groups,
            ).where(condition)
        )
    ).all()
    return {(row[0], row[1]): (row[2], row[3]) for row in rows}


def filter_allowed_user_ids_sync(
    session: Session,
    org_id: uuid.UUID,
    user_ids: Iterable[uuid.UUID],
    notification_type: str,
) -> list[uuid.UUID]:
    """Sync batch-фильтрация получателей внутри одной организации (Celery Beat, чек-листы)."""
    uid_list = list(user_ids)
    if not uid_list:
        return []
    rows = session.execute(
        select(
            UserNotificationPreference.user_id,
            UserNotificationPreference.enabled,
            UserNotificationPreference.disabled_groups,
        ).where(
            UserNotificationPreference.organization_id == org_id,
            UserNotificationPreference.user_id.in_(set(uid_list)),
        )
    ).all()
    prefs: dict[uuid.UUID, tuple[bool, list[str]]] = {row[0]: (row[1], row[2]) for row in rows}
    return [
        uid
        for uid in uid_list
        if is_notification_allowed(
            organization_id=org_id,
            notification_type=notification_type,
            pref=prefs.get(uid),
        )
    ]


async def list_user_notification_preferences(
    session: AsyncSession,
    user_id: uuid.UUID,
) -> list[NotificationPreferenceOrgOut]:
    """Настройки уведомлений пользователя по всем его активным организациям (1 запрос)."""
    rows = (
        await session.execute(
            select(Organization, OrganizationMember, UserNotificationPreference)
            .outerjoin(
                OrganizationMember,
                and_(
                    OrganizationMember.organization_id == Organization.id,
                    OrganizationMember.user_id == user_id,
                ),
            )
            .outerjoin(
                UserNotificationPreference,
                and_(
                    UserNotificationPreference.organization_id == Organization.id,
                    UserNotificationPreference.user_id == user_id,
                ),
            )
            .options(joinedload(OrganizationMember.access_profile))
            .where(
                Organization.is_deleted.is_(False),
                or_(
                    Organization.owner_id == user_id,
                    OrganizationMember.id.isnot(None),
                ),
            )
            .order_by(func.lower(Organization.name).asc(), Organization.id.asc())
        )
    ).all()
    return [build_preference_org_out(org, user_id, member, pref) for org, member, pref in rows]


def _merged_disabled_groups_sql_expr(groups: Mapping[NotificationGroup, bool]) -> Any:
    """SQL-выражение слияния частичного `groups` с существующим `disabled_groups` в БД.

    Вычисляется прямо в `ON CONFLICT DO UPDATE SET`, под блокировкой конфликтной
    строки PostgreSQL: параллельные PATCH двух разных тумблеров сериализуются на
    строке и не затирают изменения друг друга, а результат всегда нормализован
    в каноническом порядке `ORDERED_GROUPS` без дубликатов.
    """
    empty_arr = cast(literal([], type_=JSONB), JSONB)
    parts: list[Any] = []
    for group in ORDERED_GROUPS:
        single_arr = cast(literal([group.value], type_=JSONB), JSONB)
        if group in groups:
            if not groups[group]:
                parts.append(single_arr)
        else:
            parts.append(
                case(
                    (
                        UserNotificationPreference.disabled_groups.contains([group.value]),
                        single_arr,
                    ),
                    else_=empty_arr,
                )
            )
    expr: Any = empty_arr
    for part in parts:
        expr = expr.op("||")(part)
    return expr


async def update_user_notification_preference(
    session: AsyncSession,
    user_id: uuid.UUID,
    organization_id: uuid.UUID,
    *,
    enabled: bool | None = None,
    groups: Mapping[NotificationGroup, bool] | None = None,
) -> NotificationPreferenceOrgOut:
    """Частичное обновление настроек уведомлений пользователя для организации.

    Не блокируется неактивной подпиской (`SUBSCRIPTION_INACTIVE`). Допускаются
    только владелец или участник активной организации (`super_admin` без членства/
    владения получает `403 FORBIDDEN`). Не коммитит — коммитит вызывающий роутер.
    """
    org = (
        await session.execute(
            select(Organization).where(
                Organization.id == organization_id,
                Organization.is_deleted.is_(False),
            )
        )
    ).scalar_one_or_none()
    if org is None:
        raise OrgError("ORG_NOT_FOUND", "Организация не найдена", 404)

    member: OrganizationMember | None = None
    if org.owner_id != user_id:
        member = (
            await session.execute(
                select(OrganizationMember)
                .options(joinedload(OrganizationMember.access_profile))
                .where(
                    OrganizationMember.organization_id == org.id,
                    OrganizationMember.user_id == user_id,
                )
            )
        ).scalar_one_or_none()
        if member is None:
            raise AccessError("FORBIDDEN", "Нет доступа к организации", 403)

    now = datetime.now(UTC)
    initial_enabled = enabled if enabled is not None else True
    initial_disabled = (
        normalize_disabled_groups(g.value for g, flag in groups.items() if not flag)
        if groups
        else []
    )

    update_set: dict[str, Any] = {"updated_at": now}
    if enabled is not None:
        update_set["enabled"] = enabled
    if groups:
        update_set["disabled_groups"] = _merged_disabled_groups_sql_expr(groups)

    stmt = (
        pg_insert(UserNotificationPreference)
        .values(
            id=uuid.uuid4(),
            user_id=user_id,
            organization_id=org.id,
            enabled=initial_enabled,
            disabled_groups=initial_disabled,
            created_at=now,
            updated_at=now,
        )
        .on_conflict_do_update(
            index_elements=[
                UserNotificationPreference.user_id,
                UserNotificationPreference.organization_id,
            ],
            set_=update_set,
        )
        .returning(UserNotificationPreference)
        .execution_options(populate_existing=True)
    )
    pref = (await session.execute(stmt)).scalar_one()
    return build_preference_org_out(org, user_id, member, pref)
