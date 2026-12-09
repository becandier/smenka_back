# tests/test_shift_penalties_column.py
"""shift_penalties_column: `penalties_summary` в списке и детали смен организации.

- живые штрафы смены: количество и сумма, удалённые и штрафы без смены не
  учитываются, смена без штрафов — нули;
- без права `penalties`/`view` — `null` (кастомный профиль только со сменами);
- деталь отдаёт то же, персональный `/shifts` — `null`;
- один агрегирующий запрос к `penalties` на страницу (без N+1).
"""

import uuid
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock

import pytest
from httpx import AsyncClient
from sqlalchemy import event
from sqlalchemy.ext.asyncio import AsyncSession

from src.app.api.v1 import organizations as organizations_api
from src.app.core.security import hash_password
from src.app.models.access_profile import OrganizationAccessProfile
from src.app.models.organization import MemberRole, Organization, OrganizationMember
from src.app.models.penalty import Penalty
from src.app.models.shift import Shift, ShiftStatus
from src.app.models.user import User, UserRole

PASSWORD = "Test1234"
ZERO = {"count": 0, "total_minor": 0, "currency": "RUB"}


async def _user(db_session: AsyncSession, email: str, role: UserRole = UserRole.user) -> User:
    user = User(
        email=email,
        password_hash=hash_password(PASSWORD),
        name=email.split("@")[0],
        is_verified=True,
        role=role,
    )
    db_session.add(user)
    await db_session.commit()
    return user


async def _login(client: AsyncClient, email: str) -> dict[str, str]:
    resp = await client.post("/api/v1/auth/login", json={"email": email, "password": PASSWORD})
    assert resp.status_code == 200, resp.text
    return {"Authorization": f"Bearer {resp.json()['data']['access_token']}"}


async def _member(
    db_session: AsyncSession,
    org: Organization,
    user: User,
    profile_permissions: dict[str, str] | None = None,
    *,
    role: MemberRole = MemberRole.employee,
) -> OrganizationMember:
    profile_id = None
    if profile_permissions is not None:
        profile = OrganizationAccessProfile(
            organization_id=org.id,
            name=f"Профиль {uuid.uuid4().hex[:6]}",
            permissions=profile_permissions,
        )
        db_session.add(profile)
        await db_session.flush()
        profile_id = profile.id
    member = OrganizationMember(
        organization_id=org.id,
        user_id=user.id,
        role=role,
        access_profile_id=profile_id,
    )
    db_session.add(member)
    await db_session.commit()
    return member


async def _shift(db_session: AsyncSession, user: User, org: Organization, hours_ago: int) -> Shift:
    started = datetime.now(UTC) - timedelta(hours=hours_ago)
    shift = Shift(
        user_id=user.id,
        organization_id=org.id,
        started_at=started,
        finished_at=started + timedelta(hours=1),
        status=ShiftStatus.finished,
    )
    db_session.add(shift)
    await db_session.commit()
    return shift


async def _penalty(
    db_session: AsyncSession,
    org: Organization,
    member: OrganizationMember,
    author: User,
    amount_minor: int,
    *,
    shift: Shift | None = None,
    is_deleted: bool = False,
    currency: str = "RUB",
    occurred_at: datetime | None = None,
) -> Penalty:
    penalty = Penalty(
        organization_id=org.id,
        member_id=member.id,
        shift_id=shift.id if shift is not None else None,
        reason="Опоздание",
        amount_minor=amount_minor,
        currency=currency,
        occurred_at=occurred_at or datetime.now(UTC),
        created_by_user_id=author.id,
        is_deleted=is_deleted,
        deleted_at=datetime.now(UTC) if is_deleted else None,
    )
    db_session.add(penalty)
    await db_session.commit()
    return penalty


def _data(resp: Any) -> Any:
    assert resp.status_code == 200, resp.text
    return resp.json()["data"]


@pytest.fixture
async def owner(db_session: AsyncSession) -> User:
    return await _user(db_session, "pen-owner@example.com")


@pytest.fixture
async def org(db_session: AsyncSession, owner: User) -> Organization:
    organization = Organization(name="Штрафы смен", owner_id=owner.id)
    db_session.add(organization)
    await db_session.commit()
    return organization


@pytest.fixture
async def employee(db_session: AsyncSession) -> User:
    return await _user(db_session, "pen-employee@example.com")


@pytest.fixture
async def employee_member(
    db_session: AsyncSession, org: Organization, employee: User
) -> OrganizationMember:
    return await _member(db_session, org, employee)


