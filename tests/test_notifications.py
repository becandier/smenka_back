# tests/test_notifications.py
"""Фича notifications: внутриапповый центр уведомлений (pull-модель)."""

import uuid
from typing import Any

from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from src.app.core.security import hash_password
from src.app.models.notification import Notification
from src.app.models.organization import Organization
from src.app.models.user import User


def _data(resp: Any) -> Any:
    return resp.json()["data"]


def _err(resp: Any) -> str:
    return resp.json()["error"]["code"]


async def _create_user(db_session: AsyncSession, email: str, name: str = "User") -> User:
    user = User(
        id=uuid.uuid4(),
        email=email,
        password_hash=hash_password("Test1234"),
        name=name,
        is_verified=True,
    )
    db_session.add(user)
    await db_session.commit()
    return user


async def _login_as(client: AsyncClient, email: str) -> dict[str, str]:
    resp = await client.post(
        "/api/v1/auth/login",
        json={"email": email, "password": "Test1234"},
    )
    token = resp.json()["data"]["access_token"]
    return {"Authorization": f"Bearer {token}"}


async def _make_notification(
    db_session: AsyncSession,
    user_id: uuid.UUID,
    *,
    type_: str = "test_assigned",
    title: str = "Вам назначен тест",
    body: str | None = None,
    payload: dict[str, Any] | None = None,
    is_read: bool = False,
    organization_id: uuid.UUID | None = None,
) -> Notification:
    n = Notification(
        user_id=user_id,
        organization_id=organization_id,
        type=type_,
        title=title,
        body=body,
        payload=payload,
        is_read=is_read,
    )
    db_session.add(n)
    await db_session.commit()
    return n


class TestListNotifications:
    async def test_empty(self, client: AsyncClient, auth_headers):
        resp = await client.get("/api/v1/notifications", headers=auth_headers)
        assert resp.status_code == 200
        data = _data(resp)
        assert data == {"items": [], "total": 0, "limit": 20, "offset": 0}

    async def test_lists_own_sorted_desc(
        self, client: AsyncClient, auth_headers, verified_user: User, db_session: AsyncSession
    ):
        await _make_notification(db_session, verified_user.id, title="First")
        await _make_notification(db_session, verified_user.id, title="Second")
        resp = await client.get("/api/v1/notifications", headers=auth_headers)
        data = _data(resp)
        assert data["total"] == 2
        assert [item["title"] for item in data["items"]] == ["Second", "First"]

    async def test_pagination(
        self, client: AsyncClient, auth_headers, verified_user: User, db_session: AsyncSession
    ):
        for i in range(5):
            await _make_notification(db_session, verified_user.id, title=f"N{i}")
        resp = await client.get(
            "/api/v1/notifications", headers=auth_headers, params={"limit": 2, "offset": 1}
        )
        data = _data(resp)
        assert data["total"] == 5
        assert data["limit"] == 2
        assert data["offset"] == 1
        assert len(data["items"]) == 2

    async def test_unread_filter(
        self, client: AsyncClient, auth_headers, verified_user: User, db_session: AsyncSession
    ):
        await _make_notification(db_session, verified_user.id, title="Read", is_read=True)
        await _make_notification(db_session, verified_user.id, title="Unread", is_read=False)
        resp = await client.get(
            "/api/v1/notifications", headers=auth_headers, params={"unread": "true"}
        )
        data = _data(resp)
        assert data["total"] == 1
        assert data["items"][0]["title"] == "Unread"

    async def test_isolation_by_user(
        self,
        client: AsyncClient,
        auth_headers,
        verified_user: User,
        db_session: AsyncSession,
    ):
        other = await _create_user(db_session, "other@example.com")
        await _make_notification(db_session, other.id, title="Not mine")
        resp = await client.get("/api/v1/notifications", headers=auth_headers)
        assert _data(resp)["items"] == []

    async def test_payload_and_body_roundtrip(
        self, client: AsyncClient, auth_headers, verified_user: User, db_session: AsyncSession
    ):
        payload = {"assignment_id": str(uuid.uuid4()), "test_title": "Т.Б.", "due_at": None}
        await _make_notification(
            db_session, verified_user.id, body="Пройдите тест", payload=payload
        )
        resp = await client.get("/api/v1/notifications", headers=auth_headers)
        item = _data(resp)["items"][0]
        assert item["type"] == "test_assigned"
        assert item["body"] == "Пройдите тест"
        assert item["payload"] == payload
        assert item["is_read"] is False

    async def test_organization_id_in_item(
        self, client: AsyncClient, auth_headers, verified_user: User, db_session: AsyncSession
    ):
        """checklist_notifications (дополнение): `organization_id` верхнего уровня —
        админке нужен контекст и для типов, у которых его нет в payload."""
        org = Organization(name="Кофейня", owner_id=verified_user.id)
        db_session.add(org)
        await db_session.flush()
        await _make_notification(
            db_session, verified_user.id, type_="shift_manual_changed", organization_id=org.id
        )
        await _make_notification(db_session, verified_user.id, title="Платформенное")
        resp = await client.get("/api/v1/notifications", headers=auth_headers)
        items = _data(resp)["items"]
        assert [item["organization_id"] for item in items] == [None, str(org.id)]

    async def test_requires_auth(self, client: AsyncClient):
        resp = await client.get("/api/v1/notifications")
        assert resp.status_code == 401


