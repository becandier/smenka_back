"""Фича notification_preferences: личные настройки уведомлений по организациям и группам."""

import asyncio
import uuid
from collections.abc import Generator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import patch

import pytest
from httpx import ASGITransport, AsyncClient, Response
from sqlalchemy import create_engine, event, func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session, sessionmaker

from src.app.core.database import get_session
from src.app.core.security import hash_password
from src.app.main import app
from src.app.models.access_profile import OrganizationAccessProfile
from src.app.models.checklist import (
    ChecklistInstance,
    ChecklistInstanceItem,
    ChecklistInstanceStatus,
    ChecklistTemplate,
    ChecklistTemplateItem,
    ChecklistType,
)
from src.app.models.checklist_notification import (
    ChecklistNotificationAnchor,
    ChecklistNotificationJob,
    ChecklistNotificationJobStatus,
    ChecklistNotificationRecipient,
    ChecklistNotificationRule,
)
from src.app.models.employee_test import (
    TestQuestion,
    TestQuestionOption,
    TestQuestionType,
    TestTemplate,
)
from src.app.models.notification import (
    TYPE_TO_GROUP,
    Notification,
    NotificationGroup,
    NotificationType,
)
from src.app.models.notification_preference import UserNotificationPreference
from src.app.models.organization import MemberRole, Organization, OrganizationMember
from src.app.models.organization_settings import OrganizationSettings
from src.app.models.shift import Shift, ShiftStatus
from src.app.models.subscription import Subscription, SubscriptionEvent, SubscriptionEventType
from src.app.models.user import User
from src.app.services import adjustment as adjustment_service
from src.app.services import employee_test as employee_test_service
from src.app.services import manual_shift as manual_shift_service
from src.app.services import notification as notification_service
from src.app.services import penalty as penalty_service
from src.app.services.checklist_notification import (
    FinalizedInstance,
    dispatch_due_jobs,
    notify_shift_checklists_incomplete,
)
from src.app.services.entitlements import GRACE_DAYS
from src.app.tasks.subscriptions import notify_subscription_status
from tests.conftest import TEST_DATABASE_URL_SYNC

PREFS_URL = "/api/v1/notifications/preferences"
PASSWORD = "Test1234"
NOW = datetime(2026, 12, 29, 10, 0, tzinfo=UTC)

ALL_GROUPS = [
    "manager_checklists",
    "subscription",
    "employee_checklists",
    "employee_shifts",
    "employee_tests",
    "employee_adjustments",
    "employee_penalties",
]
EMPLOYEE_ONLY_GROUPS = [
    "employee_checklists",
    "employee_shifts",
    "employee_tests",
    "employee_adjustments",
    "employee_penalties",
]


def _data(resp: Response) -> Any:
    body = resp.json()
    assert body["error"] is None, resp.text
    return body["data"]


def _err(resp: Response) -> str:
    body = resp.json()
    assert body["data"] is None, resp.text
    return str(body["error"]["code"])


async def _make_user(db: AsyncSession, email: str | None = None, name: str = "User") -> User:
    user = User(
        id=uuid.uuid4(),
        email=email or f"np-{uuid.uuid4().hex[:10]}@example.com",
        password_hash=hash_password(PASSWORD),
        name=name,
        is_verified=True,
    )
    db.add(user)
    await db.flush()
    return user


async def _login(client: AsyncClient, email: str) -> dict[str, str]:
    resp = await client.post(
        "/api/v1/auth/login",
        json={"email": email, "password": PASSWORD},
    )
    assert resp.status_code == 200, resp.text
    return {"Authorization": f"Bearer {resp.json()['data']['access_token']}"}


async def _make_org(
    db: AsyncSession,
    owner: User,
    name: str = "Кофейня",
    *,
    is_deleted: bool = False,
    org_id: uuid.UUID | None = None,
) -> Organization:
    org = Organization(
        id=org_id or uuid.uuid4(),
        name=name,
        owner_id=owner.id,
        is_deleted=is_deleted,
    )
    db.add(org)
    await db.flush()
    db.add(OrganizationSettings(organization_id=org.id, checklist_grace_minutes=0))
    await db.flush()
    return org


async def _add_member(
    db: AsyncSession,
    org: Organization,
    user: User,
    *,
    role: MemberRole = MemberRole.employee,
    permissions: dict[str, str] | None = None,
    profile_deleted: bool = False,
) -> OrganizationMember:
    profile_id = None
    if permissions is not None:
        profile = OrganizationAccessProfile(
            organization_id=org.id,
            name=f"P-{uuid.uuid4().hex[:6]}",
            permissions=permissions,
            is_deleted=profile_deleted,
        )
        db.add(profile)
        await db.flush()
        profile_id = profile.id
    member = OrganizationMember(
        organization_id=org.id,
        user_id=user.id,
        role=role,
        access_profile_id=profile_id,
    )
    db.add(member)
    await db.flush()
    return member


async def _set_pref(
    db: AsyncSession,
    user_id: uuid.UUID,
    org_id: uuid.UUID,
    *,
    enabled: bool = True,
    disabled_groups: list[str] | None = None,
) -> UserNotificationPreference:
    pref = UserNotificationPreference(
        user_id=user_id,
        organization_id=org_id,
        enabled=enabled,
        disabled_groups=disabled_groups or [],
    )
    db.add(pref)
    await db.flush()
    return pref


