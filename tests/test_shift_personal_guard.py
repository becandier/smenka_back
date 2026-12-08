# tests/test_shift_personal_guard.py
"""shift_personal_guard: персональная смена участника организации — только явно.

`POST /api/v1/shifts/start` без `organization_id` от участника хотя бы одной
неудалённой организации требует `personal_confirmed=true`, иначе
409 `PERSONAL_SHIFT_NOT_CONFIRMED`; `organization_id` + `personal_confirmed=true`
→ 422 `VALIDATION_ERROR` (docs/tasks/shift_personal_guard/backend.md).
"""

import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from src.app.core.security import hash_password
from src.app.main import app
from src.app.models.organization import MemberRole, Organization, OrganizationMember
from src.app.models.organization_settings import OrganizationSettings
from src.app.models.shift import Shift, ShiftStatus
from src.app.models.user import User

START_URL = "/api/v1/shifts/start"
PASSWORD = "Test1234"
NOT_CONFIRMED_MESSAGE = (
    "Вы состоите в организации — выберите её на экране смены. Персональную смену можно "
    "начать кнопкой «Начать персональную смену»; если такой кнопки нет — обновите "
    "приложение."
)


async def _make_user(db_session: AsyncSession, email: str) -> User:
    user = User(
        id=uuid.uuid4(),
        email=email,
        password_hash=hash_password(PASSWORD),
        name=email.split("@")[0],
        is_verified=True,
    )
    db_session.add(user)
    await db_session.commit()
    return user


async def _login(client: AsyncClient, email: str) -> dict[str, str]:
    resp = await client.post("/api/v1/auth/login", json={"email": email, "password": PASSWORD})
    assert resp.status_code == 200, resp.text
    return {"Authorization": f"Bearer {resp.json()['data']['access_token']}"}


async def _make_org(
    db_session: AsyncSession,
    owner: User,
    *,
    is_deleted: bool = False,
) -> Organization:
    org = Organization(name="Guard Org", owner_id=owner.id, is_deleted=is_deleted)
    db_session.add(org)
    await db_session.flush()
    db_session.add(OrganizationSettings(organization_id=org.id, geo_check_enabled=False))
    await db_session.commit()
    return org


async def _add_member(
    db_session: AsyncSession,
    org: Organization,
    user: User,
    role: MemberRole = MemberRole.employee,
) -> None:
    db_session.add(OrganizationMember(organization_id=org.id, user_id=user.id, role=role))
    await db_session.commit()


async def _shift_count(db_session: AsyncSession, user_id: uuid.UUID) -> int:
    result = await db_session.execute(
        select(func.count()).select_from(Shift).where(Shift.user_id == user_id)
    )
    return result.scalar_one()


async def _shift_status(db_session: AsyncSession, shift_id: uuid.UUID) -> ShiftStatus:
    # Свежий запрос (с autoflush), а не атрибут закэшированного объекта: тестовый
    # клиент делит сессию с приложением, так что любой незакоммиченный авто-финиш
    # отклонённого запроса здесь тоже был бы виден.
    result = await db_session.execute(select(Shift.status).where(Shift.id == shift_id))
    return result.scalar_one()


def _error(resp: Any) -> dict[str, Any]:
    body = resp.json()
    assert body["data"] is None
    error: dict[str, Any] = body["error"]
    return error


@pytest.fixture
async def owner(db_session: AsyncSession) -> User:
    return await _make_user(db_session, "guard-owner@example.com")


@pytest.fixture
async def org(db_session: AsyncSession, owner: User) -> Organization:
    return await _make_org(db_session, owner)


@pytest.fixture
async def employee(db_session: AsyncSession, org: Organization) -> User:
    user = await _make_user(db_session, "guard-employee@example.com")
    await _add_member(db_session, org, user, MemberRole.employee)
    return user


@pytest.fixture
async def employee_headers(client: AsyncClient, employee: User) -> dict[str, str]:
    return await _login(client, employee.email)


