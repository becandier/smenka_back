# tests/test_attach_existing_member.py
"""Фича attach_existing_member: привязка существующего пользователя в организацию.

Покрывает:
- `GET /api/v1/organizations/{org_id}/members/candidates` — список кандидатов,
  межтенантная изоляция, поиск по имени/email/логину с экранированием `%`/`_`/`\\`,
  детерминированная сортировка и пагинация, отсутствие лишних полей, read-only
  доступность при неактивной подписке;
- `POST /api/v1/organizations/{org_id}/members/attach` — привязка с `role=admin`,
  `role=employee` + `access_profile_id` + `role_id` + `display_name`, сохранность
  `users.created_by_org_id` и расчёт `password_managed`, аудит `member.attach`;
- серверную проверку межтенантной изоляции (чужие пользователи → `404 USER_NOT_FOUND`);
- защиту от эскалации обладателя профиля `members:manage` и порядок проверок ADR-004;
- все инварианты и ошибки: `OWNER_CANNOT_JOIN`, `ALREADY_MEMBER` (в т.ч. гонка
  `IntegrityError` по `uq_org_member`), `ACCESS_PROFILE_REQUIRES_EMPLOYEE`,
  `ACCESS_PROFILE_NOT_FOUND`, `ROLE_NOT_FOUND`, `INVALID_DISPLAY_NAME`,
  `SUBSCRIPTION_INACTIVE`, `PLAN_LIMIT_REACHED`, `VALIDATION_ERROR`, `ORG_NOT_FOUND`;
- отображение мультиорганизационного пользователя в `GET /api/v1/organizations`
  с корректными `my_role`, `my_permissions`, `my_access_profile`, `my_custom_role`.
"""

import uuid
from datetime import UTC, datetime, timedelta
from unittest.mock import patch

import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from src.app.core.access_catalog import full_permissions
from src.app.core.security import hash_password
from src.app.models.access_profile import OrganizationAccessProfile
from src.app.models.organization import MemberRole, Organization, OrganizationMember
from src.app.models.organization_role import OrganizationRole
from src.app.models.organization_settings import OrganizationSettings
from src.app.models.subscription import Subscription, SubscriptionStatus
from src.app.models.user import User
from src.app.services import member_account as member_account_service
from src.app.services.organization import OrgError

PASSWORD = "Test1234"


async def _create_user(
    db_session: AsyncSession,
    email: str | None,
    name: str,
    *,
    login: str | None = None,
    phone: str | None = None,
    created_by_org_id: uuid.UUID | None = None,
) -> User:
    user = User(
        id=uuid.uuid4(),
        email=email,
        login=login,
        phone=phone,
        password_hash=hash_password(PASSWORD),
        name=name,
        is_verified=True,
        created_by_org_id=created_by_org_id,
    )
    db_session.add(user)
    await db_session.commit()
    return user


async def _login_headers(client: AsyncClient, email: str) -> dict[str, str]:
    resp = await client.post("/api/v1/auth/login", json={"email": email, "password": PASSWORD})
    assert resp.status_code == 200, resp.text
    return {"Authorization": f"Bearer {resp.json()['data']['access_token']}"}


async def _create_org(
    db_session: AsyncSession,
    owner: User,
    name: str,
    *,
    is_deleted: bool = False,
) -> Organization:
    org = Organization(
        name=name,
        owner_id=owner.id,
        is_deleted=is_deleted,
        deleted_at=datetime.now(UTC) if is_deleted else None,
    )
    db_session.add(org)
    await db_session.flush()
    db_session.add(
        OrganizationSettings(
            organization_id=org.id,
            geo_check_enabled=False,
            require_work_location=False,
        )
    )
    await db_session.commit()
    return org


async def _add_member(
    db_session: AsyncSession,
    org: Organization,
    user: User,
    *,
    role: MemberRole = MemberRole.employee,
    profile: OrganizationAccessProfile | None = None,
) -> OrganizationMember:
    member = OrganizationMember(
        organization_id=org.id,
        user_id=user.id,
        role=role,
        access_profile_id=profile.id if profile is not None else None,
    )
    db_session.add(member)
    await db_session.commit()
    return member


async def _create_profile(
    db_session: AsyncSession,
    org: Organization,
    permissions: dict[str, str],
    *,
    name: str | None = None,
    is_deleted: bool = False,
) -> OrganizationAccessProfile:
    profile = OrganizationAccessProfile(
        organization_id=org.id,
        name=name or f"Профиль {uuid.uuid4().hex[:6]}",
        permissions=permissions,
        is_deleted=is_deleted,
        deleted_at=datetime.now(UTC) if is_deleted else None,
    )
    db_session.add(profile)
    await db_session.commit()
    return profile


async def _create_role(
    db_session: AsyncSession,
    org: Organization,
    name: str,
) -> OrganizationRole:
    role = OrganizationRole(organization_id=org.id, name=name)
    db_session.add(role)
    await db_session.commit()
    return role


@pytest.fixture
async def owner(db_session: AsyncSession) -> User:
    return await _create_user(db_session, "attach-owner@example.com", "Владелец А")


@pytest.fixture
async def owner_headers(owner: User, client: AsyncClient) -> dict[str, str]:
    return await _login_headers(client, "attach-owner@example.com")