async def _list_notifs(
    db: AsyncSession,
    *,
    user_id: uuid.UUID | None = None,
    type_: str | None = None,
) -> list[Notification]:
    stmt = select(Notification)
    if user_id is not None:
        stmt = stmt.where(Notification.user_id == user_id)
    if type_ is not None:
        stmt = stmt.where(Notification.type == type_)
    return list((await db.execute(stmt)).scalars().all())


class TestDomainMapping:
    def test_covers_all_known_notification_types_and_groups(self) -> None:
        assert [g.value for g in NotificationGroup] == ALL_GROUPS
        assert len(NotificationType) == 9
        assert set(TYPE_TO_GROUP.keys()) == {t.value for t in NotificationType}
        assert set(TYPE_TO_GROUP.values()) == set(NotificationGroup)


class TestGetPreferences:
    async def test_requires_auth(self, client: AsyncClient) -> None:
        resp = await client.get(PREFS_URL)
        assert resp.status_code in (401, 403)

    async def test_user_without_organizations_returns_empty(
        self,
        client: AsyncClient,
        auth_headers: dict[str, str],
    ) -> None:
        resp = await client.get(PREFS_URL, headers=auth_headers)
        assert resp.status_code == 200
        assert _data(resp) == {"items": []}

    async def test_roles_profiles_defaults_and_sorting(
        self,
        client: AsyncClient,
        auth_headers: dict[str, str],
        verified_user: User,
        db_session: AsyncSession,
    ) -> None:
        foreign_owner = await _make_user(db_session)

        # Создаём организации вперемешку по регистру и с одинаковым именем (tie-break по id).
        org_owner = await _make_org(db_session, verified_user, "яблоко")
        org_admin = await _make_org(db_session, foreign_owner, "Альфа")
        await _add_member(db_session, org_admin, verified_user, role=MemberRole.admin)

        id_low = uuid.UUID("00000000-0000-0000-0000-000000000001")
        id_high = uuid.UUID("ffffffff-ffff-ffff-ffff-ffffffffffff")
        org_emp_plain = await _make_org(db_session, foreign_owner, "бета", org_id=id_high)
        await _add_member(db_session, org_emp_plain, verified_user, role=MemberRole.employee)

        org_emp_checklist_view = await _make_org(db_session, foreign_owner, "БЕТА", org_id=id_low)
        await _add_member(
            db_session,
            org_emp_checklist_view,
            verified_user,
            role=MemberRole.employee,
            permissions={"checklist_instances": "view"},
        )

        org_emp_other_profile = await _make_org(db_session, foreign_owner, "Гамма")
        await _add_member(
            db_session,
            org_emp_other_profile,
            verified_user,
            role=MemberRole.employee,
            permissions={"shifts": "view"},
        )

        org_emp_deleted_profile = await _make_org(db_session, foreign_owner, "Дельта")
        await _add_member(
            db_session,
            org_emp_deleted_profile,
            verified_user,
            role=MemberRole.employee,
            permissions={"checklist_instances": "view"},
            profile_deleted=True,
        )

        # Удалённая организация и чужая организация не должны попасть в выдачу.
        org_deleted = await _make_org(db_session, verified_user, "ААА Удалённая", is_deleted=True)
        assert org_deleted.is_deleted is True
        await _make_org(db_session, foreign_owner, "Чужая")
        await db_session.commit()

        resp = await client.get(PREFS_URL, headers=auth_headers)
        assert resp.status_code == 200
        items = _data(resp)["items"]

        # Сортировка: lower(name) ASC, id ASC ("альфа", "бета" low/high, "гамма", "дельта", ...).
        assert [item["organization_id"] for item in items] == [
            str(org_admin.id),
            str(org_emp_checklist_view.id),
            str(org_emp_plain.id),
            str(org_emp_other_profile.id),
            str(org_emp_deleted_profile.id),
            str(org_owner.id),
        ]

        by_id = {item["organization_id"]: item for item in items}

        # 1. admin — все 7 групп
        adm = by_id[str(org_admin.id)]
        assert adm["my_role"] == "admin"
        assert adm["enabled"] is True
        assert adm["available_groups"] == ALL_GROUPS
        assert adm["groups"] == dict.fromkeys(ALL_GROUPS, True)

        # 2. owner — только manager_checklists и subscription (ADR-001: owner != member)
        own = by_id[str(org_owner.id)]
        assert own["my_role"] == "owner"
        assert own["enabled"] is True
        assert own["available_groups"] == ["manager_checklists", "subscription"]
        assert own["groups"] == {"manager_checklists": True, "subscription": True}

        # 3. employee без профиля — 5 рабочих групп
        emp = by_id[str(org_emp_plain.id)]
        assert emp["my_role"] == "employee"
        assert emp["available_groups"] == EMPLOYEE_ONLY_GROUPS
        assert emp["groups"] == dict.fromkeys(EMPLOYEE_ONLY_GROUPS, True)

        # 4. employee с профилем checklist_instances:view — manager_checklists + 5 рабочих групп
        emp_cl = by_id[str(org_emp_checklist_view.id)]
        assert emp_cl["my_role"] == "employee"
        expected_cl_groups = ["manager_checklists", *EMPLOYEE_ONLY_GROUPS]
        assert emp_cl["available_groups"] == expected_cl_groups
        assert emp_cl["groups"] == dict.fromkeys(expected_cl_groups, True)

        # 5. employee с профилем без checklist_instances — только 5 рабочих групп
        emp_other = by_id[str(org_emp_other_profile.id)]
        assert emp_other["available_groups"] == EMPLOYEE_ONLY_GROUPS

        # 6. employee с удалённым профилем checklist_instances:view — профиль не действует
        emp_del = by_id[str(org_emp_deleted_profile.id)]
        assert emp_del["available_groups"] == EMPLOYEE_ONLY_GROUPS

    async def test_super_admin_does_not_see_foreign_organizations(
        self,
        client: AsyncClient,
        super_admin_headers: dict[str, str],
        super_admin_user: User,
        db_session: AsyncSession,
    ) -> None:
        other = await _make_user(db_session)
        await _make_org(db_session, other, "Чужая для суперадмина")
        own_org = await _make_org(db_session, super_admin_user, "Своя суперадмина")
        await db_session.commit()

        resp = await client.get(PREFS_URL, headers=super_admin_headers)
        assert resp.status_code == 200
        items = _data(resp)["items"]
        assert [item["organization_id"] for item in items] == [str(own_org.id)]