class TestUnreadCount:
    async def test_counts_only_unread_own(
        self,
        client: AsyncClient,
        auth_headers,
        verified_user: User,
        db_session: AsyncSession,
    ):
        await _make_notification(db_session, verified_user.id, is_read=False)
        await _make_notification(db_session, verified_user.id, is_read=False)
        await _make_notification(db_session, verified_user.id, is_read=True)
        other = await _create_user(db_session, "other2@example.com")
        await _make_notification(db_session, other.id, is_read=False)

        resp = await client.get("/api/v1/notifications/unread-count", headers=auth_headers)
        assert resp.status_code == 200
        assert _data(resp) == {"count": 2}

    async def test_zero_when_none(self, client: AsyncClient, auth_headers):
        resp = await client.get("/api/v1/notifications/unread-count", headers=auth_headers)
        assert _data(resp) == {"count": 0}


class TestMarkRead:
    async def test_marks_read_and_sets_read_at(
        self, client: AsyncClient, auth_headers, verified_user: User, db_session: AsyncSession
    ):
        n = await _make_notification(db_session, verified_user.id)
        resp = await client.post(f"/api/v1/notifications/{n.id}/read", headers=auth_headers)
        assert resp.status_code == 200
        data = _data(resp)
        assert data["is_read"] is True

        count_resp = await client.get("/api/v1/notifications/unread-count", headers=auth_headers)
        assert _data(count_resp)["count"] == 0

    async def test_idempotent(
        self, client: AsyncClient, auth_headers, verified_user: User, db_session: AsyncSession
    ):
        n = await _make_notification(db_session, verified_user.id)
        first = await client.post(f"/api/v1/notifications/{n.id}/read", headers=auth_headers)
        second = await client.post(f"/api/v1/notifications/{n.id}/read", headers=auth_headers)
        assert first.status_code == 200
        assert second.status_code == 200
        assert _data(first)["is_read"] is True
        assert _data(second)["is_read"] is True

    async def test_not_found(self, client: AsyncClient, auth_headers):
        resp = await client.post(
            f"/api/v1/notifications/{uuid.uuid4()}/read", headers=auth_headers
        )
        assert resp.status_code == 404
        assert _err(resp) == "NOTIFICATION_NOT_FOUND"

    async def test_cannot_read_others_notification(
        self,
        client: AsyncClient,
        auth_headers,
        db_session: AsyncSession,
    ):
        other = await _create_user(db_session, "other3@example.com")
        n = await _make_notification(db_session, other.id)
        resp = await client.post(f"/api/v1/notifications/{n.id}/read", headers=auth_headers)
        assert resp.status_code == 404
        assert _err(resp) == "NOTIFICATION_NOT_FOUND"