@pytest.fixture
async def org(db_session: AsyncSession, owner: User) -> Organization:
    return await _create_org(db_session, owner, "Кофейня А")


class TestSuperAdminCandidatesAndAttach:
    """`super_admin`: видимость всей платформы, поиск, пагинация, привязка и аудит."""

    async def test_candidates_excludes_owner_and_current_members_and_hides_extra_fields(
        self,
        db_session: AsyncSession,
        client: AsyncClient,
        super_admin_headers: dict[str, str],
        owner: User,
        org: Organization,
    ):
        existing_emp = await _create_user(db_session, "existing@example.com", "Уже В Штата")
        await _add_member(db_session, org, existing_emp)

        outsider_email = await _create_user(
            db_session,
            "outsider@example.com",
            "Внешний Пользователь",
            phone="+79990001122",
        )
        outsider_login = await _create_user(
            db_session,
            None,
            "Только Логин",
            login="only_login_user",
        )

        resp = await client.get(
            f"/api/v1/organizations/{org.id}/members/candidates",
            headers=super_admin_headers,
        )
        assert resp.status_code == 200, resp.text
        data = resp.json()["data"]
        ids = {item["id"] for item in data["items"]}

        assert str(owner.id) not in ids
        assert str(existing_emp.id) not in ids
        assert str(outsider_email.id) in ids
        assert str(outsider_login.id) in ids
        assert data["total"] == len(data["items"])
        assert data["limit"] == 20
        assert data["offset"] == 0

        for item in data["items"]:
            assert set(item.keys()) == {"id", "name", "email", "login"}

        by_id = {item["id"]: item for item in data["items"]}
        assert by_id[str(outsider_email.id)]["email"] == "outsider@example.com"
        assert by_id[str(outsider_email.id)]["login"] is None
        assert by_id[str(outsider_login.id)]["email"] is None
        assert by_id[str(outsider_login.id)]["login"] == "only_login_user"

    async def test_candidates_search_case_insensitive_and_like_escaping(
        self,
        db_session: AsyncSession,
        client: AsyncClient,
        super_admin_headers: dict[str, str],
        org: Organization,
    ):
        u_percent = await _create_user(db_session, "pct@example.com", "Бонус 100% Мастер")
        await _create_user(db_session, "nopct@example.com", "Бонус 1000 Мастер")
        u_underscore = await _create_user(
            db_session, None, "Оператор Склада", login="sklad_1_shift"
        )
        await _create_user(db_session, None, "Оператор Другой", login="skladX1Xshift")
        u_backslash = await _create_user(db_session, "bs@example.com", r"Цех\Север")
        u_email = await _create_user(db_session, "habib.admin@smenka.space", "Хабиб Админ")

        # Поиск по имени без учёта регистра (кириллица)
        r_name = await client.get(
            f"/api/v1/organizations/{org.id}/members/candidates",
            headers=super_admin_headers,
            params={"search": "хабиб"},
        )
        assert r_name.status_code == 200
        assert [i["id"] for i in r_name.json()["data"]["items"]] == [str(u_email.id)]

        # Поиск по email без учёта регистра
        r_email = await client.get(
            f"/api/v1/organizations/{org.id}/members/candidates",
            headers=super_admin_headers,
            params={"search": "HABIB.ADMIN@SMENKA"},
        )
        assert r_email.status_code == 200
        assert [i["id"] for i in r_email.json()["data"]["items"]] == [str(u_email.id)]

        # Поиск по login без учёта регистра
        r_login = await client.get(
            f"/api/v1/organizations/{org.id}/members/candidates",
            headers=super_admin_headers,
            params={"search": "SKLAD_1"},
        )
        assert r_login.status_code == 200
        assert [i["id"] for i in r_login.json()["data"]["items"]] == [str(u_underscore.id)]

        # Экранирование % — "100%" не должен матчить "1000"
        r_pct = await client.get(
            f"/api/v1/organizations/{org.id}/members/candidates",
            headers=super_admin_headers,
            params={"search": "100%"},
        )
        assert r_pct.status_code == 200
        assert [i["id"] for i in r_pct.json()["data"]["items"]] == [str(u_percent.id)]

        # Экранирование _ — "sklad_1" не должен матчить "skladX1"
        r_under = await client.get(
            f"/api/v1/organizations/{org.id}/members/candidates",
            headers=super_admin_headers,
            params={"search": "sklad_1"},
        )
        assert r_under.status_code == 200
        assert [i["id"] for i in r_under.json()["data"]["items"]] == [str(u_underscore.id)]

        # Экранирование \
        r_bs = await client.get(
            f"/api/v1/organizations/{org.id}/members/candidates",
            headers=super_admin_headers,
            params={"search": r"Цех\Север"},
        )
        assert r_bs.status_code == 200
        assert [i["id"] for i in r_bs.json()["data"]["items"]] == [str(u_backslash.id)]

    async def test_candidates_deterministic_sorting_and_pagination(
        self,
        db_session: AsyncSession,
        client: AsyncClient,
        super_admin_headers: dict[str, str],
        org: Organization,
    ):
        u_c = await _create_user(db_session, "c@example.com", "z_page_C")
        u_a = await _create_user(db_session, "a@example.com", "z_page_a")
        u_b = await _create_user(db_session, "b@example.com", "z_page_B")

        page1 = await client.get(
            f"/api/v1/organizations/{org.id}/members/candidates",
            headers=super_admin_headers,
            params={"search": "z_page_", "limit": 2, "offset": 0},
        )
        assert page1.status_code == 200
        d1 = page1.json()["data"]
        assert d1["total"] == 3
        assert d1["limit"] == 2
        assert d1["offset"] == 0
        assert [i["id"] for i in d1["items"]] == [str(u_a.id), str(u_b.id)]

        page2 = await client.get(
            f"/api/v1/organizations/{org.id}/members/candidates",
            headers=super_admin_headers,
            params={"search": "z_page_", "limit": 2, "offset": 2},
        )
        assert page2.status_code == 200
        d2 = page2.json()["data"]
        assert d2["total"] == 3
        assert [i["id"] for i in d2["items"]] == [str(u_c.id)]

        # Tie-breaker при одинаковом имени: User.id ASC
        u_tie1 = await _create_user(db_session, "tie1@example.com", "z_tie_same")
        u_tie2 = await _create_user(db_session, "tie2@example.com", "Z_TIE_SAME")
        r_tie = await client.get(
            f"/api/v1/organizations/{org.id}/members/candidates",
            headers=super_admin_headers,
            params={"search": "z_tie_same"},
        )
        assert r_tie.status_code == 200
        assert [i["id"] for i in r_tie.json()["data"]["items"]] == sorted(
            [str(u_tie1.id), str(u_tie2.id)]
        )

    async def test_candidates_query_validation(
        self,
        client: AsyncClient,
        super_admin_headers: dict[str, str],
        org: Organization,
    ):
        for params in (
            {"limit": 0},
            {"limit": 51},
            {"offset": -1},
            {"search": "x" * 101},
        ):
            resp = await client.get(
                f"/api/v1/organizations/{org.id}/members/candidates",
                headers=super_admin_headers,
                params=params,
            )
            assert resp.status_code == 422
            assert resp.json()["error"]["code"] == "VALIDATION_ERROR"

    async def test_super_admin_attaches_admin_and_employee_with_profile_role_display_name(
        self,
        db_session: AsyncSession,
        client: AsyncClient,
        super_admin_headers: dict[str, str],
        org: Organization,
    ):
        # 1) Привязка как admin — с проверкой аудита и created_by_org_id
        other_owner = await _create_user(db_session, "other-owner@example.com", "Владелец Б")
        other_org = await _create_org(db_session, other_owner, "Кофейня Б")
        target_admin = await _create_user(
            db_session,
            "target-admin@example.com",
            "Хабиб Админ",
            created_by_org_id=other_org.id,
        )

        resp_admin = await client.post(
            f"/api/v1/organizations/{org.id}/members/attach",
            headers=super_admin_headers,
            json={"user_id": str(target_admin.id), "role": "admin"},
        )
        assert resp_admin.status_code == 201, resp_admin.text
        admin_data = resp_admin.json()["data"]
        assert admin_data["user_id"] == str(target_admin.id)
        assert admin_data["role"] == "admin"
        assert admin_data["access_profile"] is None
        assert admin_data["password_managed"] is False
        assert "password" not in admin_data

        # created_by_org_id не перезаписался на org.id
        refreshed = (
            await db_session.execute(select(User).where(User.id == target_admin.id))
        ).scalar_one()
        assert refreshed.created_by_org_id == other_org.id

        # 2) Привязка как employee + access_profile_id + role_id + display_name
        profile = await _create_profile(
            db_session, org, {"shifts": "view", "members": "view"}, name="Менеджер смены"
        )
        custom_role = await _create_role(db_session, org, "Старший бариста")
        target_emp = await _create_user(db_session, "target-emp@example.com", "Анна Петрова")

        resp_emp = await client.post(
            f"/api/v1/organizations/{org.id}/members/attach",
            headers=super_admin_headers,
            json={
                "user_id": str(target_emp.id),
                "role": "employee",
                "role_id": str(custom_role.id),
                "access_profile_id": str(profile.id),
                "display_name": "  Аня\t(смена)  ",
            },
        )
        assert resp_emp.status_code == 201, resp_emp.text
        emp_data = resp_emp.json()["data"]
        assert emp_data["user_id"] == str(target_emp.id)
        assert emp_data["role"] == "employee"
        assert emp_data["custom_role"]["id"] == str(custom_role.id)
        assert emp_data["custom_role"]["name"] == "Старший бариста"
        assert emp_data["access_profile"] == {"id": str(profile.id), "name": "Менеджер смены"}
        assert emp_data["display_name"] == "Аня (смена)"
        assert emp_data["password_managed"] is False

        # 3) Привязка владельца другой организации разрешена (ADR-001 запрещает только свою)
        resp_other_owner = await client.post(
            f"/api/v1/organizations/{org.id}/members/attach",
            headers=super_admin_headers,
            json={"user_id": str(other_owner.id), "role": "employee"},
        )
        assert resp_other_owner.status_code == 201, resp_other_owner.text

        # 4) Записи в audit_logs с action="member.attach"
        audit_resp = await client.get(
            f"/api/v1/organizations/{org.id}/audit-logs",
            headers=super_admin_headers,
            params={"action": "member.attach"},
        )
        assert audit_resp.status_code == 200
        audit_items = audit_resp.json()["data"]["items"]
        assert len(audit_items) == 3

        by_user = {item["summary"]["user_id"]: item for item in audit_items}
        assert by_user[str(target_admin.id)]["resource_type"] == "member"
        assert by_user[str(target_admin.id)]["resource_id"] == admin_data["id"]
        assert by_user[str(target_admin.id)]["summary"] == {
            "user_id": str(target_admin.id),
            "role": "admin",
            "access_profile_id": None,
        }
        assert by_user[str(target_emp.id)]["resource_id"] == emp_data["id"]
        assert by_user[str(target_emp.id)]["summary"] == {
            "user_id": str(target_emp.id),
            "role": "employee",
            "access_profile_id": str(profile.id),
        }

    async def test_reattach_org_created_user_keeps_password_managed_true(
        self,
        db_session: AsyncSession,
        client: AsyncClient,
        owner_headers: dict[str, str],
        org: Organization,
    ):
        """Учётка, когда-то созданная этой организацией (`created_by_org_id == org.id`)
        и удалённая из `organization_members`, снова видна в кандидатах и после
        повторной привязки сохраняет `password_managed=True`."""
        former = await _create_user(
            db_session,
            None,
            "Бывший Сотрудник",
            login="former_org_emp",
            created_by_org_id=org.id,
        )

        cand_resp = await client.get(
            f"/api/v1/organizations/{org.id}/members/candidates",
            headers=owner_headers,
        )
        assert cand_resp.status_code == 200
        assert [i["id"] for i in cand_resp.json()["data"]["items"]] == [str(former.id)]

        attach_resp = await client.post(
            f"/api/v1/organizations/{org.id}/members/attach",
            headers=owner_headers,
            json={"user_id": str(former.id)},
        )
        assert attach_resp.status_code == 201, attach_resp.text
        member_data = attach_resp.json()["data"]
        assert member_data["password_managed"] is True
        assert member_data["user_email"] == ""
        assert member_data["user_login"] == "former_org_emp"