class TestPatchPreferences:
    async def test_lazy_create_partial_update_and_toggle_enabled_preserves_groups(
        self,
        client: AsyncClient,
        auth_headers: dict[str, str],
        verified_user: User,
        db_session: AsyncSession,
    ) -> None:
        owner = await _make_user(db_session)
        org = await _make_org(db_session, owner, "Кофейня Центр")
        await _add_member(db_session, org, verified_user, role=MemberRole.admin)
        await db_session.commit()

        # До первого PATCH строки в БД нет (ленивое создание).
        count_before = await db_session.scalar(
            select(func.count()).select_from(UserNotificationPreference)
        )
        assert count_before == 0

        # Первый PATCH создаёт строку, выключая subscription.
        r1 = await client.patch(
            f"{PREFS_URL}/{org.id}",
            headers=auth_headers,
            json={"groups": {"subscription": False}},
        )
        assert r1.status_code == 200
        d1 = _data(r1)
        assert d1["enabled"] is True
        assert d1["groups"]["subscription"] is False
        assert d1["groups"]["manager_checklists"] is True

        row1 = (
            await db_session.execute(
                select(UserNotificationPreference)
                .where(
                    UserNotificationPreference.user_id == verified_user.id,
                    UserNotificationPreference.organization_id == org.id,
                )
                .execution_options(populate_existing=True)
            )
        ).scalar_one()
        created_at = row1.created_at
        assert row1.disabled_groups == ["subscription"]

        # Второй частичный PATCH выключает две группы, не затирая subscription.
        r2 = await client.patch(
            f"{PREFS_URL}/{org.id}",
            headers=auth_headers,
            json={"groups": {"employee_penalties": False, "manager_checklists": False}},
        )
        assert r2.status_code == 200
        d2 = _data(r2)
        assert d2["groups"]["subscription"] is False
        assert d2["groups"]["manager_checklists"] is False
        assert d2["groups"]["employee_penalties"] is False
        assert d2["groups"]["employee_shifts"] is True

        # Проверяем нормализованный канонический порядок disabled_groups и сохранность created_at.
        row2 = (
            await db_session.execute(
                select(UserNotificationPreference)
                .where(UserNotificationPreference.id == row1.id)
                .execution_options(populate_existing=True)
            )
        ).scalar_one()
        assert row2.created_at == created_at
        assert row2.updated_at >= created_at
        assert row2.disabled_groups == [
            "manager_checklists",
            "subscription",
            "employee_penalties",
        ]

        # Выключение enabled=False сохраняет индивидуальные флаги groups в ответе и БД.
        r3 = await client.patch(
            f"{PREFS_URL}/{org.id}",
            headers=auth_headers,
            json={"enabled": False},
        )
        assert r3.status_code == 200
        d3 = _data(r3)
        assert d3["enabled"] is False
        assert d3["groups"]["subscription"] is False
        assert d3["groups"]["manager_checklists"] is False
        assert d3["groups"]["employee_penalties"] is False
        assert d3["groups"]["employee_tests"] is True

        # Повторное включение enabled=True возвращает ту же конфигурацию групп.
        r4 = await client.patch(
            f"{PREFS_URL}/{org.id}",
            headers=auth_headers,
            json={"enabled": True},
        )
        assert r4.status_code == 200
        d4 = _data(r4)
        assert d4["enabled"] is True
        assert d4["groups"]["subscription"] is False
        assert d4["groups"]["manager_checklists"] is False
        assert d4["groups"]["employee_penalties"] is False

        # Повторное включение одной группы не трогает остальные.
        r5 = await client.patch(
            f"{PREFS_URL}/{org.id}",
            headers=auth_headers,
            json={"groups": {"subscription": True}},
        )
        assert r5.status_code == 200
        d5 = _data(r5)
        assert d5["groups"]["subscription"] is True
        assert d5["groups"]["manager_checklists"] is False
        assert d5["groups"]["employee_penalties"] is False

    async def test_works_when_subscription_is_suspended(
        self,
        client: AsyncClient,
        db_session: AsyncSession,
    ) -> None:
        owner = await _make_user(db_session, "susp-owner@example.com")
        org = await _make_org(db_session, owner, "Suspended Org")
        db_session.add(
            Subscription(
                organization_id=org.id,
                plan_code="premium",
                status="active",
                current_period_start=datetime.now(UTC) - timedelta(days=60),
                current_period_end=datetime.now(UTC) - timedelta(days=GRACE_DAYS + 5),
            )
        )
        emp = await _make_user(db_session, "susp-emp@example.com")
        await _add_member(db_session, org, emp, role=MemberRole.admin)
        await db_session.commit()

        headers = await _login(client, "susp-emp@example.com")

        # Подтверждаем, что сама организация действительно в read-only (402 SUBSCRIPTION_INACTIVE).
        shift_resp = await client.post(
            "/api/v1/shifts/start",
            headers=headers,
            json={"organization_id": str(org.id)},
        )
        assert shift_resp.status_code == 402
        assert _err(shift_resp) == "SUBSCRIPTION_INACTIVE"

        # Настройки уведомлений работают без 402.
        patch_resp = await client.patch(
            f"{PREFS_URL}/{org.id}",
            headers=headers,
            json={"enabled": False, "groups": {"subscription": False}},
        )
        assert patch_resp.status_code == 200
        assert _data(patch_resp)["enabled"] is False
        assert _data(patch_resp)["groups"]["subscription"] is False

    async def test_errors_404_403_422_and_cascade(
        self,
        client: AsyncClient,
        auth_headers: dict[str, str],
        super_admin_headers: dict[str, str],
        verified_user: User,
        db_session: AsyncSession,
    ) -> None:
        other = await _make_user(db_session)
        foreign_org = await _make_org(db_session, other, "Чужая")
        deleted_org = await _make_org(db_session, verified_user, "Удалённая", is_deleted=True)
        own_org = await _make_org(db_session, verified_user, "Своя")
        await db_session.commit()

        # 404 ORG_NOT_FOUND — несуществующая и удалённая
        r_missing = await client.patch(
            f"{PREFS_URL}/{uuid.uuid4()}",
            headers=auth_headers,
            json={"enabled": False},
        )
        assert r_missing.status_code == 404
        assert _err(r_missing) == "ORG_NOT_FOUND"

        r_deleted = await client.patch(
            f"{PREFS_URL}/{deleted_org.id}",
            headers=auth_headers,
            json={"enabled": False},
        )
        assert r_deleted.status_code == 404
        assert _err(r_deleted) == "ORG_NOT_FOUND"

        # 403 FORBIDDEN — чужая организация (включая super_admin без членства/владения!)
        r_foreign = await client.patch(
            f"{PREFS_URL}/{foreign_org.id}",
            headers=auth_headers,
            json={"enabled": False},
        )
        assert r_foreign.status_code == 403
        assert _err(r_foreign) == "FORBIDDEN"

        r_super_foreign = await client.patch(
            f"{PREFS_URL}/{foreign_org.id}",
            headers=super_admin_headers,
            json={"enabled": False},
        )
        assert r_super_foreign.status_code == 403
        assert _err(r_super_foreign) == "FORBIDDEN"

        # 422 VALIDATION_ERROR — невалидный UUID, пустое тело, пустой groups, неизвестная группа
        r_bad_uuid = await client.patch(
            f"{PREFS_URL}/not-a-uuid",
            headers=auth_headers,
            json={"enabled": False},
        )
        assert r_bad_uuid.status_code == 422
        assert _err(r_bad_uuid) == "VALIDATION_ERROR"

        for bad_body in (
            {},
            {"groups": {}},
            {"enabled": None},
            {"groups": {"unknown_group": False}},
        ):
            r_422 = await client.patch(
                f"{PREFS_URL}/{own_org.id}",
                headers=auth_headers,
                json=bad_body,
            )
            assert r_422.status_code == 422, bad_body
            assert _err(r_422) == "VALIDATION_ERROR"

        # Каскадное удаление строки настроек при удалении организации
        ok = await client.patch(
            f"{PREFS_URL}/{own_org.id}",
            headers=auth_headers,
            json={"enabled": False},
        )
        assert ok.status_code == 200
        await db_session.delete(own_org)
        await db_session.commit()
        remaining = await db_session.scalar(
            select(func.count()).select_from(UserNotificationPreference)
        )
        assert remaining == 0


