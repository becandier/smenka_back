"""checklist_notifications: CRUD правил уведомлений в шаблоне чек-листа и
настройка `checklist_incomplete_notify`.

Покрывает: создание с правилами, обновление на месте по `id`, создание без `id`,
удаление отсутствующих, `PATCH` без поля, лимит 5, дубль, чужой `id`, валидацию
полей, права `checklist_templates` view/manage, выдачу в списке и детали.
"""

import uuid
from typing import Any

import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from src.app.core.security import hash_password
from src.app.models.access_profile import OrganizationAccessProfile
from src.app.models.organization import MemberRole, Organization, OrganizationMember
from src.app.models.organization_settings import OrganizationSettings
from src.app.models.user import User

PASSWORD = "Test1234"


async def _create_user(db_session: AsyncSession, email: str, name: str) -> User:
    user = User(
        id=uuid.uuid4(),
        email=email,
        password_hash=hash_password(PASSWORD),
        name=name,
        is_verified=True,
    )
    db_session.add(user)
    await db_session.commit()
    return user


async def _login(client: AsyncClient, email: str) -> dict[str, str]:
    resp = await client.post("/api/v1/auth/login", json={"email": email, "password": PASSWORD})
    assert resp.status_code == 200, resp.text
    return {"Authorization": f"Bearer {resp.json()['data']['access_token']}"}


async def _employee_headers(
    db_session: AsyncSession,
    client: AsyncClient,
    org: Organization,
    permissions: dict[str, str] | None,
) -> dict[str, str]:
    email = f"cnr-{uuid.uuid4().hex[:8]}@example.com"
    user = await _create_user(db_session, email, "Сотрудник")
    profile_id = None
    if permissions is not None:
        profile = OrganizationAccessProfile(
            organization_id=org.id,
            name=f"Профиль {uuid.uuid4().hex[:6]}",
            permissions=permissions,
        )
        db_session.add(profile)
        await db_session.flush()
        profile_id = profile.id
    db_session.add(
        OrganizationMember(
            organization_id=org.id,
            user_id=user.id,
            role=MemberRole.employee,
            access_profile_id=profile_id,
        )
    )
    await db_session.commit()
    return await _login(client, email)


@pytest.fixture
async def owner(db_session: AsyncSession) -> User:
    return await _create_user(db_session, "cnr-owner@example.com", "Владелец")


@pytest.fixture
async def owner_headers(owner: User, client: AsyncClient) -> dict[str, str]:
    return await _login(client, "cnr-owner@example.com")


@pytest.fixture
async def org(db_session: AsyncSession, owner: User) -> Organization:
    organization = Organization(name="Кофейня", owner_id=owner.id)
    db_session.add(organization)
    await db_session.flush()
    db_session.add(OrganizationSettings(organization_id=organization.id))
    await db_session.commit()
    return organization


def _tpl_url(org_id: uuid.UUID, template_id: str | None = None) -> str:
    base = f"/api/v1/organizations/{org_id}/checklist-templates"
    return base if template_id is None else f"{base}/{template_id}"


def _rule(
    anchor: str = "after_start",
    offset: int = 60,
    recipient: str = "employee",
    rule_id: str | None = None,
) -> dict[str, Any]:
    body: dict[str, Any] = {"anchor": anchor, "offset_minutes": offset, "recipient": recipient}
    if rule_id is not None:
        body["id"] = rule_id
    return body


