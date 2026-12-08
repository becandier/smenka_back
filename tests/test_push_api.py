"""web_push: API push-устройств, `GET /notifications/{id}`, `push_token` в logout."""

import base64
import uuid
from datetime import UTC, datetime, timedelta

import pytest
from httpx import AsyncClient
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from src.app.core import firebase
from src.app.core.config import get_settings
from src.app.core.security import hash_password
from src.app.models.notification import Notification, NotificationPushStatus
from src.app.models.push_device import PushApp, PushDevice, PushPlatform
from src.app.models.user import RefreshToken, User
from src.app.services import notification as notification_service
from tests.conftest import TEST_VAPID_KEY

settings = get_settings()

TOKEN = "fcm-token-" + "a" * 150


async def _make_user(session: AsyncSession, email: str) -> User:
    user = User(
        id=uuid.uuid4(),
        email=email,
        password_hash=hash_password("Test1234"),
        name="Push User",
        is_verified=True,
    )
    session.add(user)
    await session.commit()
    return user


async def _login(client: AsyncClient, email: str) -> dict[str, str]:
    response = await client.post(
        "/api/v1/auth/login", json={"email": email, "password": "Test1234"}
    )
    assert response.status_code == 200
    return response.json()["data"]


def _bearer(tokens: dict[str, str]) -> dict[str, str]:
    return {"Authorization": f"Bearer {tokens['access_token']}"}


async def _devices(session: AsyncSession) -> list[PushDevice]:
    # `populate_existing`, а не `expire_all()`: остальные объекты сессии (пользователи)
    # не истекают, и обращение к их полям не уходит в ленивую загрузку вне greenlet.
    return list(
        (
            await session.execute(
                select(PushDevice)
                .order_by(PushDevice.created_at)
                .execution_options(populate_existing=True)
            )
        ).scalars()
    )


def _device(user_id: uuid.UUID, token: str, *, last_seen_at: datetime) -> PushDevice:
    return PushDevice(
        user_id=user_id,
        token=token,
        app=PushApp.mobile,
        platform=PushPlatform.web,
        created_at=last_seen_at,
        last_seen_at=last_seen_at,
    )


async def _register(
    client: AsyncClient, headers: dict[str, str], token: str = TOKEN, **extra: object
) -> dict[str, object]:
    body = {"token": token, "app": "mobile", "platform": "web", **extra}
    response = await client.post("/api/v1/push/devices", json=body, headers=headers)
    assert response.status_code == 201, response.text
    return response.json()["data"]


class TestPushConfig:
    @pytest.mark.usefixtures("push_enabled")
    async def test_enabled_with_credentials_and_vapid(
        self, client: AsyncClient, auth_headers: dict[str, str]
    ):
        response = await client.get("/api/v1/push/config", headers=auth_headers)
        assert response.status_code == 200
        assert response.json() == {
            "data": {"enabled": True, "web_vapid_key": TEST_VAPID_KEY},
            "error": None,
        }

    @pytest.mark.usefixtures("push_disabled")
    async def test_disabled_without_credentials(
        self, client: AsyncClient, auth_headers: dict[str, str]
    ):
        response = await client.get("/api/v1/push/config", headers=auth_headers)
        assert response.json()["data"] == {"enabled": False, "web_vapid_key": None}

    @pytest.mark.usefixtures("push_enabled")
    async def test_disabled_without_vapid_key(
        self,
        client: AsyncClient,
        auth_headers: dict[str, str],
        monkeypatch: pytest.MonkeyPatch,
    ):
        monkeypatch.setattr(settings, "firebase_web_vapid_key", "")
        response = await client.get("/api/v1/push/config", headers=auth_headers)
        assert response.json()["data"] == {"enabled": False, "web_vapid_key": None}

    @pytest.mark.parametrize(
        "raw",
        [
            "not base64 !!!",
            base64.b64encode(b"not json").decode(),
            base64.b64encode(b"[1, 2]").decode(),
            base64.b64encode(b'{"type": "service_account"}').decode(),
        ],
    )
    @pytest.mark.usefixtures("push_disabled")
    async def test_invalid_credentials_disable_push(
        self,
        client: AsyncClient,
        auth_headers: dict[str, str],
        monkeypatch: pytest.MonkeyPatch,
        raw: str,
    ):
        monkeypatch.setattr(settings, "firebase_credentials_b64", raw)
        firebase.reset_firebase_app()
        response = await client.get("/api/v1/push/config", headers=auth_headers)
        assert response.status_code == 200
        assert response.json()["data"]["enabled"] is False
        assert firebase.credentials_status() == "invalid"

    @pytest.mark.usefixtures("push_enabled")
    async def test_credentials_with_line_breaks_accepted(
        self, monkeypatch: pytest.MonkeyPatch, firebase_credentials_b64: str
    ):
        """`base64` на Linux переносит строки через 76 символов."""
        raw = firebase_credentials_b64
        wrapped = "\n".join(raw[i : i + 76] for i in range(0, len(raw), 76))
        monkeypatch.setattr(settings, "firebase_credentials_b64", wrapped)
        firebase.reset_firebase_app()
        assert firebase.push_enabled() is True

    async def test_requires_auth(self, client: AsyncClient):
        response = await client.get("/api/v1/push/config")
        assert response.status_code in (401, 403)