class TestTenantIsolation:
    """Межтенантная изоляция: область видимости кандидатов и серверный контроль в attach."""

    async def test_owner_visibility_across_managed_employee_deleted_and_foreign_orgs(
        self,
        db_session: AsyncSession,
        client: AsyncClient,
        owner: User,
        owner_headers: dict[str, str],
        org: Organization,
    ):
        # 1) Другая активная org, где owner — владелец (должны быть видны её участники)
        org_b = await _create_org(db_session, owner, "Кофейня Б")
        emp_b = await _create_user(db_session, "emp-b@example.com", "Сотрудник Б")
        admin_b = await _create_user(db_session, "admin-b@example.com", "Админ Б")
        await _add_member(db_session, org_b, emp_b, role=MemberRole.employee)
        await _add_member(db_session, org_b, admin_b, role=MemberRole.admin)

        # 2) Третья активная org, где owner — admin (видим и её владельца, и участников;
        #    также emp_b состоит и здесь — проверяем отсутствие дубликатов!)
        owner_c = await _create_user(db_session, "owner-c@example.com", "Владелец В")
        org_c = await _create_org(db_session, owner_c, "Кофейня В")
        await _add_member(db_session, org_c, owner, role=MemberRole.admin)
        await _add_member(db_session, org_c, emp_b, role=MemberRole.employee)

        # 3) Удалённый бывший сотрудник самой org (`created_by_org_id == org.id`) — виден
        former_a = await _create_user(
            db_session, None, "Бывший А", login="former_a", created_by_org_id=org.id
        )

        # 4) Org, где owner только employee (даже с профилем members:manage) — НЕ виден никто
        owner_d = await _create_user(db_session, "owner-d@example.com", "Владелец Г")
        org_d = await _create_org(db_session, owner_d, "Кофейня Г")
        prof_d = await _create_profile(db_session, org_d, {"members": "manage"})
        await _add_member(db_session, org_d, owner, role=MemberRole.employee, profile=prof_d)
        emp_d = await _create_user(db_session, "emp-d@example.com", "Сотрудник Г")
        await _add_member(db_session, org_d, emp_d)

        # 5) Удалённая org, которой владел owner (`is_deleted=True`) — НЕ виден никто
        org_deleted = await _create_org(db_session, owner, "Закрытая", is_deleted=True)
        emp_deleted_org = await _create_user(
            db_session, "emp-del@example.com", "Сотрудник Закрытой"
        )
        await _add_member(db_session, org_deleted, emp_deleted_org)

        # 6) Чужая организация и независимый пользователь — НЕ видны
        stranger_owner = await _create_user(db_session, "stranger-o@example.com", "Чужой О")
        stranger_org = await _create_org(db_session, stranger_owner, "Чужая Орг")
        stranger_emp = await _create_user(db_session, "stranger-e@example.com", "Чужой Е")
        await _add_member(db_session, stranger_org, stranger_emp)
        solo_user = await _create_user(db_session, "solo@example.com", "Одиночка")

        # 7) Текущий участник org — исключён
        already_in_a = await _create_user(db_session, "in-a@example.com", "Уже В А")
        await _add_member(db_session, org, already_in_a)
        await _add_member(db_session, org_b, already_in_a)

        resp = await client.get(
            f"/api/v1/organizations/{org.id}/members/candidates",
            headers=owner_headers,
        )
        assert resp.status_code == 200, resp.text
        data = resp.json()["data"]
        returned_ids = [item["id"] for item in data["items"]]

        expected_visible = {str(emp_b.id), str(admin_b.id), str(owner_c.id), str(former_a.id)}
        assert set(returned_ids) == expected_visible
        # Без дублирования emp_b (он состоит и в org_b, и в org_c)
        assert len(returned_ids) == len(expected_visible)
        assert data["total"] == len(expected_visible)

        # Серверный запрет в attach для всех невидимых пользователей → 404 USER_NOT_FOUND
        for forbidden_user in (
            owner_d,
            emp_d,
            emp_deleted_org,
            stranger_owner,
            stranger_emp,
            solo_user,
        ):
            attach_resp = await client.post(
                f"/api/v1/organizations/{org.id}/members/attach",
                headers=owner_headers,
                json={"user_id": str(forbidden_user.id)},
            )
            assert attach_resp.status_code == 404, (forbidden_user.email, attach_resp.text)
            assert attach_resp.json()["error"]["code"] == "USER_NOT_FOUND"

        # А видимых (в т.ч. владельца org_c) owner может привязать
        attach_owner_c = await client.post(
            f"/api/v1/organizations/{org.id}/members/attach",
            headers=owner_headers,
            json={"user_id": str(owner_c.id), "role": "admin"},
        )
        assert attach_owner_c.status_code == 201, attach_owner_c.text

    async def test_org_admin_sees_and_attaches_from_second_managed_org(
        self,
        db_session: AsyncSession,
        client: AsyncClient,
        org: Organization,
    ):
        shared_admin = await _create_user(db_session, "shared-admin@example.com", "Общий Админ")
        await _add_member(db_session, org, shared_admin, role=MemberRole.admin)

        owner2 = await _create_user(db_session, "owner2@example.com", "Владелец 2")
        org2 = await _create_org(db_session, owner2, "Точка 2")
        await _add_member(db_session, org2, shared_admin, role=MemberRole.admin)
        emp2 = await _create_user(db_session, "emp2@example.com", "Сотрудник 2")
        await _add_member(db_session, org2, emp2)

        outsider = await _create_user(db_session, "outside2@example.com", "Совсем Чужой")
        admin_headers = await _login_headers(client, "shared-admin@example.com")

        cand_resp = await client.get(
            f"/api/v1/organizations/{org.id}/members/candidates",
            headers=admin_headers,
        )
        assert cand_resp.status_code == 200
        assert {i["id"] for i in cand_resp.json()["data"]["items"]} == {
            str(owner2.id),
            str(emp2.id),
        }

        # Чужой → 404 USER_NOT_FOUND
        bad = await client.post(
            f"/api/v1/organizations/{org.id}/members/attach",
            headers=admin_headers,
            json={"user_id": str(outsider.id)},
        )
        assert bad.status_code == 404
        assert bad.json()["error"]["code"] == "USER_NOT_FOUND"

        # Сотрудник второй орг → 201 (в т.ч. с ролью admin)
        ok = await client.post(
            f"/api/v1/organizations/{org.id}/members/attach",
            headers=admin_headers,
            json={"user_id": str(emp2.id), "role": "admin"},
        )
        assert ok.status_code == 201, ok.text
        assert ok.json()["data"]["role"] == "admin"