class TestMemberNeedsConfirmation:
    @pytest.mark.parametrize(
        "body",
        [None, {}, {"personal_confirmed": False}, {"organization_id": None}],
        ids=["no_body", "empty", "explicit_false", "null_org"],
    )
    async def test_employee_without_flag_rejected(
        self,
        client: AsyncClient,
        db_session: AsyncSession,
        employee: User,
        employee_headers: dict[str, str],
        body: dict[str, Any] | None,
    ) -> None:
        if body is None:
            resp = await client.post(START_URL, headers=employee_headers)
        else:
            resp = await client.post(START_URL, headers=employee_headers, json=body)

        assert resp.status_code == 409, resp.text
        error = _error(resp)
        assert error["code"] == "PERSONAL_SHIFT_NOT_CONFIRMED"
        assert error["message"] == NOT_CONFIRMED_MESSAGE
        assert error["validation"] is None
        assert await _shift_count(db_session, employee.id) == 0

    async def test_admin_member_without_flag_rejected(
        self,
        client: AsyncClient,
        db_session: AsyncSession,
        org: Organization,
    ) -> None:
        admin = await _make_user(db_session, "guard-admin@example.com")
        await _add_member(db_session, org, admin, MemberRole.admin)
        headers = await _login(client, admin.email)

        resp = await client.post(START_URL, headers=headers, json={})

        assert resp.status_code == 409, resp.text
        assert _error(resp)["code"] == "PERSONAL_SHIFT_NOT_CONFIRMED"
        assert await _shift_count(db_session, admin.id) == 0

    async def test_member_of_deleted_and_active_org_rejected(
        self,
        client: AsyncClient,
        db_session: AsyncSession,
        owner: User,
        org: Organization,
    ) -> None:
        """Одной живой организации достаточно, даже если вторая удалена."""
        user = await _make_user(db_session, "guard-mixed@example.com")
        deleted_org = await _make_org(db_session, owner, is_deleted=True)
        await _add_member(db_session, deleted_org, user)
        await _add_member(db_session, org, user)
        headers = await _login(client, user.email)

        resp = await client.post(START_URL, headers=headers, json={})

        assert resp.status_code == 409, resp.text
        assert _error(resp)["code"] == "PERSONAL_SHIFT_NOT_CONFIRMED"

    async def test_employee_with_flag_starts_personal_shift(
        self,
        client: AsyncClient,
        db_session: AsyncSession,
        employee: User,
        employee_headers: dict[str, str],
    ) -> None:
        resp = await client.post(
            START_URL, headers=employee_headers, json={"personal_confirmed": True}
        )

        assert resp.status_code == 201, resp.text
        data = resp.json()["data"]
        assert data["organization_id"] is None
        assert data["status"] == "active"
        assert await _shift_count(db_session, employee.id) == 1

    async def test_check_precedes_shift_already_active(
        self,
        client: AsyncClient,
        employee_headers: dict[str, str],
    ) -> None:
        """Участник без флага получает PERSONAL_SHIFT_NOT_CONFIRMED даже при уже
        активной персональной смене; с флагом — прежний SHIFT_ALREADY_ACTIVE."""
        first = await client.post(
            START_URL, headers=employee_headers, json={"personal_confirmed": True}
        )
        assert first.status_code == 201, first.text

        without_flag = await client.post(START_URL, headers=employee_headers, json={})
        assert without_flag.status_code == 409
        assert _error(without_flag)["code"] == "PERSONAL_SHIFT_NOT_CONFIRMED"

        with_flag = await client.post(
            START_URL, headers=employee_headers, json={"personal_confirmed": True}
        )
        assert with_flag.status_code == 409
        assert _error(with_flag)["code"] == "SHIFT_ALREADY_ACTIVE"

    async def test_rejected_start_does_not_auto_finish_stale_shifts(
        self,
        client: AsyncClient,
        db_session: AsyncSession,
        org: Organization,
        employee: User,
        employee_headers: dict[str, str],
    ) -> None:
        """Отказ — до побочных эффектов: inline авто-финиш просроченной орг-смены
        (`_auto_finish_stale_for_user`) не отрабатывает. Вторая половина — контроль:
        подтверждённый старт тот же авто-финиш запускает, значит сценарий его
        действительно провоцирует."""
        now = datetime.now(UTC)
        stale = Shift(
            user_id=employee.id,
            organization_id=org.id,
            started_at=now - timedelta(hours=10),
            scheduled_start_at=now - timedelta(hours=10),
            scheduled_end_at=now - timedelta(hours=1),
            status=ShiftStatus.active,
        )
        db_session.add(stale)
        await db_session.commit()

        rejected = await client.post(START_URL, headers=employee_headers, json={})
        assert rejected.status_code == 409
        assert _error(rejected)["code"] == "PERSONAL_SHIFT_NOT_CONFIRMED"
        assert await _shift_status(db_session, stale.id) == ShiftStatus.active
        assert await _shift_count(db_session, employee.id) == 1

        confirmed = await client.post(
            START_URL, headers=employee_headers, json={"personal_confirmed": True}
        )
        assert confirmed.status_code == 201, confirmed.text
        assert await _shift_status(db_session, stale.id) == ShiftStatus.finished