class TestConcurrentPatchUpsert:
    pytestmark = pytest.mark.db_real_commit

    async def test_two_concurrent_patches_do_not_conflict_or_overwrite_each_other(
        self,
        db_session: AsyncSession,
        test_session_factory: Any,
    ) -> None:
        owner = await _make_user(db_session, "race-owner@example.com")
        org = await _make_org(db_session, owner, "Race Org")
        admin = await _make_user(db_session, "race-admin@example.com")
        await _add_member(db_session, org, admin, role=MemberRole.admin)
        await db_session.commit()

        # Каждому параллельному запросу — своя независимая сессия БД (как в реальном проде).
        async def _override_get_session():
            async with test_session_factory() as s:
                yield s

        app.dependency_overrides[get_session] = _override_get_session
        try:
            async with AsyncClient(
                transport=ASGITransport(app=app),
                base_url="http://test",
            ) as race_client:
                headers = await _login(race_client, "race-admin@example.com")
                res_a, res_b = await asyncio.gather(
                    race_client.patch(
                        f"{PREFS_URL}/{org.id}",
                        headers=headers,
                        json={"groups": {"subscription": False}},
                    ),
                    race_client.patch(
                        f"{PREFS_URL}/{org.id}",
                        headers=headers,
                        json={"groups": {"employee_penalties": False}},
                    ),
                )
                assert res_a.status_code == 200, res_a.text
                assert res_b.status_code == 200, res_b.text

                final = _data(await race_client.get(PREFS_URL, headers=headers))["items"][0]
                assert final["groups"]["subscription"] is False
                assert final["groups"]["employee_penalties"] is False
                assert final["groups"]["employee_shifts"] is True
        finally:
            app.dependency_overrides.clear()