class TestStartupLog:
    @pytest.mark.parametrize(
        ("fixture", "vapid", "event"),
        [
            ("push_disabled", TEST_VAPID_KEY, "push_disabled"),
            ("push_enabled", "", "push_web_vapid_key_missing"),
            ("push_enabled", TEST_VAPID_KEY, "push_enabled"),
        ],
    )
    def test_log_push_status(
        self,
        request: pytest.FixtureRequest,
        monkeypatch: pytest.MonkeyPatch,
        fixture: str,
        vapid: str,
        event: str,
    ):
        request.getfixturevalue(fixture)
        monkeypatch.setattr(settings, "firebase_web_vapid_key", vapid)
        events: list[tuple[str, str, dict[str, object]]] = []

        class _Recorder:
            def warning(self, name: str, **kw: object) -> None:
                events.append(("warning", name, kw))

            def info(self, name: str, **kw: object) -> None:
                events.append(("info", name, kw))

        monkeypatch.setattr(firebase, "logger", _Recorder())
        firebase.log_push_status("api")
        assert [e[1] for e in events] == [event]
        if event == "push_disabled":
            assert events[0][0] == "warning"
            assert events[0][2] == {"component": "api", "reason": "credentials_missing"}


class TestRegisterDevice:
    async def test_creates_device(
        self, client: AsyncClient, auth_headers: dict[str, str], db_session: AsyncSession
    ):
        data = await _register(client, auth_headers, user_agent="  Mozilla/5.0 " + "x" * 600)
        assert set(data) == {"id", "app", "platform", "created_at"}
        assert data["app"] == "mobile"
        assert data["platform"] == "web"

        [device] = await _devices(db_session)
        assert str(device.id) == data["id"]
        assert device.token == TOKEN
        assert device.user_agent is not None
        assert len(device.user_agent) == 512
        assert device.user_agent.startswith("Mozilla/5.0")
        assert device.failure_count == 0
        assert device.last_success_at is None

    async def test_same_token_same_user_is_idempotent(
        self, client: AsyncClient, auth_headers: dict[str, str], db_session: AsyncSession
    ):
        first = await _register(client, auth_headers)
        [before] = await _devices(db_session)
        seen_before = before.last_seen_at

        second = await _register(client, auth_headers, app="admin")
        assert second["id"] == first["id"]
        assert second["created_at"] == first["created_at"]
        assert second["app"] == "admin"

        [after] = await _devices(db_session)
        assert after.app == PushApp.admin
        assert after.last_seen_at >= seen_before

    async def test_token_moves_to_other_user(
        self,
        client: AsyncClient,
        auth_headers: dict[str, str],
        verified_user: User,
        db_session: AsyncSession,
    ):
        first_user_id = verified_user.id
        first = await _register(client, auth_headers)
        device = (await _devices(db_session))[0]
        device.last_success_at = datetime.now(UTC)
        device.failure_count = 3
        await db_session.commit()

        other = await _make_user(db_session, "other@example.com")
        other_id = other.id
        other_headers = _bearer(await _login(client, "other@example.com"))
        moved = await _register(client, other_headers, app="admin")

        assert moved["id"] == first["id"]
        [device] = await _devices(db_session)
        assert device.user_id == other_id
        assert device.user_id != first_user_id
        assert device.app == PushApp.admin
        assert device.last_success_at is None
        assert device.failure_count == 0

    async def test_eleventh_device_evicts_oldest_last_seen(
        self,
        client: AsyncClient,
        auth_headers: dict[str, str],
        verified_user: User,
        db_session: AsyncSession,
    ):
        base = datetime.now(UTC) - timedelta(days=1)
        # Самое старое last_seen_at — у token-5, а не у первого созданного.
        for i in range(10):
            seen = base + timedelta(minutes=i) if i != 5 else base - timedelta(days=1)
            db_session.add(_device(verified_user.id, f"token-{i}", last_seen_at=seen))
        await db_session.commit()

        new = await _register(client, auth_headers, token="token-new")

        devices = await _devices(db_session)
        tokens = {d.token for d in devices}
        assert len(devices) == 10
        assert "token-5" not in tokens
        assert "token-new" in tokens
        assert new["id"] in {str(d.id) for d in devices}

    async def test_limit_counts_only_own_devices(
        self,
        client: AsyncClient,
        auth_headers: dict[str, str],
        db_session: AsyncSession,
    ):
        other = await _make_user(db_session, "other@example.com")
        now = datetime.now(UTC)
        for i in range(10):
            db_session.add(_device(other.id, f"other-{i}", last_seen_at=now))
        await db_session.commit()

        await _register(client, auth_headers)
        assert len(await _devices(db_session)) == 11

    async def test_max_length_token_accepted(
        self, client: AsyncClient, auth_headers: dict[str, str], db_session: AsyncSession
    ):
        """4096 символов не помещаются в строку btree-индекса — уникальность по md5."""
        token = "t" * 4096
        first = await _register(client, auth_headers, token=token)
        second = await _register(client, auth_headers, token=token)
        assert first["id"] == second["id"]
        [device] = await _devices(db_session)
        assert device.token == token

    @pytest.mark.parametrize(
        "body",
        [
            {"token": "", "app": "mobile", "platform": "web"},
            {"token": "   ", "app": "mobile", "platform": "web"},
            {"token": "t" * 4097, "app": "mobile", "platform": "web"},
            {"token": "t", "app": "desktop", "platform": "web"},
            {"token": "t", "app": "mobile", "platform": "windows"},
            {"app": "mobile", "platform": "web"},
        ],
    )
    async def test_validation(
        self,
        client: AsyncClient,
        auth_headers: dict[str, str],
        db_session: AsyncSession,
        body: dict[str, str],
    ):
        response = await client.post("/api/v1/push/devices", json=body, headers=auth_headers)
        assert response.status_code == 422
        assert response.json()["error"]["code"] == "VALIDATION_ERROR"
        assert await _devices(db_session) == []

    async def test_requires_auth(self, client: AsyncClient):
        response = await client.post(
            "/api/v1/push/devices", json={"token": "t", "app": "mobile", "platform": "web"}
        )
        assert response.status_code in (401, 403)