class TestPenaltiesSummary:
    async def test_counts_live_penalties_of_shift(
        self,
        client: AsyncClient,
        db_session: AsyncSession,
        owner: User,
        org: Organization,
        employee: User,
        employee_member: OrganizationMember,
    ):
        fined = await _shift(db_session, employee, org, hours_ago=5)
        clean = await _shift(db_session, employee, org, hours_ago=3)
        await _penalty(db_session, org, employee_member, owner, 50_000, shift=fined)
        await _penalty(
            db_session, org, employee_member, owner, 70_000, shift=fined, is_deleted=True
        )
        # Штраф без смены к сменам не относится.
        await _penalty(db_session, org, employee_member, owner, 90_000)
        headers = await _login(client, "pen-owner@example.com")

        items = _data(await client.get(f"/api/v1/organizations/{org.id}/shifts", headers=headers))[
            "items"
        ]
        by_id = {item["id"]: item for item in items}
        assert by_id[str(fined.id)]["penalties_summary"] == {
            "count": 1,
            "total_minor": 50_000,
            "currency": "RUB",
        }
        assert by_id[str(clean.id)]["penalties_summary"] == ZERO

        detail = _data(
            await client.get(f"/api/v1/organizations/{org.id}/shifts/{fined.id}", headers=headers)
        )
        assert detail["penalties_summary"] == by_id[str(fined.id)]["penalties_summary"]
        clean_detail = _data(
            await client.get(f"/api/v1/organizations/{org.id}/shifts/{clean.id}", headers=headers)
        )
        assert clean_detail["penalties_summary"] == ZERO

    async def test_mixed_currencies_count_and_sum_only_first_currency(
        self,
        client: AsyncClient,
        db_session: AsyncSession,
        owner: User,
        org: Organization,
        employee: User,
        employee_member: OrganizationMember,
    ):
        shift = await _shift(db_session, employee, org, hours_ago=5)
        now = datetime.now(UTC)
        await _penalty(
            db_session,
            org,
            employee_member,
            owner,
            30_000,
            shift=shift,
            occurred_at=now - timedelta(minutes=30),
        )
        await _penalty(
            db_session,
            org,
            employee_member,
            owner,
            1_000,
            shift=shift,
            currency="USD",
            occurred_at=now - timedelta(minutes=10),
        )
        await _penalty(
            db_session,
            org,
            employee_member,
            owner,
            20_000,
            shift=shift,
            occurred_at=now - timedelta(minutes=5),
        )
        headers = await _login(client, "pen-owner@example.com")

        detail = _data(
            await client.get(f"/api/v1/organizations/{org.id}/shifts/{shift.id}", headers=headers)
        )
        assert detail["penalties_summary"] == {
            "count": 2,
            "total_minor": 50_000,
            "currency": "RUB",
        }

    async def test_deleted_shift_has_summary_with_include_deleted(
        self,
        client: AsyncClient,
        db_session: AsyncSession,
        owner: User,
        org: Organization,
        employee: User,
        employee_member: OrganizationMember,
    ):
        shift = await _shift(db_session, employee, org, hours_ago=5)
        shift.is_deleted = True
        shift.deleted_at = datetime.now(UTC)
        shift.deleted_by_user_id = owner.id
        await db_session.commit()
        await _penalty(db_session, org, employee_member, owner, 50_000, shift=shift)
        headers = await _login(client, "pen-owner@example.com")
        expected = {"count": 1, "total_minor": 50_000, "currency": "RUB"}

        items = _data(
            await client.get(
                f"/api/v1/organizations/{org.id}/shifts",
                headers=headers,
                params={"include_deleted": "true"},
            )
        )["items"]
        assert [(item["id"], item["is_deleted"]) for item in items] == [(str(shift.id), True)]
        assert items[0]["penalties_summary"] == expected
        detail = _data(
            await client.get(
                f"/api/v1/organizations/{org.id}/shifts/{shift.id}",
                headers=headers,
                params={"include_deleted": "true"},
            )
        )
        assert detail["penalties_summary"] == expected

    async def test_penalty_of_other_organization_is_not_counted(
        self,
        client: AsyncClient,
        db_session: AsyncSession,
        owner: User,
        org: Organization,
        employee: User,
        employee_member: OrganizationMember,
    ):
        """Штраф другой организации с `shift_id` смены этой: через API так не
        выписать, поэтому строка вставляется напрямую — проверяется фильтр
        `Penalty.organization_id` в агрегате."""
        shift = await _shift(db_session, employee, org, hours_ago=5)
        await _penalty(db_session, org, employee_member, owner, 50_000, shift=shift)
        other_owner = await _user(db_session, "pen-other-owner@example.com")
        other_org = Organization(name="Чужая организация", owner_id=other_owner.id)
        db_session.add(other_org)
        await db_session.commit()
        other_member = await _member(db_session, other_org, employee)
        await _penalty(db_session, other_org, other_member, other_owner, 900_000, shift=shift)
        headers = await _login(client, "pen-owner@example.com")
        expected = {"count": 1, "total_minor": 50_000, "currency": "RUB"}

        items = _data(await client.get(f"/api/v1/organizations/{org.id}/shifts", headers=headers))[
            "items"
        ]
        assert items[0]["penalties_summary"] == expected
        detail = _data(
            await client.get(f"/api/v1/organizations/{org.id}/shifts/{shift.id}", headers=headers)
        )
        assert detail["penalties_summary"] == expected

    async def test_mixed_currencies_in_list(
        self,
        client: AsyncClient,
        db_session: AsyncSession,
        owner: User,
        org: Organization,
        employee: User,
        employee_member: OrganizationMember,
    ):
        now = datetime.now(UTC)
        usd_first = await _shift(db_session, employee, org, hours_ago=5)
        rub_only = await _shift(db_session, employee, org, hours_ago=3)
        for currency, amount, minutes_ago in (("USD", 1_000, 50), ("RUB", 30_000, 40)):
            await _penalty(
                db_session,
                org,
                employee_member,
                owner,
                amount,
                shift=usd_first,
                currency=currency,
                occurred_at=now - timedelta(minutes=minutes_ago),
            )
        await _penalty(db_session, org, employee_member, owner, 20_000, shift=rub_only)
        await _penalty(db_session, org, employee_member, owner, 25_000, shift=rub_only)
        headers = await _login(client, "pen-owner@example.com")

        items = _data(await client.get(f"/api/v1/organizations/{org.id}/shifts", headers=headers))[
            "items"
        ]
        by_id = {item["id"]: item["penalties_summary"] for item in items}
        assert by_id[str(usd_first.id)] == {"count": 1, "total_minor": 1_000, "currency": "USD"}
        assert by_id[str(rub_only.id)] == {"count": 2, "total_minor": 45_000, "currency": "RUB"}