async def _create_template(
    client: AsyncClient,
    headers: dict[str, str],
    org_id: uuid.UUID,
    rules: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    body: dict[str, Any] = {"name": "Открытие", "type": "shift_start", "is_required": True}
    if rules is not None:
        body["notification_rules"] = rules
    resp = await client.post(_tpl_url(org_id), headers=headers, json=body)
    assert resp.status_code == 201, resp.text
    data: dict[str, Any] = resp.json()["data"]
    return data


def _shape(rules: list[dict[str, Any]]) -> list[tuple[str, int, str, int]]:
    return [(r["anchor"], r["offset_minutes"], r["recipient"], r["position"]) for r in rules]


class TestCreateAndRead:
    async def test_create_without_rules_returns_empty_list(
        self, client: AsyncClient, owner_headers: dict[str, str], org: Organization
    ) -> None:
        data = await _create_template(client, owner_headers, org.id)
        assert data["notification_rules"] == []

    async def test_create_with_rules_positions_follow_array(
        self, client: AsyncClient, owner_headers: dict[str, str], org: Organization
    ) -> None:
        data = await _create_template(
            client,
            owner_headers,
            org.id,
            [_rule("after_start", 60, "employee"), _rule("before_end", 30, "managers")],
        )
        assert _shape(data["notification_rules"]) == [
            ("after_start", 60, "employee", 0),
            ("before_end", 30, "managers", 1),
        ]
        assert all(uuid.UUID(r["id"]) for r in data["notification_rules"])

        detail = await client.get(_tpl_url(org.id, data["id"]), headers=owner_headers)
        assert detail.status_code == 200, detail.text
        assert detail.json()["data"]["notification_rules"] == data["notification_rules"]

        listing = await client.get(_tpl_url(org.id), headers=owner_headers)
        assert listing.status_code == 200, listing.text
        [item] = listing.json()["data"]["items"]
        assert item["notification_rules"] == data["notification_rules"]

    async def test_create_with_rule_id_is_not_found_and_creates_nothing(
        self, client: AsyncClient, owner_headers: dict[str, str], org: Organization
    ) -> None:
        resp = await client.post(
            _tpl_url(org.id),
            headers=owner_headers,
            json={
                "name": "Открытие",
                "type": "shift_start",
                "notification_rules": [_rule(rule_id=str(uuid.uuid4()))],
            },
        )
        assert resp.status_code == 404, resp.text
        assert resp.json()["error"]["code"] == "CHECKLIST_NOTIFICATION_RULE_NOT_FOUND"
        listing = await client.get(_tpl_url(org.id), headers=owner_headers)
        assert listing.json()["data"]["items"] == []


class TestPatchRules:
    async def test_update_in_place_create_and_delete_missing(
        self, client: AsyncClient, owner_headers: dict[str, str], org: Organization
    ) -> None:
        data = await _create_template(
            client,
            owner_headers,
            org.id,
            [_rule("after_start", 60, "employee"), _rule("after_start", 120, "managers")],
        )
        keep, drop = data["notification_rules"]

        resp = await client.patch(
            _tpl_url(org.id, data["id"]),
            headers=owner_headers,
            json={
                "notification_rules": [
                    _rule("before_end", 15, "managers"),
                    _rule("after_start", 90, "employee", rule_id=keep["id"]),
                ]
            },
        )
        assert resp.status_code == 200, resp.text
        rules = resp.json()["data"]["notification_rules"]
        assert _shape(rules) == [
            ("before_end", 15, "managers", 0),
            ("after_start", 90, "employee", 1),
        ]
        # Правило с id обновлено на месте (тот же id), новое получило свой id,
        # отсутствующее в списке удалено.
        assert rules[1]["id"] == keep["id"]
        assert rules[0]["id"] not in {keep["id"], drop["id"]}

        detail = await client.get(_tpl_url(org.id, data["id"]), headers=owner_headers)
        assert detail.json()["data"]["notification_rules"] == rules

    async def test_swap_values_of_two_rules(
        self, client: AsyncClient, owner_headers: dict[str, str], org: Organization
    ) -> None:
        data = await _create_template(
            client,
            owner_headers,
            org.id,
            [_rule("after_start", 60, "employee"), _rule("after_start", 120, "employee")],
        )
        first, second = data["notification_rules"]
        resp = await client.patch(
            _tpl_url(org.id, data["id"]),
            headers=owner_headers,
            json={
                "notification_rules": [
                    _rule("after_start", 120, "employee", rule_id=first["id"]),
                    _rule("after_start", 60, "employee", rule_id=second["id"]),
                ]
            },
        )
        assert resp.status_code == 200, resp.text
        rules = resp.json()["data"]["notification_rules"]
        assert [(r["id"], r["offset_minutes"]) for r in rules] == [
            (first["id"], 120),
            (second["id"], 60),
        ]

    async def test_patch_without_field_keeps_rules(
        self, client: AsyncClient, owner_headers: dict[str, str], org: Organization
    ) -> None:
        data = await _create_template(client, owner_headers, org.id, [_rule()])
        for body in ({"name": "Закрытие"}, {"name": "Закрытие", "notification_rules": None}):
            resp = await client.patch(
                _tpl_url(org.id, data["id"]), headers=owner_headers, json=body
            )
            assert resp.status_code == 200, resp.text
            assert resp.json()["data"]["name"] == "Закрытие"
            assert resp.json()["data"]["notification_rules"] == data["notification_rules"]

    async def test_patch_empty_list_deletes_all(
        self, client: AsyncClient, owner_headers: dict[str, str], org: Organization
    ) -> None:
        data = await _create_template(client, owner_headers, org.id, [_rule(), _rule(offset=5)])
        resp = await client.patch(
            _tpl_url(org.id, data["id"]),
            headers=owner_headers,
            json={"notification_rules": []},
        )
        assert resp.status_code == 200, resp.text
        assert resp.json()["data"]["notification_rules"] == []

    async def test_limit_five(
        self, client: AsyncClient, owner_headers: dict[str, str], org: Organization
    ) -> None:
        five = [_rule(offset=offset) for offset in (10, 20, 30, 40, 50)]
        data = await _create_template(client, owner_headers, org.id, five)
        assert len(data["notification_rules"]) == 5

        six = [*five, _rule(offset=60)]
        resp = await client.patch(
            _tpl_url(org.id, data["id"]), headers=owner_headers, json={"notification_rules": six}
        )
        assert resp.status_code == 422, resp.text
        assert resp.json()["error"]["code"] == "CHECKLIST_NOTIFICATION_RULES_LIMIT"

        resp = await client.post(
            _tpl_url(org.id),
            headers=owner_headers,
            json={"name": "X", "type": "shift_end", "notification_rules": six},
        )
        assert resp.status_code == 422, resp.text
        assert resp.json()["error"]["code"] == "CHECKLIST_NOTIFICATION_RULES_LIMIT"

    async def test_duplicate_rule_rejected(
        self, client: AsyncClient, owner_headers: dict[str, str], org: Organization
    ) -> None:
        data = await _create_template(client, owner_headers, org.id, [_rule()])
        existing_id = data["notification_rules"][0]["id"]

        for rules in (
            [_rule(), _rule()],
            [_rule(rule_id=existing_id), _rule()],
            [_rule(rule_id=existing_id), _rule(offset=5, rule_id=existing_id)],
        ):
            resp = await client.patch(
                _tpl_url(org.id, data["id"]),
                headers=owner_headers,
                json={"notification_rules": rules},
            )
            assert resp.status_code == 422, resp.text
            assert resp.json()["error"]["code"] == "CHECKLIST_NOTIFICATION_RULE_DUPLICATE"

        # Тот же offset, но другой адресат или точка отсчёта — не дубль.
        resp = await client.patch(
            _tpl_url(org.id, data["id"]),
            headers=owner_headers,
            json={
                "notification_rules": [
                    _rule(),
                    _rule(recipient="managers"),
                    _rule(anchor="before_end"),
                ]
            },
        )
        assert resp.status_code == 200, resp.text

    async def test_foreign_rule_id_not_found_and_nothing_changed(
        self, client: AsyncClient, owner_headers: dict[str, str], org: Organization
    ) -> None:
        own = await _create_template(client, owner_headers, org.id, [_rule()])
        other = await _create_template(client, owner_headers, org.id, [_rule(offset=30)])
        foreign_id = other["notification_rules"][0]["id"]

        for bad_id in (foreign_id, str(uuid.uuid4())):
            resp = await client.patch(
                _tpl_url(org.id, own["id"]),
                headers=owner_headers,
                json={"name": "Не применится", "notification_rules": [_rule(rule_id=bad_id)]},
            )
            assert resp.status_code == 404, resp.text
            assert resp.json()["error"]["code"] == "CHECKLIST_NOTIFICATION_RULE_NOT_FOUND"

        detail = await client.get(_tpl_url(org.id, own["id"]), headers=owner_headers)
        assert detail.json()["data"]["name"] == "Открытие"
        assert detail.json()["data"]["notification_rules"] == own["notification_rules"]
        other_detail = await client.get(_tpl_url(org.id, other["id"]), headers=owner_headers)
        assert other_detail.json()["data"]["notification_rules"] == other["notification_rules"]

    @pytest.mark.parametrize(
        "bad_rule",
        [
            {"anchor": "after_start", "offset_minutes": 0, "recipient": "employee"},
            {"anchor": "after_start", "offset_minutes": 1441, "recipient": "employee"},
            {"anchor": "whenever", "offset_minutes": 10, "recipient": "employee"},
            {"anchor": "after_start", "offset_minutes": 10, "recipient": "everyone"},
            {"anchor": "after_start", "recipient": "employee"},
        ],
    )
    async def test_invalid_fields_validation_error(
        self,
        client: AsyncClient,
        owner_headers: dict[str, str],
        org: Organization,
        bad_rule: dict[str, Any],
    ) -> None:
        data = await _create_template(client, owner_headers, org.id)
        resp = await client.patch(
            _tpl_url(org.id, data["id"]),
            headers=owner_headers,
            json={"notification_rules": [bad_rule]},
        )
        assert resp.status_code == 422, resp.text
        assert resp.json()["error"]["code"] == "VALIDATION_ERROR"

    async def test_offset_bounds_accepted(
        self, client: AsyncClient, owner_headers: dict[str, str], org: Organization
    ) -> None:
        data = await _create_template(
            client, owner_headers, org.id, [_rule(offset=1), _rule(offset=1440)]
        )
        assert [r["offset_minutes"] for r in data["notification_rules"]] == [1, 1440]


class TestPermissions:
    async def test_employee_without_profile_forbidden(
        self,
        client: AsyncClient,
        db_session: AsyncSession,
        owner_headers: dict[str, str],
        org: Organization,
    ) -> None:
        data = await _create_template(client, owner_headers, org.id, [_rule()])
        headers = await _employee_headers(db_session, client, org, None)
        assert (await client.get(_tpl_url(org.id), headers=headers)).status_code == 403
        resp = await client.patch(
            _tpl_url(org.id, data["id"]), headers=headers, json={"notification_rules": []}
        )
        assert resp.status_code == 403

    async def test_view_profile_reads_but_cannot_change(
        self,
        client: AsyncClient,
        db_session: AsyncSession,
        owner_headers: dict[str, str],
        org: Organization,
    ) -> None:
        data = await _create_template(client, owner_headers, org.id, [_rule()])
        headers = await _employee_headers(db_session, client, org, {"checklist_templates": "view"})
        detail = await client.get(_tpl_url(org.id, data["id"]), headers=headers)
        assert detail.status_code == 200, detail.text
        assert detail.json()["data"]["notification_rules"] == data["notification_rules"]

        resp = await client.patch(
            _tpl_url(org.id, data["id"]), headers=headers, json={"notification_rules": []}
        )
        assert resp.status_code == 403
        assert resp.json()["error"]["code"] == "FORBIDDEN"

    async def test_manage_profile_can_change(
        self,
        client: AsyncClient,
        db_session: AsyncSession,
        owner_headers: dict[str, str],
        org: Organization,
    ) -> None:
        data = await _create_template(client, owner_headers, org.id, [_rule()])
        headers = await _employee_headers(
            db_session, client, org, {"checklist_templates": "manage"}
        )
        resp = await client.patch(
            _tpl_url(org.id, data["id"]),
            headers=headers,
            json={"notification_rules": [_rule(recipient="managers")]},
        )
        assert resp.status_code == 200, resp.text
        assert _shape(resp.json()["data"]["notification_rules"]) == [
            ("after_start", 60, "managers", 0)
        ]


class TestIncompleteNotifySetting:
    async def test_default_true_and_patch(
        self, client: AsyncClient, owner_headers: dict[str, str], org: Organization
    ) -> None:
        url = f"/api/v1/organizations/{org.id}/settings"
        resp = await client.get(url, headers=owner_headers)
        assert resp.status_code == 200, resp.text
        assert resp.json()["data"]["checklist_incomplete_notify"] is True

        resp = await client.patch(
            url, headers=owner_headers, json={"checklist_incomplete_notify": False}
        )
        assert resp.status_code == 200, resp.text
        assert resp.json()["data"]["checklist_incomplete_notify"] is False

        resp = await client.get(url, headers=owner_headers)
        assert resp.json()["data"]["checklist_incomplete_notify"] is False
