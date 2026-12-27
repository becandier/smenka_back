"""Учётки, заводимые админом организации (admin_created_accounts).

Владелец/админ организации заводит сотрудника целиком со своей стороны: имя,
опциональные логин/email, пароль (генерируется или задаётся явно) — без
самостоятельной регистрации и подтверждения email. Сброс пароля и смена логина
разрешены ТОЛЬКО для учёток, которые завела эта организация
(`users.created_by_org_id == org_id`) — иначе админ мог бы перехватить личный
аккаунт сотрудника, пришедшего по инвайту (см. backend.md, «Кто может менять
пароль»).
"""

import uuid

from sqlalchemy import ColumnElement, exists, func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from src.app.core.logging import get_logger
from src.app.core.security import generate_password, hash_password
from src.app.models.organization import MemberRole, Organization, OrganizationMember
from src.app.models.user import User
from src.app.services import entitlements, lockout
from src.app.services.access_profile import AccessProfileError, get_active_profile
from src.app.services.auth import get_user_by_email, normalize_email, revoke_all_refresh_tokens
from src.app.services.common import (
    AccessError,
    ensure_can_manage_member,
    ensure_permission,
    is_super_admin,
)
from src.app.services.organization import (
    OrgError,
    get_member,
    get_organization,
    normalize_display_name,
)
from src.app.services.organization_role import get_role

logger = get_logger(__name__)


async def _ensure_login_free(
    session: AsyncSession,
    login: str,
    *,
    exclude_user_id: uuid.UUID | None = None,
) -> None:
    conditions = [func.lower(User.login) == login.lower()]
    if exclude_user_id is not None:
        conditions.append(User.id != exclude_user_id)
    result = await session.execute(select(User.id).where(*conditions))
    if result.scalar_one_or_none() is not None:
        raise OrgError("LOGIN_TAKEN", "Логин уже занят", 409)


async def _ensure_email_free(session: AsyncSession, email: str) -> None:
    if await get_user_by_email(session, email) is not None:
        raise OrgError("EMAIL_TAKEN", "Email уже занят", 409)


def _ensure_managed_by_org(user: User, org_id: uuid.UUID) -> None:
    """Учётку может менять (пароль/логин) только организация, которая её завела."""
    if user.created_by_org_id != org_id:
        raise OrgError(
            "PASSWORD_RESET_NOT_ALLOWED",
            "Этой учётной записью управляет сам сотрудник",
            403,
        )


async def create_member(
    session: AsyncSession,
    org_id: uuid.UUID,
    actor_id: uuid.UUID,
    *,
    name: str,
    login: str | None,
    email: str | None,
    phone: str | None,
    password: str | None,
    role: str,
    role_id: uuid.UUID | None,
    display_name: str | None,
    access_profile_id: uuid.UUID | None = None,
) -> tuple[OrganizationMember, str]:
    """Завести сотрудника целиком со стороны организации.

    Возвращает (member, plain_password) — открытый пароль существует только в
    возврате этой функции и в ответе эндпоинта, нигде не сохраняется и не
    логируется.
    """
    org = await get_organization(session, org_id)
    # Владелец, admin-участник организации и super_admin (admin_grants_admin_
    # role) могут завести сотрудника с любой ролью, включая role=admin, и сразу
    # выдать профиль доступа. Обладатель профиля с `members:manage`
    # (access_profiles, п.7) заводит только employee без профиля.
    actor_is_full = await ensure_permission(session, org, actor_id, "members", "manage")
    role_enum = MemberRole(role)
    if (role_enum == MemberRole.admin or access_profile_id is not None) and not actor_is_full:
        raise AccessError(
            "FORBIDDEN",
            "Назначить роль admin или профиль доступа может только полный администратор",
            403,
        )
    await entitlements.require_active_subscription(session, org, actor_id)
    await entitlements.require_capacity(session, org, entitlements.LimitKind.employees)

    access_profile = None
    if access_profile_id is not None:
        if role_enum != MemberRole.employee:
            raise AccessProfileError(
                "ACCESS_PROFILE_REQUIRES_EMPLOYEE",
                "Профиль доступа назначается только сотруднику с ролью employee",
                409,
            )
        access_profile = await get_active_profile(session, org_id, access_profile_id)

    if login is not None:
        await _ensure_login_free(session, login)
    if email is not None:
        email = normalize_email(email)
        await _ensure_email_free(session, email)

    role_obj = None
    if role_id is not None:
        role_obj = await get_role(session, org_id, role_id)

    plain_password = password or generate_password()

    user = User(
        name=name,
        email=email,
        login=login,
        phone=phone,
        password_hash=hash_password(plain_password),
        # Код верификации слать некуда (email может отсутствовать) — учётка,
        # заведённая админом, всегда считается подтверждённой.
        is_verified=True,
        created_by_org_id=org_id,
    )
    session.add(user)
    try:
        await session.flush()
    except IntegrityError as exc:
        # Пред-проверки выше закрывают обычный случай; это — защита от гонки
        # двух параллельных запросов на один и тот же login/email.
        detail = str(exc.orig)
        if "uq_users_login_lower" in detail:
            raise OrgError("LOGIN_TAKEN", "Логин уже занят", 409) from exc
        if "ix_users_email" in detail or "uq_users_email_lower" in detail:
            raise OrgError("EMAIL_TAKEN", "Email уже занят", 409) from exc
        raise

    member = OrganizationMember(
        organization_id=org_id,
        user_id=user.id,
        role=role_enum,
        role_id=role_obj.id if role_obj is not None else None,
        access_profile_id=access_profile.id if access_profile is not None else None,
        display_name=normalize_display_name(display_name),
    )
    session.add(member)
    await session.flush()
    # Прямое присваивание вместо session.refresh(member, ["user", "custom_role"]):
    # оба объекта уже есть в памяти (только что созданы/получены выше) — refresh
    # добавил бы лишний round-trip в БД за тем, что уже известно.
    member.user = user
    member.custom_role = role_obj
    member.access_profile = access_profile

    logger.info(
        "member_created_by_org",
        org_id=str(org_id),
        user_id=str(user.id),
        role=role_enum.value,
        has_login=login is not None,
        has_email=email is not None,
    )
    return member, plain_password