class TestAsyncFilteringAndRealServices:
    async def test_create_notification_unit_cases_including_unknown_type_and_null_org(
        self,
        db_session: AsyncSession,
    ) -> None:
        owner = await _make_user(db_session)
        org = await _make_org(db_session, owner)
        user = await _make_user(db_session)

        # 1. По умолчанию (строки нет) — создаётся.
        n1 = await notification_service.create_notification(
            db_session,
            user_id=user.id,
            organization_id=org.id,
            type=NotificationType.penalty_changed.value,
            title="Штраф 1",
        )
        assert n1 is not None

        # 2. Выключена employee_penalties — штраф подавляется, а другая группа проходит.
        pref = await _set_pref(
            db_session,
            user.id,
            org.id,
            enabled=True,
            disabled_groups=[NotificationGroup.employee_penalties.value],
        )
        suppressed_group = await notification_service.create_notification(
            db_session,
            user_id=user.id,
            organization_id=org.id,
            type=NotificationType.penalty_changed.value,
            title="Штраф подавлен",
        )
        assert suppressed_group is None

        allowed_other = await notification_service.create_notification(
            db_session,
            user_id=user.id,
            organization_id=org.id,
            type=NotificationType.shift_manual_changed.value,
            title="Смена разрешена",
        )
        assert allowed_other is not None

        # 3. Неизвестный тип: при enabled=True проходит (fail-open), при enabled=False подавляется.
        pref.disabled_groups = list(ALL_GROUPS)
        await db_session.flush()
        unknown_allowed = await notification_service.create_notification(
            db_session,
            user_id=user.id,
            organization_id=org.id,
            type="future_new_event",
            title="Будущее событие",
        )
        assert unknown_allowed is not None

        pref.enabled = False
        pref.disabled_groups = []
        await db_session.flush()
        suppressed_org = await notification_service.create_notification(
            db_session,
            user_id=user.id,
            organization_id=org.id,
            type="future_new_event",
            title="Будущее подавлено org",
        )
        assert suppressed_org is None

        # 4. organization_id=None — проходит всегда, даже при выключенной организации.
        personal = await notification_service.create_notification(
            db_session,
            user_id=user.id,
            organization_id=None,
            type=NotificationType.shift_manual_changed.value,
            title="Платформенное",
        )
        assert personal is not None

    async def test_real_services_penalty_adjustment_and_manual_shift(
        self,
        db_session: AsyncSession,
    ) -> None:
        owner = await _make_user(db_session)
        org = await _make_org(db_session, owner)
        db_session.add(
            Subscription(
                organization_id=org.id,
                plan_code="premium",
                status="active",
                current_period_start=NOW - timedelta(days=5),
                current_period_end=NOW + timedelta(days=25),
            )
        )
        emp = await _make_user(db_session)
        member = await _add_member(db_session, org, emp, role=MemberRole.employee)
        pref = await _set_pref(
            db_session,
            emp.id,
            org.id,
            enabled=True,
            disabled_groups=[
                NotificationGroup.employee_penalties.value,
                NotificationGroup.employee_adjustments.value,
                NotificationGroup.employee_shifts.value,
            ],
        )
        await db_session.flush()

        # Штраф, начисление и ручная смена создаются без ошибок, а уведомления подавлены.
        penalty = await penalty_service.create_penalty(
            db_session,
            org.id,
            owner.id,
            member_id=member.id,
            template_id=None,
            reason="Опоздание",
            amount_minor=50000,
            currency="RUB",
            shift_id=None,
            occurred_at=NOW - timedelta(hours=2),
            comment=None,
        )
        assert penalty.id is not None

        adj = await adjustment_service.create_adjustment(
            db_session,
            org.id,
            owner.id,
            member_id=member.id,
            amount_minor=100000,
            currency="RUB",
            reason="Премия",
            occurred_at=NOW - timedelta(hours=2),
            shift_id=None,
            comment=None,
        )
        assert adj.id is not None

        m_shift = await manual_shift_service.create_manual_shift(
            db_session,
            org.id,
            owner.id,
            user_id=emp.id,
            started_at=NOW - timedelta(hours=10),
            finished_at=NOW - timedelta(hours=4),
            work_location_id=None,
            work_schedule_id=None,
            pauses=[],
            note="Добавлено вручную",
        )
        assert m_shift.id is not None
        assert await _list_notifs(db_session, user_id=emp.id) == []

        # Включаем группы обратно — все 3 сервиса снова создают уведомления.
        pref.disabled_groups = []
        await db_session.flush()

        await penalty_service.create_penalty(
            db_session,
            org.id,
            owner.id,
            member_id=member.id,
            template_id=None,
            reason="Опоздание 2",
            amount_minor=30000,
            currency="RUB",
            shift_id=None,
            occurred_at=NOW - timedelta(hours=1),
            comment=None,
        )
        await adjustment_service.create_adjustment(
            db_session,
            org.id,
            owner.id,
            member_id=member.id,
            amount_minor=50000,
            currency="RUB",
            reason="Премия 2",
            occurred_at=NOW - timedelta(hours=1),
            shift_id=None,
            comment=None,
        )
        await manual_shift_service.create_manual_shift(
            db_session,
            org.id,
            owner.id,
            user_id=emp.id,
            started_at=NOW - timedelta(hours=20),
            finished_at=NOW - timedelta(hours=15),
            work_location_id=None,
            work_schedule_id=None,
            pauses=[],
            note="Вторая смена",
        )
        created = await _list_notifs(db_session, user_id=emp.id)
        assert {n.type for n in created} == {
            NotificationType.penalty_changed.value,
            NotificationType.payroll_adjustment_changed.value,
            NotificationType.shift_manual_changed.value,
        }

    async def test_bulk_employee_test_assign_filters_and_uses_single_batch_query(
        self,
        db_session: AsyncSession,
    ) -> None:
        owner = await _make_user(db_session)
        org = await _make_org(db_session, owner)
        emp_muted = await _make_user(db_session)
        emp_active = await _make_user(db_session)
        emp_org_disabled = await _make_user(db_session)

        m_muted = await _add_member(db_session, org, emp_muted)
        m_active = await _add_member(db_session, org, emp_active)
        m_org_off = await _add_member(db_session, org, emp_org_disabled)

        await _set_pref(
            db_session,
            emp_muted.id,
            org.id,
            disabled_groups=[NotificationGroup.employee_tests.value],
        )
        await _set_pref(db_session, emp_org_disabled.id, org.id, enabled=False)

        template = TestTemplate(
            organization_id=org.id,
            title="Техника безопасности",
            pass_threshold_percent=70,
            max_attempts=2,
        )
        db_session.add(template)
        await db_session.flush()
        question = TestQuestion(
            template_id=template.id,
            text="Вопрос 1",
            type=TestQuestionType.single_choice,
            points=1,
            position=0,
        )
        db_session.add(question)
        await db_session.flush()
        db_session.add_all(
            [
                TestQuestionOption(
                    question_id=question.id, text="Да", is_correct=True, position=0
                ),
                TestQuestionOption(
                    question_id=question.id, text="Нет", is_correct=False, position=1
                ),
            ]
        )
        await db_session.flush()

        pref_queries: list[str] = []

        def _count_pref_selects(_conn, _cursor, statement: str, *_rest) -> None:
            if (
                "user_notification_preferences" in statement
                and statement.lstrip().upper().startswith("SELECT")
            ):
                pref_queries.append(statement)

        sync_engine = db_session.bind.sync_engine  # type: ignore[union-attr]
        event.listen(sync_engine, "before_cursor_execute", _count_pref_selects)
        try:
            assignments, created, _ = await employee_test_service.assign_template(
                db_session,
                org.id,
                template.id,
                owner.id,
                member_ids=[m_muted.id, m_active.id, m_org_off.id],
                due_at=None,
            )
        finally:
            event.remove(sync_engine, "before_cursor_execute", _count_pref_selects)

        assert created == 3
        assert len(assignments) == 3
        # Строго 1 batch-запрос к user_notification_preferences на всю пачку (без N+1).
        assert len(pref_queries) == 1

        notifs = await _list_notifs(db_session, type_=NotificationType.test_assigned.value)
        assert [n.user_id for n in notifs] == [emp_active.id]