class TestPenaltiesSummaryPermissions:
    async def test_without_penalties_view_summary_is_null(
        self,
        client: AsyncClient,
        db_session: AsyncSession,
        owner: User,
        org: Organization,
        employee: User,
        employee_member: OrganizationMember,
    ):
        shift = await _shift(db_session, employee, org, hours_ago=5)
        await _penalty(db_session, org, employee_member, owner, 50_000, shift=shift)
        viewer = await _user(db_session, "pen-shifts-only@example.com")
        await _member(db_session, org, viewer, {"shifts": "view"})
        headers = await _login(client, "pen-shifts-only@example.com")

        items = _data(await client.get(f"/api/v1/organizations/{org.id}/shifts", headers=headers))[
            "items"
        ]
        assert items
        assert all(item["penalties_summary"] is None for item in items)
        detail = _data(
            await client.get(f"/api/v1/organizations/{org.id}/shifts/{shift.id}", headers=headers)
        )
        assert detail["penalties_summary"] is None

    async def test_admin_member_sees_summary(
        self,
        client: AsyncClient,
        db_session: AsyncSession,
        owner: User,
        org: Organization,
        employee: User,
        employee_member: OrganizationMember,
    ):
        shift = await _shift(db_session, employee, org, hours_ago=5)
        await _penalty(db_session, org, employee_member, owner, 50_000, shift=shift)
        admin = await _user(db_session, "pen-org-admin@example.com")
        await _member(db_session, org, admin, role=MemberRole.admin)
        headers = await _login(client, "pen-org-admin@example.com")
        expected = {"count": 1, "total_minor": 50_000, "currency": "RUB"}

        items = _data(await client.get(f"/api/v1/organizations/{org.id}/shifts", headers=headers))[
            "items"
        ]
        assert items[0]["penalties_summary"] == expected
        detail = _data(
            await client.get(f"/api/v1/organizations/{org.id}/shifts/{shift.id}", headers=headers)
        )
        assert detail["penalties_summary"] == expected

    async def test_with_penalties_view_summary_is_filled(
        self,
        client: AsyncClient,
        db_session: AsyncSession,
        owner: User,
        org: Organization,
        employee: User,
        employee_member: OrganizationMember,
    ):
        shift = await _shift(db_session, employee, org, hours_ago=5)
        await _penalty(db_session, org, employee_member, owner, 50_000, shift=shift)
        viewer = await _user(db_session, "pen-viewer@example.com")
        await _member(db_session, org, viewer, {"shifts": "view", "penalties": "view"})
        headers = await _login(client, "pen-viewer@example.com")

        detail = _data(
            await client.get(f"/api/v1/organizations/{org.id}/shifts/{shift.id}", headers=headers)
        )
        assert detail["penalties_summary"] == {
            "count": 1,
            "total_minor": 50_000,
            "currency": "RUB",
        }

    async def test_super_admin_sees_summary(
        self,
        client: AsyncClient,
        db_session: AsyncSession,
        owner: User,
        org: Organization,
        employee: User,
        employee_member: OrganizationMember,
    ):
        shift = await _shift(db_session, employee, org, hours_ago=5)
        await _penalty(db_session, org, employee_member, owner, 50_000, shift=shift)
        await _user(db_session, "pen-root@example.com", role=UserRole.super_admin)
        headers = await _login(client, "pen-root@example.com")

        detail = _data(
            await client.get(f"/api/v1/organizations/{org.id}/shifts/{shift.id}", headers=headers)
        )
        assert detail["penalties_summary"]["count"] == 1

    async def test_personal_shifts_have_no_summary(
        self,
        client: AsyncClient,
        db_session: AsyncSession,
        owner: User,
        org: Organization,
        employee: User,
        employee_member: OrganizationMember,
    ):
        shift = await _shift(db_session, employee, org, hours_ago=5)
        await _penalty(db_session, org, employee_member, owner, 50_000, shift=shift)
        headers = await _login(client, "pen-employee@example.com")

        items = _data(await client.get("/api/v1/shifts", headers=headers))["items"]
        assert [item["id"] for item in items] == [str(shift.id)]
        assert items[0]["penalties_summary"] is None