async def reset_password(
    session: AsyncSession,
    org_id: uuid.UUID,
    actor_id: uuid.UUID,
    target_user_id: uuid.UUID,
    password: str | None,
) -> tuple[OrganizationMember, str]:
    """Сбросить пароль сотруднику, учётку которого завела эта организация.

    Возвращает (member, plain_password) — member.user несёт login/email для
    ответа эндпоинта. Отзывает все refresh-токены пользователя и сбрасывает
    счётчик lockout по его идентификаторам (login/email).
    """
    org = await get_organization(session, org_id)
    actor_is_full = await ensure_permission(session, org, actor_id, "members", "manage")
    member = await get_member(session, org_id, target_user_id)
    ensure_can_manage_member(member, actor_is_full_admin=actor_is_full)
    await entitlements.require_active_subscription(session, org, actor_id)
    user = member.user
    _ensure_managed_by_org(user, org_id)

    plain_password = password or generate_password()
    user.password_hash = hash_password(plain_password)
    await session.flush()

    await revoke_all_refresh_tokens(session, user.id)

    if user.login:
        await lockout.reset(user.login)
    if user.email:
        await lockout.reset(user.email)

    logger.info("member_password_reset", org_id=str(org_id), user_id=str(user.id))
    return member, plain_password


async def apply_login_update(
    session: AsyncSession,
    member: OrganizationMember,
    new_login: str,
) -> OrganizationMember:
    """Сменить логин уже загруженному участнику. Прав НЕ проверяет и НЕ фетчит
    `member` заново — вызывающий код (`PATCH .../members/{user_id}`) авторизует
    и загружает участника один раз на весь partial-запрос (см.
    `organization.apply_display_name_update` — тот же мотив).

    Разрешено только для учётки, которую завела ЭТА организация
    (`_ensure_managed_by_org`) — это правило владения проверяется здесь, а не
    в эндпоинте, т.к. оно специфично для admin_created_accounts, а не общее
    для org-ресурсов.
    """
    user = member.user
    _ensure_managed_by_org(user, member.organization_id)

    await _ensure_login_free(session, new_login, exclude_user_id=user.id)
    user.login = new_login
    try:
        await session.flush()
    except IntegrityError as exc:
        raise OrgError("LOGIN_TAKEN", "Логин уже занят", 409) from exc

    logger.info("member_login_updated", org_id=str(member.organization_id), user_id=str(user.id))
    return member