class TestChecklistNotificationFiltering:
    async def _setup_shift_with_job(
        self,
        db: AsyncSession,
        *,
        org: Organization,
        employee: User,
        recipient: ChecklistNotificationRecipient,
    ) -> tuple[Shift, ChecklistInstance, ChecklistNotificationJob]:
        tpl = ChecklistTemplate(
            organization_id=org.id,
            name="Открытие смены",
            type=ChecklistType.shift_start,
            is_required=True,
        )
        db.add(tpl)
        await db.flush()
        tpl_item = ChecklistTemplateItem(
            template_id=tpl.id,
            text="Проверить кассу",
            is_required=True,
            position=0,
        )
        db.add(tpl_item)
        rule = ChecklistNotificationRule(
            template_id=tpl.id,
            anchor=ChecklistNotificationAnchor.after_start,
            offset_minutes=15,
            recipient=recipient,
            position=0,
        )
        db.add(rule)
        shift = Shift(
            user_id=employee.id,
            organization_id=org.id,
            started_at=NOW - timedelta(minutes=30),
            status=ShiftStatus.active,
        )
        db.add(shift)
        await db.flush()
        instance = ChecklistInstance(
            shift_id=shift.id,
            template_id=tpl.id,
            name=tpl.name,
            type=tpl.type,
            is_required=True,
            status=ChecklistInstanceStatus.pending,
        )
        db.add(instance)
        await db.flush()
        db.add(
            ChecklistInstanceItem(
                instance_id=instance.id,
                text="Проверить кассу",
                is_required=True,
                position=0,
            )
        )
        job = ChecklistNotificationJob(
            organization_id=org.id,
            checklist_instance_id=instance.id,
            rule_id=rule.id,
            recipient=recipient,
            anchor=ChecklistNotificationAnchor.after_start,
            offset_minutes=15,
            due_at=NOW - timedelta(minutes=5),
            status=ChecklistNotificationJobStatus.pending,
        )
        db.add(job)
        await db.flush()
        return shift, instance, job

    async def test_r2_employee_disabled_employee_checklists_marks_job_skipped_no_recipients(
        self,
        db_session: AsyncSession,
    ) -> None:
        owner = await _make_user(db_session)
        org = await _make_org(db_session, owner)
        emp = await _make_user(db_session)
        await _add_member(db_session, org, emp)
        await _set_pref(
            db_session,
            emp.id,
            org.id,
            disabled_groups=[NotificationGroup.employee_checklists.value],
        )
        _, _, job = await self._setup_shift_with_job(
            db_session,
            org=org,
            employee=emp,
            recipient=ChecklistNotificationRecipient.employee,
        )

        stats = await db_session.run_sync(lambda s: dispatch_due_jobs(s, now=NOW))
        assert (stats.processed, stats.sent, stats.skipped, stats.notifications) == (1, 0, 1, 0)
        await db_session.refresh(job)
        assert job.status == ChecklistNotificationJobStatus.skipped
        assert job.skip_reason == "no_recipients"
        assert await _list_notifs(db_session) == []

    async def test_r2_managers_partial_and_all_disabled(
        self,
        db_session: AsyncSession,
    ) -> None:
        owner = await _make_user(db_session)
        org = await _make_org(db_session, owner)
        admin1 = await _make_user(db_session)
        admin2 = await _make_user(db_session)
        emp = await _make_user(db_session)
        await _add_member(db_session, org, admin1, role=MemberRole.admin)
        await _add_member(db_session, org, admin2, role=MemberRole.admin)
        await _add_member(db_session, org, emp, role=MemberRole.employee)

        # Сценарий A: admin1 выключил manager_checklists, owner и admin2 получают.
        await _set_pref(
            db_session,
            admin1.id,
            org.id,
            disabled_groups=[NotificationGroup.manager_checklists.value],
        )
        _, _, job1 = await self._setup_shift_with_job(
            db_session,
            org=org,
            employee=emp,
            recipient=ChecklistNotificationRecipient.managers,
        )

        stats1 = await db_session.run_sync(lambda s: dispatch_due_jobs(s, now=NOW))
        assert (stats1.processed, stats1.sent, stats1.skipped, stats1.notifications) == (
            1,
            1,
            0,
            2,
        )
        await db_session.refresh(job1)
        assert job1.status == ChecklistNotificationJobStatus.sent
        assert {n.user_id for n in await _list_notifs(db_session)} == {owner.id, admin2.id}

        # Сценарий B: все руководители отключили (owner — группу, admin2 — организацию целиком).
        await _set_pref(
            db_session,
            owner.id,
            org.id,
            disabled_groups=[NotificationGroup.manager_checklists.value],
        )
        await _set_pref(db_session, admin2.id, org.id, enabled=False)
        _, _, job2 = await self._setup_shift_with_job(
            db_session,
            org=org,
            employee=emp,
            recipient=ChecklistNotificationRecipient.managers,
        )

        stats2 = await db_session.run_sync(lambda s: dispatch_due_jobs(s, now=NOW))
        assert (stats2.processed, stats2.sent, stats2.skipped, stats2.notifications) == (
            1,
            0,
            1,
            0,
        )
        await db_session.refresh(job2)
        assert job2.status == ChecklistNotificationJobStatus.skipped
        assert job2.skip_reason == "no_recipients"

    async def test_r2_admin_in_two_orgs_disabled_org_b_receives_only_from_org_a(
        self,
        db_session: AsyncSession,
    ) -> None:
        owner_a = await _make_user(db_session)
        owner_b = await _make_user(db_session)
        org_a = await _make_org(db_session, owner_a, "Org A")
        org_b = await _make_org(db_session, owner_b, "Org B")

        shared_admin = await _make_user(db_session)
        emp_a = await _make_user(db_session)
        emp_b = await _make_user(db_session)
        await _add_member(db_session, org_a, shared_admin, role=MemberRole.admin)
        await _add_member(db_session, org_b, shared_admin, role=MemberRole.admin)
        await _add_member(db_session, org_a, emp_a)
        await _add_member(db_session, org_b, emp_b)

        await _set_pref(db_session, shared_admin.id, org_b.id, enabled=False)

        await self._setup_shift_with_job(
            db_session,
            org=org_a,
            employee=emp_a,
            recipient=ChecklistNotificationRecipient.managers,
        )
        await self._setup_shift_with_job(
            db_session,
            org=org_b,
            employee=emp_b,
            recipient=ChecklistNotificationRecipient.managers,
        )

        await db_session.run_sync(lambda s: dispatch_due_jobs(s, now=NOW))
        admin_notifs = await _list_notifs(db_session, user_id=shared_admin.id)
        assert [n.organization_id for n in admin_notifs] == [org_a.id]

    async def test_r3_notify_shift_checklists_incomplete_filters_managers(
        self,
        db_session: AsyncSession,
    ) -> None:
        owner = await _make_user(db_session)
        org = await _make_org(db_session, owner)
        admin = await _make_user(db_session)
        emp = await _make_user(db_session)
        await _add_member(db_session, org, admin, role=MemberRole.admin)
        await _add_member(db_session, org, emp)

        shift, instance, _ = await self._setup_shift_with_job(
            db_session,
            org=org,
            employee=emp,
            recipient=ChecklistNotificationRecipient.managers,
        )
        finalized = [
            FinalizedInstance(
                id=instance.id,
                name=instance.name,
                template_id=instance.template_id,
                created_at=NOW - timedelta(minutes=30),
            )
        ]

        # Админ отключил manager_checklists — получает только owner.
        await _set_pref(
            db_session,
            admin.id,
            org.id,
            disabled_groups=[NotificationGroup.manager_checklists.value],
        )
        sent1 = await db_session.run_sync(
            lambda s: notify_shift_checklists_incomplete(
                s,
                shift.id,
                finalized,
                finished_at=NOW,
                now=NOW,
            )
        )
        assert sent1 == 1
        notifs1 = await _list_notifs(
            db_session,
            type_=NotificationType.checklist_incomplete.value,
        )
        assert [n.user_id for n in notifs1] == [owner.id]

        # Owner тоже выключает организацию (enabled=False) — возвращается 0 без ошибок.
        await _set_pref(db_session, owner.id, org.id, enabled=False)
        sent2 = await db_session.run_sync(
            lambda s: notify_shift_checklists_incomplete(
                s,
                shift.id,
                finalized,
                finished_at=NOW,
                now=NOW,
            )
        )
        assert sent2 == 0
        notifs2 = await _list_notifs(
            db_session,
            type_=NotificationType.checklist_incomplete.value,
        )
        assert len(notifs2) == 1