class TestPenaltiesSummaryPermissionCheck:
    """Полный администратор (owner/admin) видит все разделы — `has_permission`
    для `penalties` не вызывается; обладатель профиля — проверяется."""

    @pytest.mark.parametrize("as_admin_member", [False, True])
    async def test_full_admin_skips_penalties_permission_check(
        self,
        client: AsyncClient,
        db_session: AsyncSession,
        monkeypatch: pytest.MonkeyPatch,
        owner: User,
        org: Organization,
        employee: User,
        employee_member: OrganizationMember,
        as_admin_member: bool,
    ):
        shift = await _shift(db_session, employee, org, hours_ago=5)
        await _penalty(db_session, org, employee_member, owner, 50_000, shift=shift)
        email = "pen-owner@example.com"
        if as_admin_member:
            email = "pen-admin@example.com"
            admin = await _user(db_session, email)
            await _member(db_session, org, admin, role=MemberRole.admin)
        headers = await _login(client, email)
        spy = AsyncMock(wraps=organizations_api.has_permission)
        monkeypatch.setattr(organizations_api, "has_permission", spy)

        items = _data(await client.get(f"/api/v1/organizations/{org.id}/shifts", headers=headers))[
            "items"
        ]
        detail = _data(
            await client.get(f"/api/v1/organizations/{org.id}/shifts/{shift.id}", headers=headers)
        )

        assert items[0]["penalties_summary"]["count"] == 1
        assert detail["penalties_summary"]["count"] == 1
        spy.assert_not_awaited()

    async def test_profile_holder_penalties_permission_checked(
        self,
        client: AsyncClient,
        db_session: AsyncSession,
        monkeypatch: pytest.MonkeyPatch,
        owner: User,
        org: Organization,
        employee: User,
        employee_member: OrganizationMember,
    ):
        shift = await _shift(db_session, employee, org, hours_ago=5)
        await _penalty(db_session, org, employee_member, owner, 50_000, shift=shift)
        viewer = await _user(db_session, "pen-profile-spy@example.com")
        await _member(db_session, org, viewer, {"shifts": "view", "penalties": "view"})
        headers = await _login(client, "pen-profile-spy@example.com")
        spy = AsyncMock(wraps=organizations_api.has_permission)
        monkeypatch.setattr(organizations_api, "has_permission", spy)

        items = _data(await client.get(f"/api/v1/organizations/{org.id}/shifts", headers=headers))[
            "items"
        ]

        assert items[0]["penalties_summary"]["count"] == 1
        spy.assert_awaited_once()


class TestPenaltiesSummaryQueries:
    async def test_single_penalties_query_per_page(
        self,
        client: AsyncClient,
        db_session: AsyncSession,
        owner: User,
        org: Organization,
        employee: User,
        employee_member: OrganizationMember,
    ):
        for hours_ago in range(1, 8):
            shift = await _shift(db_session, employee, org, hours_ago=hours_ago * 2)
            await _penalty(db_session, org, employee_member, owner, 10_000, shift=shift)
        headers = await _login(client, "pen-owner@example.com")

        statements: list[str] = []

        def on_execute(conn: Any, cursor: Any, statement: str, *args: Any, **kwargs: Any) -> None:
            if "FROM penalties" in statement:
                statements.append(statement)

        sync_engine = db_session.bind.sync_engine
        event.listen(sync_engine, "before_cursor_execute", on_execute)
        try:
            resp = await client.get(
                f"/api/v1/organizations/{org.id}/shifts",
                headers=headers,
                params={"limit": 100},
            )
        finally:
            event.remove(sync_engine, "before_cursor_execute", on_execute)

        items = _data(resp)["items"]
        assert len(items) == 7
        assert all(item["penalties_summary"]["count"] == 1 for item in items)
        assert len(statements) == 1, statements