class TestRuleDoesNotApply:
    @pytest.mark.parametrize(
        "body",
        [None, {}, {"personal_confirmed": True}],
        ids=["no_body", "empty", "flag_true"],
    )
    async def test_non_member_starts_personal_shift(
        self,
        client: AsyncClient,
        auth_headers: dict[str, str],
        body: dict[str, Any] | None,
    ) -> None:
        if body is None:
            resp = await client.post(START_URL, headers=auth_headers)
        else:
            resp = await client.post(START_URL, headers=auth_headers, json=body)

        assert resp.status_code == 201, resp.text
        assert resp.json()["data"]["organization_id"] is None

    async def test_membership_only_in_deleted_org_ignored(
        self,
        client: AsyncClient,
        db_session: AsyncSession,
        owner: User,
    ) -> None:
        user = await _make_user(db_session, "guard-ex-member@example.com")
        deleted_org = await _make_org(db_session, owner, is_deleted=True)
        await _add_member(db_session, deleted_org, user)
        headers = await _login(client, user.email)

        resp = await client.post(START_URL, headers=headers, json={})

        assert resp.status_code == 201, resp.text
        assert resp.json()["data"]["organization_id"] is None

    async def test_owner_not_member_starts_personal_shift(
        self,
        client: AsyncClient,
        owner: User,
        org: Organization,
    ) -> None:
        """Owner != Member (ADR-001): владение организацией под правило не попадает."""
        headers = await _login(client, owner.email)

        resp = await client.post(START_URL, headers=headers, json={})

        assert resp.status_code == 201, resp.text
        assert resp.json()["data"]["organization_id"] is None

    @pytest.mark.parametrize(
        "extra",
        [{}, {"personal_confirmed": False}],
        ids=["flag_absent", "flag_false"],
    )
    async def test_org_shift_unchanged(
        self,
        client: AsyncClient,
        org: Organization,
        employee_headers: dict[str, str],
        extra: dict[str, Any],
    ) -> None:
        resp = await client.post(
            START_URL,
            headers=employee_headers,
            json={"organization_id": str(org.id), **extra},
        )

        assert resp.status_code == 201, resp.text
        assert resp.json()["data"]["organization_id"] == str(org.id)


class TestFlagWithOrganization:
    async def test_flag_with_organization_is_validation_error(
        self,
        client: AsyncClient,
        db_session: AsyncSession,
        org: Organization,
        employee: User,
        employee_headers: dict[str, str],
    ) -> None:
        resp = await client.post(
            START_URL,
            headers=employee_headers,
            json={"organization_id": str(org.id), "personal_confirmed": True},
        )

        assert resp.status_code == 422, resp.text
        error = _error(resp)
        assert error["code"] == "VALIDATION_ERROR"
        assert error["validation"] == [
            {
                "field": "body.personal_confirmed",
                "message": "personal_confirmed допустим только без organization_id",
            }
        ]
        assert await _shift_count(db_session, employee.id) == 0


def test_openapi_documents_personal_confirmed() -> None:
    spec = app.openapi()
    field = spec["components"]["schemas"]["ShiftStartRequest"]["properties"]["personal_confirmed"]
    assert field["type"] == "boolean"
    assert field["default"] is False
    assert "PERSONAL_SHIFT_NOT_CONFIRMED" in field["description"]
    description = spec["paths"]["/api/v1/shifts/start"]["post"]["description"]
    assert "personal_confirmed" in description