sync_test_engine = create_engine(TEST_DATABASE_URL_SYNC, echo=False)
sync_test_session_factory = sessionmaker(sync_test_engine, expire_on_commit=False)


@contextmanager
def _get_sync_test_session() -> Generator[Session]:
    session = sync_test_session_factory()
    try:
        yield session
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


class TestSubscriptionTaskFiltering:
    pytestmark = pytest.mark.db_real_commit

    async def test_partial_and_total_suppression_preserves_subscription_lifecycle(
        self,
        db_session: AsyncSession,
    ) -> None:
        now = datetime.now(UTC)

        # Организация 1 (expiring через 3 дня): админ выключил subscription, owner получает.
        owner1 = await _make_user(db_session, "sub-o1@example.com")
        admin1 = await _make_user(db_session, "sub-a1@example.com")
        org1 = await _make_org(db_session, owner1, "Expiring Partial")
        await _add_member(db_session, org1, admin1, role=MemberRole.admin)
        sub1 = Subscription(
            organization_id=org1.id,
            plan_code="premium",
            status="trialing",
            trial_ends_at=now + timedelta(days=2, hours=12),
        )
        db_session.add(sub1)
        await _set_pref(
            db_session,
            admin1.id,
            org1.id,
            disabled_groups=[NotificationGroup.subscription.value],
        )

        # Организация 2 (expiring): отключили ВСЕ (owner — группу, admin — enabled=False).
        owner2 = await _make_user(db_session, "sub-o2@example.com")
        admin2 = await _make_user(db_session, "sub-a2@example.com")
        org2 = await _make_org(db_session, owner2, "Expiring Muted")
        await _add_member(db_session, org2, admin2, role=MemberRole.admin)
        sub2 = Subscription(
            organization_id=org2.id,
            plan_code="premium",
            status="trialing",
            trial_ends_at=now + timedelta(days=2, hours=12),
        )
        db_session.add(sub2)
        await _set_pref(
            db_session,
            owner2.id,
            org2.id,
            disabled_groups=[NotificationGroup.subscription.value],
        )
        await _set_pref(db_session, admin2.id, org2.id, enabled=False)

        # Организация 3 (suspended): отключили ВСЕ, но auto_suspended и сентинел 0 пишутся.
        owner3 = await _make_user(db_session, "sub-o3@example.com")
        admin3 = await _make_user(db_session, "sub-a3@example.com")
        org3 = await _make_org(db_session, owner3, "Suspended Muted")
        await _add_member(db_session, org3, admin3, role=MemberRole.admin)
        sub3 = Subscription(
            organization_id=org3.id,
            plan_code="premium",
            status="active",
            current_period_start=now - timedelta(days=45),
            current_period_end=now - timedelta(days=GRACE_DAYS + 2),
        )
        db_session.add(sub3)
        await _set_pref(
            db_session,
            owner3.id,
            org3.id,
            disabled_groups=[NotificationGroup.subscription.value],
        )
        await _set_pref(
            db_session,
            admin3.id,
            org3.id,
            disabled_groups=[NotificationGroup.subscription.value],
        )
        await db_session.commit()

        with patch("src.app.tasks.subscriptions.get_sync_session", _get_sync_test_session):
            notify_subscription_status()

        # Уведомление создано ТОЛЬКО для owner1.
        all_notifs = await _list_notifs(db_session)
        assert [(n.user_id, n.organization_id, n.type) for n in all_notifs] == [
            (owner1.id, org1.id, NotificationType.subscription_expiring.value)
        ]

        # Жизненный цикл подписок org2 и org3 НЕ сломан подавлением уведомлений.
        await db_session.refresh(sub1)
        await db_session.refresh(sub2)
        await db_session.refresh(sub3)
        assert sub1.last_expiry_notice_days == 3
        assert sub2.last_expiry_notice_days == 3
        assert sub3.last_expiry_notice_days == 0

        events = (
            (
                await db_session.execute(
                    select(SubscriptionEvent).where(SubscriptionEvent.organization_id == org3.id)
                )
            )
            .scalars()
            .all()
        )
        assert [e.type for e in events] == [SubscriptionEventType.auto_suspended.value]