def _escape_like(value: str) -> str:
    """Экранировать спецсимволы LIKE/ILIKE (`\\`, `%`, `_`) под `escape="\\"`."""
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _visible_user_condition(org: Organization, actor_id: uuid.UUID) -> ColumnElement[bool]:
    """Межтенантная граница видимости кандидатов для не-`super_admin` актора.

    Пользователь виден, если выполняется хотя бы одно условие:
    - его учётку создала целевая организация (`users.created_by_org_id == org.id`);
    - он состоит в `organization_members` или является `owner_id` другой активной
      (`is_deleted = false`, `other_org.id != org.id`) организации, в которой
      `actor_id` — полный администратор (`owner_id == actor_id` или запись
      `organization_members` с `role == admin`).
    """
    other_org = aliased(Organization)
    actor_membership = aliased(OrganizationMember)
    candidate_membership = aliased(OrganizationMember)

    in_other_org_as_member = exists(
        select(1)
        .select_from(candidate_membership)
        .join(other_org, other_org.id == candidate_membership.organization_id)
        .where(
            candidate_membership.user_id == User.id,
            other_org.is_deleted.is_(False),
            other_org.id != org.id,
            or_(
                other_org.owner_id == actor_id,
                exists(
                    select(1)
                    .select_from(actor_membership)
                    .where(
                        actor_membership.organization_id == other_org.id,
                        actor_membership.user_id == actor_id,
                        actor_membership.role == MemberRole.admin,
                    )
                ),
            ),
        )
    )

    other_org_for_owner = aliased(Organization)
    actor_membership_for_owner = aliased(OrganizationMember)
    in_other_org_as_owner = exists(
        select(1)
        .select_from(other_org_for_owner)
        .where(
            other_org_for_owner.owner_id == User.id,
            other_org_for_owner.is_deleted.is_(False),
            other_org_for_owner.id != org.id,
            or_(
                other_org_for_owner.owner_id == actor_id,
                exists(
                    select(1)
                    .select_from(actor_membership_for_owner)
                    .where(
                        actor_membership_for_owner.organization_id == other_org_for_owner.id,
                        actor_membership_for_owner.user_id == actor_id,
                        actor_membership_for_owner.role == MemberRole.admin,
                    )
                ),
            ),
        )
    )

    return or_(
        User.created_by_org_id == org.id,
        in_other_org_as_member,
        in_other_org_as_owner,
    )


async def _is_user_visible_for_attach(
    session: AsyncSession,
    org: Organization,
    actor_id: uuid.UUID,
    target_user_id: uuid.UUID,
) -> bool:
    """Серверная проверка границы видимости для `attach_member` (единое правило с
    `list_attach_candidates`)."""
    result = await session.execute(
        select(User.id).where(
            User.id == target_user_id,
            _visible_user_condition(org, actor_id),
        )
    )
    return result.scalar_one_or_none() is not None


async def list_attach_candidates(
    session: AsyncSession,
    org_id: uuid.UUID,
    actor_id: uuid.UUID,
    *,
    search: str | None = None,
    limit: int = 20,
    offset: int = 0,
) -> tuple[list[User], int]:
    """Список существующих пользователей, доступных актору для привязки в `org_id`.

    Read-only операция — подпиской не блокируется. Исключает владельца целевой
    организации (`org.owner_id`) и уже состоящих в ней участников.
    """
    org = await get_organization(session, org_id)
    await ensure_permission(session, org, actor_id, "members", "manage")

    target_membership = aliased(OrganizationMember)
    already_in_org = exists(
        select(1)
        .select_from(target_membership)
        .where(
            target_membership.organization_id == org.id,
            target_membership.user_id == User.id,
        )
    )

    conditions: list[ColumnElement[bool]] = [
        User.id != org.owner_id,
        ~already_in_org,
    ]
    if not await is_super_admin(session, actor_id):
        conditions.append(_visible_user_condition(org, actor_id))

    if search is not None:
        search_trimmed = search.strip()
        if search_trimmed:
            pattern = f"%{_escape_like(search_trimmed)}%"
            conditions.append(
                or_(
                    User.name.ilike(pattern, escape="\\"),
                    User.email.ilike(pattern, escape="\\"),
                    User.login.ilike(pattern, escape="\\"),
                )
            )

    count_query = select(func.count()).select_from(User).where(*conditions)
    total = (await session.execute(count_query)).scalar_one()

    query = (
        select(User)
        .where(*conditions)
        .order_by(func.lower(User.name).asc(), User.id.asc())
        .limit(limit)
        .offset(offset)
    )
    users = list((await session.execute(query)).scalars().all())
    return users, total