class TestDeleteDevice:
    async def test_delete_own(
        self, client: AsyncClient, auth_headers: dict[str, str], db_session: AsyncSession
    ):
        data = await _register(client, auth_headers)
        response = await client.delete(f"/api/v1/push/devices/{data['id']}", headers=auth_headers)
        assert response.status_code == 204
        assert response.content == b""
        assert await _devices(db_session) == []

        again = await client.delete(f"/api/v1/push/devices/{data['id']}", headers=auth_headers)
        assert again.status_code == 404
        assert again.json()["error"]["code"] == "PUSH_DEVICE_NOT_FOUND"

    async def test_foreign_device_is_404_and_kept(
        self, client: AsyncClient, auth_headers: dict[str, str], db_session: AsyncSession
    ):
        other = await _make_user(db_session, "other@example.com")
        device = _device(other.id, "other-token", last_seen_at=datetime.now(UTC))
        db_session.add(device)
        await db_session.commit()

        response = await client.delete(f"/api/v1/push/devices/{device.id}", headers=auth_headers)
        assert response.status_code == 404
        assert response.json() == {
            "data": None,
            "error": {
                "code": "PUSH_DEVICE_NOT_FOUND",
                "message": "Устройство не найдено",
                "validation": None,
            },
        }
        assert len(await _devices(db_session)) == 1

    async def test_unknown_device_is_404(self, client: AsyncClient, auth_headers: dict[str, str]):
        url = f"/api/v1/push/devices/{uuid.uuid4()}"
        response = await client.delete(url, headers=auth_headers)
        assert response.status_code == 404
        assert response.json()["error"]["code"] == "PUSH_DEVICE_NOT_FOUND"