class TestMarkAllRead:
    async def test_marks_only_own_unread(
        self,
        client: AsyncClient,
        auth_headers,
        verified_user: User,
        db_session: AsyncSession,
    ):
        await _make_notification(db_session, verified_user.id, is_read=False)
        await _make_notification(db_session, verified_user.id, is_read=False)
        already_read = await _make_notification(db_session, verified_user.id, is_read=True)
        other = await _create_user(db_session, "other4@example.com")
        other_notification = await _make_notification(db_session, other.id, is_read=False)

        resp = await client.post("/api/v1/notifications/read-all", headers=auth_headers)
        assert resp.status_code == 200
        assert _data(resp) == {"updated": 2}

        count_resp = await client.get("/api/v1/notifications/unread-count", headers=auth_headers)
        assert _data(count_resp)["count"] == 0

        await db_session.refresh(already_read)
        assert already_read.is_read is True
        await db_session.refresh(other_notification)
        assert other_notification.is_read is False  # чужое не тронуто

    async def test_no_unread_returns_zero(self, client: AsyncClient, auth_headers):
        resp = await client.post("/api/v1/notifications/read-all", headers=auth_headers)
        assert _data(resp) == {"updated": 0}


class TestOrganizationFilter:
    async def test_list_unread_count_and_read_all_by_organization_id(
        self,
        client: AsyncClient,
        auth_headers,
        verified_user: User,
        db_session: AsyncSession,
    ):
        other_owner = await _create_user(db_session, "org-filter-owner@example.com")
        # Пользователь даже не обязан состоять в организации сейчас (мог выйти).
        org_a = Organization(name="Org A", owner_id=other_owner.id)
        org_b = Organization(name="Org B", owner_id=other_owner.id)
        db_session.add_all([org_a, org_b])
        await db_session.commit()

        n_a1 = await _make_notification(
            db_session,
            verified_user.id,
            title="A unread 1",
            organization_id=org_a.id,
            is_read=False,
        )
        await _make_notification(
            db_session,
            verified_user.id,
            title="A read",
            organization_id=org_a.id,
            is_read=True,
        )
        await _make_notification(
            db_session,
            verified_user.id,
            title="A unread 2",
            organization_id=org_a.id,
            is_read=False,
        )
        n_b = await _make_notification(
            db_session,
            verified_user.id,
            title="B unread",
            organization_id=org_b.id,
            is_read=False,
        )
        n_personal = await _make_notification(
            db_session,
            verified_user.id,
            title="Personal unread",
            organization_id=None,
            is_read=False,
        )

        # GET /notifications?organization_id=org_a
        list_a = await client.get(
            "/api/v1/notifications",
            headers=auth_headers,
            params={"organization_id": str(org_a.id)},
        )
        assert list_a.status_code == 200
        data_a = _data(list_a)
        assert data_a["total"] == 3
        assert [item["title"] for item in data_a["items"]] == [
            "A unread 2",
            "A read",
            "A unread 1",
        ]

        # Комбинация organization_id + unread=true
        list_a_unread = await client.get(
            "/api/v1/notifications",
            headers=auth_headers,
            params={"organization_id": str(org_a.id), "unread": "true"},
        )
        assert _data(list_a_unread)["total"] == 2

        # GET /notifications/unread-count с фильтром и без
        cnt_all = await client.get("/api/v1/notifications/unread-count", headers=auth_headers)
        assert _data(cnt_all) == {"count": 4}
        cnt_a = await client.get(
            "/api/v1/notifications/unread-count",
            headers=auth_headers,
            params={"organization_id": str(org_a.id)},
        )
        assert _data(cnt_a) == {"count": 2}
        cnt_b = await client.get(
            "/api/v1/notifications/unread-count",
            headers=auth_headers,
            params={"organization_id": str(org_b.id)},
        )
        assert _data(cnt_b) == {"count": 1}

        # POST /notifications/read-all?organization_id=org_a — помечает только org_a
        read_a = await client.post(
            "/api/v1/notifications/read-all",
            headers=auth_headers,
            params={"organization_id": str(org_a.id)},
        )
        assert read_a.status_code == 200
        assert _data(read_a) == {"updated": 2}

        await db_session.refresh(n_a1)
        await db_session.refresh(n_b)
        await db_session.refresh(n_personal)
        assert n_a1.is_read is True
        assert n_b.is_read is False
        assert n_personal.is_read is False

        # Общий счётчик уменьшился ровно на 2 (остались B и Personal)
        cnt_after = await client.get("/api/v1/notifications/unread-count", headers=auth_headers)
        assert _data(cnt_after) == {"count": 2}
        cnt_a_after = await client.get(
            "/api/v1/notifications/unread-count",
            headers=auth_headers,
            params={"organization_id": str(org_a.id)},
        )
        assert _data(cnt_a_after) == {"count": 0}