class TestPermissionsAndEscalation:
    """Права доступа, профиль `members:manage`, защита от эскалации и `employee`."""

    async def test_profile_holder_members_manage_can_attach_employee_but_not_admin_or_profile(
        self,
        db_session: AsyncSession,
        client: AsyncClient,
        org: Organization,
    ):
        holder = await _create_user(db_session, "holder@example.com", "HR-менеджер")
        hr_profile = await _create_profile(db_session, org, {"members": "manage"}, name="HR")
        await _add_member(db_session, org, holder, role=MemberRole.employee, profile=hr_profile)

        # Кандидат из видимой области (создан этой org ранее)
        candidate = await _create_user(
            db_session, "cand-hr@example.com", "Кандидат HR", created_by_org_id=org.id
        )
        outsider = await _create_user(db_session, "outsider-hr@example.com", "Чужой HR")
        other_profile = await _create_profile(db_session, org, {"shifts": "view"}, name="Смены")

        holder_headers = await _login_headers(client, "holder@example.com")

        # Может видеть кандидата в списке
        cand_resp = await client.get(
            f"/api/v1/organizations/{org.id}/members/candidates",
            headers=holder_headers,
        )
        assert cand_resp.status_code == 200
        assert [i["id"] for i in cand_resp.json()["data"]["items"]] == [str(candidate.id)]

        # Попытка выдать role=admin → 403 FORBIDDEN
        r_admin = await client.post(
            f"/api/v1/organizations/{org.id}/members/attach",
            headers=holder_headers,
            json={"user_id": str(candidate.id), "role": "admin"},
        )
        assert r_admin.status_code == 403
        assert r_admin.json()["error"]["code"] == "FORBIDDEN"

        # Попытка выдать access_profile_id → 403 FORBIDDEN
        r_prof = await client.post(
            f"/api/v1/organizations/{org.id}/members/attach",
            headers=holder_headers,
            json={
                "user_id": str(candidate.id),
                "role": "employee",
                "access_profile_id": str(other_profile.id),
            },
        )
        assert r_prof.status_code == 403
        assert r_prof.json()["error"]["code"] == "FORBIDDEN"

        # Попытка привязать чужого → 404 USER_NOT_FOUND
        r_out = await client.post(
            f"/api/v1/organizations/{org.id}/members/attach",
            headers=holder_headers,
            json={"user_id": str(outsider.id), "role": "employee"},
        )
        assert r_out.status_code == 404
        assert r_out.json()["error"]["code"] == "USER_NOT_FOUND"

        # Привязка employee без профиля из своей области → 201
        r_ok = await client.post(
            f"/api/v1/organizations/{org.id}/members/attach",
            headers=holder_headers,
            json={"user_id": str(candidate.id), "role": "employee"},
        )
        assert r_ok.status_code == 201, r_ok.text
        assert r_ok.json()["data"]["role"] == "employee"
        assert r_ok.json()["data"]["access_profile"] is None

    async def test_employee_and_view_only_profile_forbidden_on_both_endpoints(
        self,
        db_session: AsyncSession,
        client: AsyncClient,
        org: Organization,
    ):
        emp = await _create_user(db_session, "plain-emp@example.com", "Обычный Сотрудник")
        await _add_member(db_session, org, emp)
        emp_headers = await _login_headers(client, "plain-emp@example.com")

        viewer = await _create_user(db_session, "viewer@example.com", "Только Просмотр")
        view_profile = await _create_profile(db_session, org, {"members": "view"})
        await _add_member(db_session, org, viewer, profile=view_profile)
        viewer_headers = await _login_headers(client, "viewer@example.com")

        await _create_user(db_session, "not-member@example.com", "Посторонний")
        outsider_headers = await _login_headers(client, "not-member@example.com")

        for headers in (emp_headers, viewer_headers, outsider_headers):
            r_get = await client.get(
                f"/api/v1/organizations/{org.id}/members/candidates",
                headers=headers,
            )
            assert r_get.status_code == 403
            assert r_get.json()["error"]["code"] == "FORBIDDEN"

            r_post = await client.post(
                f"/api/v1/organizations/{org.id}/members/attach",
                headers=headers,
                json={"user_id": str(uuid.uuid4())},
            )
            assert r_post.status_code == 403
            assert r_post.json()["error"]["code"] == "FORBIDDEN"