async def attach_member(
    session: AsyncSession,
    org_id: uuid.UUID,
    actor_id: uuid.UUID,
    *,
    user_id: uuid.UUID,
    role: str = "employee",
    role_id: uuid.UUID | None = None,
    access_profile_id: uuid.UUID | None = None,
    display_name: str | None = None,
) -> OrganizationMember:
    """Привязать существующего пользователя к организации напрямую (`attach_existing_member`).

    Порядок проверок по ADR-004: права и защита от эскалации (403) → активная
    подписка (402) → лимит сотрудников (402) → доменные проверки (профиль/роль/
    пользователь/инварианты/видимость/display_name). `users.created_by_org_id`
    не изменяется.
    """
    org = await get_organization(session, org_id)
    actor_is_full = await ensure_permission(session, org, actor_id, "members", "manage")
    role_enum = MemberRole(role)
    if (role_enum == MemberRole.admin or access_profile_id is not None) and not actor_is_full:
        raise AccessError(
            "FORBIDDEN",
            "Назначить роль admin или профиль доступа может только полный администратор",
            403,
        )

    await entitlements.require_active_subscription(session, org, actor_id)
    await entitlements.require_capacity(session, org, entitlements.LimitKind.employees)

    access_profile = None
    if access_profile_id is not None:
        if role_enum != MemberRole.employee:
            raise AccessProfileError(
                "ACCESS_PROFILE_REQUIRES_EMPLOYEE",
                "Профиль доступа назначается только сотруднику с ролью employee",
                409,
            )
        access_profile = await get_active_profile(session, org_id, access_profile_id)

    role_obj = None
    if role_id is not None:
        role_obj = await get_role(session, org_id, role_id)

    target_user_result = await session.execute(select(User).where(User.id == user_id))
    target_user = target_user_result.scalar_one_or_none()
    if target_user is None:
        raise OrgError("USER_NOT_FOUND", "Пользователь не найден", 404)

    # ADR-001: owner != member; владелец целевой org виден актору этой org,
    # поэтому проверяем до границы видимости.
    if target_user.id == org.owner_id:
        raise OrgError("OWNER_CANNOT_JOIN", "Владелец не может быть добавлен как участник", 400)

    # Текущий участник целевой org тоже известен актору с members:manage —
    # возвращаем 409 ALREADY_MEMBER, а не 404 USER_NOT_FOUND.
    existing = await session.execute(
        select(OrganizationMember.id).where(
            OrganizationMember.organization_id == org_id,
            OrganizationMember.user_id == target_user.id,
        )
    )
    if existing.scalar_one_or_none() is not None:
        raise OrgError("ALREADY_MEMBER", "Пользователь уже состоит в этой организации", 409)

    # Серверная проверка межтенантной изоляции: чужой пользователь вне области
    # видимости не-super_admin возвращает 404 USER_NOT_FOUND (существование
    # чужих аккаунтов не раскрывается).
    if not await is_super_admin(session, actor_id) and not await _is_user_visible_for_attach(
        session, org, actor_id, target_user.id
    ):
        raise OrgError("USER_NOT_FOUND", "Пользователь не найден", 404)

    normalized_display_name = normalize_display_name(display_name)

    member = OrganizationMember(
        organization_id=org_id,
        user_id=target_user.id,
        role=role_enum,
        role_id=role_obj.id if role_obj is not None else None,
        access_profile_id=access_profile.id if access_profile is not None else None,
        display_name=normalized_display_name,
    )
    session.add(member)
    try:
        await session.flush()
    except IntegrityError as exc:
        detail = str(exc.orig)
        if "uq_org_member" in detail:
            raise OrgError(
                "ALREADY_MEMBER", "Пользователь уже состоит в этой организации", 409
            ) from exc
        raise

    member.user = target_user
    member.custom_role = role_obj
    member.access_profile = access_profile

    logger.info(
        "member_attached",
        org_id=str(org_id),
        user_id=str(target_user.id),
        role=role_enum.value,
    )
    return member


__all__ = [
    "apply_login_update",
    "attach_member",
    "create_member",
    "list_attach_candidates",
    "reset_password",
]