class TestLogoutPushToken:
    async def test_deletes_own_device(
        self, client: AsyncClient, verified_user: User, db_session: AsyncSession
    ):
        tokens = await _login(client, "test@example.com")
        await _register(client, _bearer(tokens))
        await _register(client, _bearer(tokens), token="second-browser")

        response = await client.post(
            "/api/v1/auth/logout",
            json={"refresh_token": tokens["refresh_token"], "push_token": TOKEN},
        )
        assert response.status_code == 200
        assert [d.token for d in await _devices(db_session)] == ["second-browser"]

    async def test_foreign_token_untouched(
        self, client: AsyncClient, verified_user: User, db_session: AsyncSession
    ):
        await _make_user(db_session, "other@example.com")
        other_tokens = await _login(client, "other@example.com")
        await _register(client, _bearer(other_tokens))

        tokens = await _login(client, "test@example.com")
        response = await client.post(
            "/api/v1/auth/logout",
            json={"refresh_token": tokens["refresh_token"], "push_token": TOKEN},
        )
        assert response.status_code == 200
        assert len(await _devices(db_session)) == 1

    @pytest.mark.parametrize("push_token", [None, "", "unknown-token", "x" * 10_000])
    async def test_absent_or_unknown_token_is_silent(
        self,
        client: AsyncClient,
        verified_user: User,
        db_session: AsyncSession,
        push_token: str | None,
    ):
        tokens = await _login(client, "test@example.com")
        await _register(client, _bearer(tokens))
        body: dict[str, object] = {"refresh_token": tokens["refresh_token"]}
        if push_token is not None:
            body["push_token"] = push_token
        response = await client.post("/api/v1/auth/logout", json=body)
        assert response.status_code == 200
        assert len(await _devices(db_session)) == 1

        db_session.expire_all()
        revoked = (
            await db_session.execute(
                select(RefreshToken.revoked).where(RefreshToken.token == tokens["refresh_token"])
            )
        ).scalar_one()
        assert revoked is True

    async def test_repeated_logout_still_deletes_device(
        self, client: AsyncClient, verified_user: User, db_session: AsyncSession
    ):
        """Повторный выход (после сбоя сети) по уже отозванному refresh-токену всё
        равно останавливает push этого браузера."""
        tokens = await _login(client, "test@example.com")
        await _register(client, _bearer(tokens))
        first = await client.post(
            "/api/v1/auth/logout", json={"refresh_token": tokens["refresh_token"]}
        )
        assert first.status_code == 200

        second = await client.post(
            "/api/v1/auth/logout",
            json={"refresh_token": tokens["refresh_token"], "push_token": TOKEN},
        )
        assert second.status_code == 200
        assert await _devices(db_session) == []

    async def test_unknown_refresh_token_is_silent(
        self, client: AsyncClient, verified_user: User, db_session: AsyncSession
    ):
        tokens = await _login(client, "test@example.com")
        await _register(client, _bearer(tokens))
        response = await client.post(
            "/api/v1/auth/logout",
            json={"refresh_token": "garbage", "push_token": TOKEN},
        )
        assert response.status_code == 200
        assert len(await _devices(db_session)) == 1


class TestGetNotification:
    async def _notification(self, session: AsyncSession, user_id: uuid.UUID) -> Notification:
        notification = await notification_service.create_notification(
            session,
            user_id=user_id,
            type="test_assigned",
            title="Назначен тест",
            body="Пройдите тест",
            payload={"assignment_id": "a1"},
        )
        await session.commit()
        return notification

    async def test_own(
        self,
        client: AsyncClient,
        auth_headers: dict[str, str],
        verified_user: User,
        db_session: AsyncSession,
    ):
        notification = await self._notification(db_session, verified_user.id)
        response = await client.get(
            f"/api/v1/notifications/{notification.id}", headers=auth_headers
        )
        assert response.status_code == 200
        data = response.json()["data"]

        listed = await client.get("/api/v1/notifications", headers=auth_headers)
        assert data == listed.json()["data"]["items"][0]
        assert data["id"] == str(notification.id)
        assert data["payload"] == {"assignment_id": "a1"}
        assert "push_status" not in data
        assert "push_processed_at" not in data

    async def test_foreign_and_missing_are_404(
        self, client: AsyncClient, auth_headers: dict[str, str], db_session: AsyncSession
    ):
        other = await _make_user(db_session, "other@example.com")
        foreign = await self._notification(db_session, other.id)
        for notification_id in (foreign.id, uuid.uuid4()):
            response = await client.get(
                f"/api/v1/notifications/{notification_id}", headers=auth_headers
            )
            assert response.status_code == 404
            assert response.json()["error"]["code"] == "NOTIFICATION_NOT_FOUND"

    async def test_unread_count_route_still_works(
        self, client: AsyncClient, auth_headers: dict[str, str]
    ):
        response = await client.get("/api/v1/notifications/unread-count", headers=auth_headers)
        assert response.status_code == 200
        assert response.json()["data"] == {"count": 0}


class TestNotificationPushStatusDefault:
    async def test_new_notifications_are_pending(
        self, db_session: AsyncSession, verified_user: User
    ):
        single = await notification_service.create_notification(
            db_session, user_id=verified_user.id, type="test_assigned", title="t"
        )
        bulk = await notification_service.bulk_create_notifications(
            db_session,
            [
                notification_service.NotificationInput(
                    user_id=verified_user.id, type="x", title="t"
                )
            ],
        )
        await db_session.commit()
        assert single.push_status == NotificationPushStatus.pending
        assert bulk[0].push_status == NotificationPushStatus.pending
        db_session.expire_all()
        rows = (
            await db_session.execute(
                select(
                    Notification.push_status,
                    func.count(),
                    func.count(Notification.push_processed_at),
                ).group_by(Notification.push_status)
            )
        ).all()
        assert rows == [(NotificationPushStatus.pending, 2, 0)]