class TestInvariantsErrorsAndTariffs:
    """Доменные инварианты, гонка `uq_org_member`, тарифы и порядок ADR-004."""

    async def test_org_not_found(
        self,
        db_session: AsyncSession,
        client: AsyncClient,
        owner: User,
        super_admin_headers: dict[str, str],
    ):
        deleted_org = await _create_org(db_session, owner, "Удалённая", is_deleted=True)
        for target_org_id in (uuid.uuid4(), deleted_org.id):
            r_get = await client.get(
                f"/api/v1/organizations/{target_org_id}/members/candidates",
                headers=super_admin_headers,
            )
            assert r_get.status_code == 404
            assert r_get.json()["error"]["code"] == "ORG_NOT_FOUND"

            r_post = await client.post(
                f"/api/v1/organizations/{target_org_id}/members/attach",
                headers=super_admin_headers,
                json={"user_id": str(uuid.uuid4())},
            )
            assert r_post.status_code == 404
            assert r_post.json()["error"]["code"] == "ORG_NOT_FOUND"

    async def test_owner_cannot_join_and_already_member(
        self,
        db_session: AsyncSession,
        client: AsyncClient,
        owner: User,
        owner_headers: dict[str, str],
        super_admin_headers: dict[str, str],
        org: Organization,
    ):
        existing = await _create_user(db_session, "already@example.com", "Уже Участник")
        await _add_member(db_session, org, existing)

        # Проверяем и от owner (без других орг!), и от super_admin:
        # владелец и текущий участник своей org не должны маскироваться под 404.
        for headers in (owner_headers, super_admin_headers):
            r_owner = await client.post(
                f"/api/v1/organizations/{org.id}/members/attach",
                headers=headers,
                json={"user_id": str(owner.id)},
            )
            assert r_owner.status_code == 400
            assert r_owner.json()["error"]["code"] == "OWNER_CANNOT_JOIN"

            r_dup = await client.post(
                f"/api/v1/organizations/{org.id}/members/attach",
                headers=headers,
                json={"user_id": str(existing.id)},
            )
            assert r_dup.status_code == 409
            assert r_dup.json()["error"]["code"] == "ALREADY_MEMBER"

    async def test_integrity_error_uq_org_member_maps_to_already_member(
        self,
        db_session: AsyncSession,
        owner: User,
        org: Organization,
    ):
        """Гонка двух параллельных запросов: перехват `IntegrityError` по `uq_org_member`
        преобразуется в `409 ALREADY_MEMBER`."""
        candidate = await _create_user(
            db_session, "race@example.com", "Гонка", created_by_org_id=org.id
        )

        orig_error = Exception('duplicate key value violates unique constraint "uq_org_member"')
        integrity_exc = IntegrityError("INSERT INTO organization_members", {}, orig_error)

        with (
            patch.object(db_session, "flush", side_effect=integrity_exc),
            pytest.raises(OrgError) as exc_info,
        ):
            await member_account_service.attach_member(
                db_session,
                org.id,
                owner.id,
                user_id=candidate.id,
            )

        assert exc_info.value.code == "ALREADY_MEMBER"
        assert exc_info.value.status_code == 409

    async def test_access_profile_role_and_display_name_errors(
        self,
        db_session: AsyncSession,
        client: AsyncClient,
        super_admin_headers: dict[str, str],
        org: Organization,
    ):
        candidate = await _create_user(db_session, "cand-err@example.com", "Кандидат Ошибок")
        profile = await _create_profile(db_session, org, {"shifts": "view"})
        deleted_profile = await _create_profile(
            db_session, org, {"shifts": "view"}, is_deleted=True
        )

        other_owner = await _create_user(db_session, "other-err@example.com", "Другой")
        other_org = await _create_org(db_session, other_owner, "Другая")
        foreign_profile = await _create_profile(db_session, other_org, {"shifts": "view"})
        foreign_role = await _create_role(db_session, other_org, "Чужая Роль")

        # 409 ACCESS_PROFILE_REQUIRES_EMPLOYEE
        r_req_emp = await client.post(
            f"/api/v1/organizations/{org.id}/members/attach",
            headers=super_admin_headers,
            json={
                "user_id": str(candidate.id),
                "role": "admin",
                "access_profile_id": str(profile.id),
            },
        )
        assert r_req_emp.status_code == 409
        assert r_req_emp.json()["error"]["code"] == "ACCESS_PROFILE_REQUIRES_EMPLOYEE"

        # 404 ACCESS_PROFILE_NOT_FOUND (несуществующий, удалённый, чужой)
        for bad_profile_id in (uuid.uuid4(), deleted_profile.id, foreign_profile.id):
            r_prof = await client.post(
                f"/api/v1/organizations/{org.id}/members/attach",
                headers=super_admin_headers,
                json={
                    "user_id": str(candidate.id),
                    "access_profile_id": str(bad_profile_id),
                },
            )
            assert r_prof.status_code == 404
            assert r_prof.json()["error"]["code"] == "ACCESS_PROFILE_NOT_FOUND"

        # 404 ROLE_NOT_FOUND (несуществующая, чужой org)
        for bad_role_id in (uuid.uuid4(), foreign_role.id):
            r_role = await client.post(
                f"/api/v1/organizations/{org.id}/members/attach",
                headers=super_admin_headers,
                json={
                    "user_id": str(candidate.id),
                    "role_id": str(bad_role_id),
                },
            )
            assert r_role.status_code == 404
            assert r_role.json()["error"]["code"] == "ROLE_NOT_FOUND"

        # 404 USER_NOT_FOUND (несуществующий UUID)
        r_user = await client.post(
            f"/api/v1/organizations/{org.id}/members/attach",
            headers=super_admin_headers,
            json={"user_id": str(uuid.uuid4())},
        )
        assert r_user.status_code == 404
        assert r_user.json()["error"]["code"] == "USER_NOT_FOUND"

        # 400 INVALID_DISPLAY_NAME (>100 символов и управляющий символ)
        for bad_dn in ("А" * 101, "Имя\x07Ошибки"):
            r_dn = await client.post(
                f"/api/v1/organizations/{org.id}/members/attach",
                headers=super_admin_headers,
                json={"user_id": str(candidate.id), "display_name": bad_dn},
            )
            assert r_dn.status_code == 400
            assert r_dn.json()["error"]["code"] == "INVALID_DISPLAY_NAME"

        # 422 VALIDATION_ERROR (невалидный UUID и роль)
        r_val_uuid = await client.post(
            f"/api/v1/organizations/{org.id}/members/attach",
            headers=super_admin_headers,
            json={"user_id": "not-a-uuid"},
        )
        assert r_val_uuid.status_code == 422
        assert r_val_uuid.json()["error"]["code"] == "VALIDATION_ERROR"

        r_val_role = await client.post(
            f"/api/v1/organizations/{org.id}/members/attach",
            headers=super_admin_headers,
            json={"user_id": str(candidate.id), "role": "owner"},
        )
        assert r_val_role.status_code == 422
        assert r_val_role.json()["error"]["code"] == "VALIDATION_ERROR"

    async def test_subscription_inactive_and_adr004_order(
        self,
        db_session: AsyncSession,
        client: AsyncClient,
        owner_headers: dict[str, str],
        org: Organization,
    ):
        db_session.add(
            Subscription(
                organization_id=org.id,
                plan_code="start",
                status=SubscriptionStatus.canceled.value,
            )
        )
        candidate = await _create_user(
            db_session, "sub-cand@example.com", "Кандидат Подписки", created_by_org_id=org.id
        )
        emp = await _create_user(db_session, "sub-emp@example.com", "Обычный")
        await _add_member(db_session, org, emp)
        emp_headers = await _login_headers(client, "sub-emp@example.com")

        hr = await _create_user(db_session, "sub-hr@example.com", "HR")
        hr_profile = await _create_profile(db_session, org, {"members": "manage"})
        await _add_member(db_session, org, hr, profile=hr_profile)
        hr_headers = await _login_headers(client, "sub-hr@example.com")

        # GET /candidates (read-only) подпиской НЕ блокируется
        r_get = await client.get(
            f"/api/v1/organizations/{org.id}/members/candidates",
            headers=owner_headers,
        )
        assert r_get.status_code == 200

        # ADR-004: employee без прав получает 403 FORBIDDEN, а не 402 SUBSCRIPTION_INACTIVE
        r_emp = await client.post(
            f"/api/v1/organizations/{org.id}/members/attach",
            headers=emp_headers,
            json={"user_id": str(candidate.id)},
        )
        assert r_emp.status_code == 403
        assert r_emp.json()["error"]["code"] == "FORBIDDEN"

        # ADR-004: попытка эскалации (role=admin от HR) даёт 403 FORBIDDEN ДО 402
        r_hr = await client.post(
            f"/api/v1/organizations/{org.id}/members/attach",
            headers=hr_headers,
            json={"user_id": str(candidate.id), "role": "admin"},
        )
        assert r_hr.status_code == 403
        assert r_hr.json()["error"]["code"] == "FORBIDDEN"

        # Owner с правами получает 402 SUBSCRIPTION_INACTIVE
        r_owner = await client.post(
            f"/api/v1/organizations/{org.id}/members/attach",
            headers=owner_headers,
            json={"user_id": str(candidate.id)},
        )
        assert r_owner.status_code == 402
        assert r_owner.json()["error"]["code"] == "SUBSCRIPTION_INACTIVE"

    async def test_plan_limit_reached(
        self,
        db_session: AsyncSession,
        client: AsyncClient,
        owner_headers: dict[str, str],
        org: Organization,
    ):
        now = datetime.now(UTC)
        db_session.add(
            Subscription(
                organization_id=org.id,
                plan_code="start",  # max_employees = 5
                status=SubscriptionStatus.active.value,
                current_period_start=now - timedelta(days=1),
                current_period_end=now + timedelta(days=29),
            )
        )
        await db_session.commit()

        # Заполняем лимит 5 сотрудниками
        for idx in range(5):
            u = await _create_user(db_session, f"limit-emp-{idx}@example.com", f"Сотр {idx}")
            await _add_member(db_session, org, u)

        extra = await _create_user(
            db_session, "limit-extra@example.com", "Шестой", created_by_org_id=org.id
        )

        resp = await client.post(
            f"/api/v1/organizations/{org.id}/members/attach",
            headers=owner_headers,
            json={"user_id": str(extra.id)},
        )
        assert resp.status_code == 402
        assert resp.json()["error"]["code"] == "PLAN_LIMIT_REACHED"


class TestMultiOrgVisibilityAfterAttach:
    """После привязки во вторую организацию `GET /organizations` отдаёт корректные права."""

    async def test_user_sees_both_orgs_with_distinct_roles_and_permissions(
        self,
        db_session: AsyncSession,
        client: AsyncClient,
        owner: User,
        owner_headers: dict[str, str],
        org: Organization,
    ):
        org_b = await _create_org(db_session, owner, "Кофейня Б")
        multi_user = await _create_user(db_session, "multi@example.com", "Мульти Юзер")
        await _add_member(db_session, org, multi_user, role=MemberRole.admin)

        profile_b = await _create_profile(
            db_session, org_b, {"shifts": "view", "checklists": "manage"}, name="Контролёр"
        )
        role_b = await _create_role(db_session, org_b, "Ревизор")

        attach_resp = await client.post(
            f"/api/v1/organizations/{org_b.id}/members/attach",
            headers=owner_headers,
            json={
                "user_id": str(multi_user.id),
                "role": "employee",
                "role_id": str(role_b.id),
                "access_profile_id": str(profile_b.id),
            },
        )
        assert attach_resp.status_code == 201, attach_resp.text

        multi_headers = await _login_headers(client, "multi@example.com")
        orgs_resp = await client.get("/api/v1/organizations", headers=multi_headers)
        assert orgs_resp.status_code == 200, orgs_resp.text
        items = orgs_resp.json()["data"]["items"]
        by_org_id = {item["id"]: item for item in items}

        assert set(by_org_id.keys()) == {str(org.id), str(org_b.id)}

        org_a_data = by_org_id[str(org.id)]
        assert org_a_data["my_role"] == "admin"
        assert org_a_data["my_permissions"] == full_permissions()
        assert org_a_data["my_access_profile"] is None

        org_b_data = by_org_id[str(org_b.id)]
        assert org_b_data["my_role"] == "employee"
        assert org_b_data["my_permissions"] == {"shifts": "view", "checklists": "manage"}
        assert org_b_data["my_access_profile"] == {"id": str(profile_b.id), "name": "Контролёр"}
        assert org_b_data["my_custom_role"]["id"] == str(role_b.id)
        assert org_b_data["my_custom_role"]["name"] == "Ревизор"
