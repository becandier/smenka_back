"""web_push: отправка push по уведомлениям (P1–P8).

FCM мокается на границе `firebase_admin.messaging.send_each`, БД реальная. Задачи
Celery гоняются через отдельное синхронное подключение (как в `test_tasks.py`),
поэтому тесты модуля коммитят по-настоящему (`db_real_commit`): Beat-задача видит
только закоммиченное — это и проверяется.
"""

import json
import uuid
from collections.abc import Generator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from firebase_admin import exceptions as fb_exceptions
from firebase_admin import messaging
from sqlalchemy import create_engine, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session, sessionmaker

from src.app.core.security import hash_password
from src.app.models.notification import Notification, NotificationPushStatus
from src.app.models.push_device import PushApp, PushDevice, PushPlatform
from src.app.models.user import User
from src.app.services import push as push_service
from src.app.services.push import Outcome
from src.app.tasks import push as push_tasks
from tests.conftest import TEST_DATABASE_URL_SYNC

pytestmark = pytest.mark.db_real_commit

sync_test_engine = create_engine(TEST_DATABASE_URL_SYNC, echo=False)
sync_test_session_factory = sessionmaker(sync_test_engine, expire_on_commit=False)


@contextmanager
def get_sync_test_session() -> Generator[Session]:
    session = sync_test_session_factory()
    try:
        yield session
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


class FakeFcm:
    """Подмена `messaging.send_each`: успех по умолчанию, ошибка — по токену или
    по уведомлению (`errors_by_notification`)."""

    def __init__(self) -> None:
        self.calls: list[list[Any]] = []
        self.errors: dict[str, BaseException] = {}
        self.errors_by_notification: dict[str, BaseException] = {}
        self.raise_error: BaseException | None = None

    def _error(self, message: Any) -> BaseException | None:
        notification_id = (message.data or {}).get("notification_id")
        by_notification = self.errors_by_notification.get(notification_id)
        return by_notification or self.errors.get(message.token)

    def __call__(self, messages: list[Any], dry_run: bool = False, app: Any = None) -> Any:
        assert app is not None
        self.calls.append(list(messages))
        if self.raise_error is not None:
            raise self.raise_error
        return messaging.BatchResponse(
            [
                messaging.SendResponse(None, error)
                if (error := self._error(m)) is not None
                else messaging.SendResponse({"name": f"projects/p/messages/{i}"}, None)
                for i, m in enumerate(messages)
            ]
        )

    @property
    def messages(self) -> list[Any]:
        return [m for call in self.calls for m in call]

    @property
    def tokens(self) -> list[str]:
        return sorted(m.token for m in self.messages)


@pytest.fixture
def fcm(monkeypatch: pytest.MonkeyPatch) -> FakeFcm:
    fake = FakeFcm()
    monkeypatch.setattr(messaging, "send_each", fake)
    return fake


@pytest.fixture
def retries() -> Generator[MagicMock]:
    with patch.object(push_tasks.retry_push_delivery, "apply_async") as mocked:
        yield mocked


@pytest.fixture(autouse=True)
def _sync_session() -> Generator[None]:
    with patch("src.app.tasks.push.get_sync_session", get_sync_test_session):
        yield


def _dispatch() -> None:
    push_tasks.dispatch_push_notifications()


async def _user(session: AsyncSession) -> User:
    user = User(
        id=uuid.uuid4(),
        email=f"push-{uuid.uuid4().hex[:8]}@example.com",
        password_hash=hash_password("Test1234"),
        name="Push User",
        is_verified=True,
    )
    session.add(user)
    await session.commit()
    return user


async def _device(
    session: AsyncSession,
    user: User,
    token: str,
    *,
    app: PushApp = PushApp.mobile,
    failure_count: int = 0,
) -> PushDevice:
    device = PushDevice(
        user_id=user.id,
        token=token,
        app=app,
        platform=PushPlatform.web,
        failure_count=failure_count,
    )
    session.add(device)
    await session.commit()
    return device


async def _notification(
    session: AsyncSession,
    user: User,
    *,
    type_: str = "test_assigned",
    title: str = "Назначен тест",
    body: str | None = "Пройдите тест до пятницы",
    payload: dict[str, Any] | None = None,
    organization_id: uuid.UUID | None = None,
    created_at: datetime | None = None,
    commit: bool = True,
) -> Notification:
    notification = Notification(
        user_id=user.id,
        type=type_,
        title=title,
        body=body,
        payload=payload,
        organization_id=organization_id,
    )
    if created_at is not None:
        notification.created_at = created_at
    session.add(notification)
    if commit:
        await session.commit()
    else:
        await session.flush()
    return notification


# `populate_existing` перечитывает строку, не истекая остальные объекты сессии:
# после `expire_all()` обращение к их полям в async-тесте — ленивая загрузка вне
# greenlet (MissingGreenlet).
async def _reload_notification(session: AsyncSession, notification_id: uuid.UUID) -> Notification:
    return (
        await session.execute(
            select(Notification)
            .where(Notification.id == notification_id)
            .execution_options(populate_existing=True)
        )
    ).scalar_one()


async def _reload_device(session: AsyncSession, device_id: uuid.UUID) -> PushDevice | None:
    return (
        await session.execute(
            select(PushDevice)
            .where(PushDevice.id == device_id)
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()


@pytest.mark.usefixtures("push_enabled")
class TestDispatch:
    async def test_sends_to_all_devices_of_recipient(
        self, db_session: AsyncSession, fcm: FakeFcm, retries: MagicMock
    ):
        user = await _user(db_session)
        other = await _user(db_session)
        mobile = await _device(db_session, user, "token-mobile")
        admin = await _device(db_session, user, "token-admin", app=PushApp.admin)
        await _device(db_session, other, "token-other")
        notification = await _notification(db_session, user)

        _dispatch()

        assert fcm.tokens == ["token-admin", "token-mobile"]
        saved = await _reload_notification(db_session, notification.id)
        assert saved.push_status == NotificationPushStatus.sent
        assert saved.push_processed_at is not None
        for device_id in (mobile.id, admin.id):
            device = await _reload_device(db_session, device_id)
            assert device is not None
            assert device.last_success_at is not None
            assert device.failure_count == 0
        retries.assert_not_called()

    async def test_only_committed_notifications_are_pushed(
        self, db_session: AsyncSession, test_session_factory: Any, fcm: FakeFcm
    ):
        user = await _user(db_session)
        await _device(db_session, user, "token-1")

        async with test_session_factory() as other_session:
            await _notification(other_session, user, commit=False)
            _dispatch()  # строка ещё не закоммичена — Beat её не видит
            assert fcm.calls == []
            await other_session.rollback()

        _dispatch()
        assert fcm.calls == []
        rows = (await db_session.execute(select(Notification))).scalars().all()
        assert rows == []

    async def test_processed_once(self, db_session: AsyncSession, fcm: FakeFcm):
        user = await _user(db_session)
        await _device(db_session, user, "token-1")
        await _notification(db_session, user)

        _dispatch()
        _dispatch()
        assert len(fcm.messages) == 1

    async def test_concurrent_workers_skip_locked_rows(self, db_session: AsyncSession):
        user = await _user(db_session)
        await _device(db_session, user, "token-1")
        notification = await _notification(db_session, user)

        first = sync_test_session_factory()
        second = sync_test_session_factory()
        try:
            claimed = push_service.claim_pending(first, enabled=True)
            assert [d.notification_id for d in claimed.deliveries] == [notification.id]
            # Строка заблокирована первым воркером — второй её пропускает, не ждёт.
            assert push_service.claim_pending(second, enabled=True).processed == 0
            first.commit()
            second.rollback()
            # После коммита уведомление уже не pending.
            assert push_service.claim_pending(second, enabled=True).processed == 0
        finally:
            first.close()
            second.close()

    async def test_stale_notification_skipped(self, db_session: AsyncSession, fcm: FakeFcm):
        user = await _user(db_session)
        await _device(db_session, user, "token-1")
        stale = await _notification(
            db_session, user, created_at=datetime.now(UTC) - timedelta(hours=6, minutes=1)
        )
        fresh = await _notification(
            db_session, user, created_at=datetime.now(UTC) - timedelta(hours=5, minutes=59)
        )

        _dispatch()

        assert (await _reload_notification(db_session, stale.id)).push_status == (
            NotificationPushStatus.skipped
        )
        assert (await _reload_notification(db_session, fresh.id)).push_status == (
            NotificationPushStatus.sent
        )
        assert [m.data["notification_id"] for m in fcm.messages] == [str(fresh.id)]

    async def test_without_devices_skipped(self, db_session: AsyncSession, fcm: FakeFcm):
        user = await _user(db_session)
        notification = await _notification(db_session, user)
        _dispatch()
        saved = await _reload_notification(db_session, notification.id)
        assert saved.push_status == NotificationPushStatus.skipped
        assert saved.push_processed_at is not None
        assert fcm.calls == []

    async def test_legacy_notifications_never_pushed(self, db_session: AsyncSession, fcm: FakeFcm):
        user = await _user(db_session)
        await _device(db_session, user, "token-1")
        legacy = await _notification(db_session, user)
        legacy.push_status = None
        await db_session.commit()

        _dispatch()

        saved = await _reload_notification(db_session, legacy.id)
        assert saved.push_status is None
        assert saved.push_processed_at is None
        assert fcm.calls == []

    async def test_more_than_one_batch(self, db_session: AsyncSession, fcm: FakeFcm):
        user = await _user(db_session)
        await _device(db_session, user, "token-1")
        total = push_service.PUSH_BATCH_SIZE + 3
        for _ in range(total):
            db_session.add(Notification(user_id=user.id, type="test_assigned", title="t"))
        await db_session.commit()

        _dispatch()

        assert len(fcm.messages) == total
        pending = (
            await db_session.execute(
                select(Notification).where(
                    Notification.push_status == NotificationPushStatus.pending
                )
            )
        ).all()
        assert pending == []

    async def test_failure_of_one_notification_does_not_stop_batch(
        self, db_session: AsyncSession, fcm: FakeFcm, monkeypatch: pytest.MonkeyPatch
    ):
        user = await _user(db_session)
        await _device(db_session, user, "token-1")
        good_before = await _notification(db_session, user, title="первое")
        broken = await _notification(db_session, user, title="сломанное")
        good_after = await _notification(db_session, user, title="третье")

        real_build_data = push_service.build_data

        def flaky(notification: Notification) -> dict[str, str]:
            if notification.id == broken.id:
                raise RuntimeError("boom")
            return real_build_data(notification)

        monkeypatch.setattr(push_service, "build_data", flaky)
        _dispatch()

        statuses = {
            n.id: (await _reload_notification(db_session, n.id)).push_status
            for n in (good_before, broken, good_after)
        }
        assert statuses == {
            good_before.id: NotificationPushStatus.sent,
            broken.id: NotificationPushStatus.skipped,
            good_after.id: NotificationPushStatus.sent,
        }
        assert sorted(m.data["title"] for m in fcm.messages) == ["первое", "третье"]

    @pytest.mark.parametrize(
        "error",
        [
            fb_exceptions.UnknownError("credentials refresh failed"),
            fb_exceptions.UnavailableError("network"),
            ValueError("unexpected"),
        ],
        ids=["oauth", "network", "other"],
    )
    async def test_failed_fcm_batch_keeps_notifications_pending(
        self,
        db_session: AsyncSession,
        fcm: FakeFcm,
        retries: MagicMock,
        monkeypatch: pytest.MonkeyPatch,
        error: BaseException,
    ):
        """`send_each` упал целиком: проход останавливается, уведомления остаются
        `pending` (следующий проход их повторит), устройства не трогаются, повторы
        не планируются, ошибка — один `error` за проход."""
        user = await _user(db_session)
        device = await _device(db_session, user, "token-1", failure_count=2)
        notifications = [
            await _notification(db_session, user) for _ in range(push_service.PUSH_BATCH_SIZE + 3)
        ]
        log = MagicMock()
        monkeypatch.setattr(push_tasks, "logger", log)
        fcm.raise_error = error

        _dispatch()

        assert len(fcm.calls) == 1
        for notification in (notifications[0], notifications[-1]):
            saved_notification = await _reload_notification(db_session, notification.id)
            assert saved_notification.push_status == NotificationPushStatus.pending
            assert saved_notification.push_processed_at is None
        saved = await _reload_device(db_session, device.id)
        assert saved is not None
        assert saved.failure_count == 2
        assert saved.last_error_at is None
        retries.assert_not_called()
        errors = [c for c in log.error.call_args_list if c.args[0] == "push_send_batch_failed"]
        assert len(errors) == 1

        fcm.raise_error = None
        _dispatch()

        assert (await _reload_notification(db_session, notifications[0].id)).push_status == (
            NotificationPushStatus.sent
        )

    async def test_failed_fcm_batch_after_ttl_skipped(
        self, db_session: AsyncSession, fcm: FakeFcm
    ):
        """Уведомление, которое не ушло из-за сбоя FCM, повторяется в пределах 6 ч,
        а после — `skipped` без отправки."""
        user = await _user(db_session)
        await _device(db_session, user, "token-1")
        notification = await _notification(
            db_session, user, created_at=datetime.now(UTC) - timedelta(hours=5, minutes=59)
        )
        fcm.raise_error = fb_exceptions.UnknownError("oauth")
        _dispatch()
        assert (await _reload_notification(db_session, notification.id)).push_status == (
            NotificationPushStatus.pending
        )

        await db_session.execute(
            update(Notification)
            .where(Notification.id == notification.id)
            .values(created_at=datetime.now(UTC) - timedelta(hours=6, minutes=1))
        )
        await db_session.commit()
        fcm.raise_error = None
        _dispatch()

        assert len(fcm.calls) == 1
        assert (await _reload_notification(db_session, notification.id)).push_status == (
            NotificationPushStatus.skipped
        )

    async def test_failed_second_chunk_releases_only_unsent(
        self, db_session: AsyncSession, fcm: FakeFcm, monkeypatch: pytest.MonkeyPatch
    ):
        """Первая пачка `send_each` ушла, вторая упала: уведомления первой — `sent`,
        второй — снова `pending`."""
        monkeypatch.setattr(push_service, "FCM_MAX_MESSAGES_PER_CALL", 2)
        user = await _user(db_session)
        await _device(db_session, user, "token-1")
        first, second, third = [await _notification(db_session, user) for _ in range(3)]
        real_call = FakeFcm.__call__

        def second_call_fails(self: FakeFcm, messages: list[Any], **kw: Any) -> Any:
            if len(self.calls) == 1:
                self.calls.append(list(messages))
                raise fb_exceptions.UnknownError("boom")
            return real_call(self, messages, **kw)

        monkeypatch.setattr(FakeFcm, "__call__", second_call_fails)
        _dispatch()

        assert [len(call) for call in fcm.calls] == [2, 1]
        statuses = [
            (await _reload_notification(db_session, n.id)).push_status
            for n in (first, second, third)
        ]
        assert statuses == [
            NotificationPushStatus.sent,
            NotificationPushStatus.sent,
            NotificationPushStatus.pending,
        ]

    async def test_dispatch_skips_when_already_running(
        self, db_session: AsyncSession, fcm: FakeFcm
    ):
        """Пока идёт другой разбор (держит advisory-блокировку), тик ничего не делает."""
        user = await _user(db_session)
        await _device(db_session, user, "token-1")
        notification = await _notification(db_session, user)
        holder = sync_test_session_factory()
        try:
            holder.execute(
                select(
                    func.pg_advisory_xact_lock(
                        func.hashtextextended(push_tasks.DISPATCH_LOCK_NAME, 0)
                    )
                )
            )
            _dispatch()
            assert fcm.calls == []
            assert (await _reload_notification(db_session, notification.id)).push_status == (
                NotificationPushStatus.pending
            )
        finally:
            holder.rollback()
            holder.close()

        _dispatch()

        assert fcm.tokens == ["token-1"]
        assert (await _reload_notification(db_session, notification.id)).push_status == (
            NotificationPushStatus.sent
        )

    def test_chunks_keep_notifications_whole(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Сообщения одного уведомления не делятся между пачками `send_each`."""
        monkeypatch.setattr(push_service, "FCM_MAX_MESSAGES_PER_CALL", 3)
        now = datetime.now(UTC)
        notification_ids = [uuid.uuid4() for _ in range(3)]
        deliveries = [
            push_service.Delivery(
                notification_id=nid,
                notification_created_at=now,
                device_id=uuid.uuid4(),
                message=None,
            )
            for nid, devices in zip(notification_ids, (2, 2, 1), strict=True)
            for _ in range(devices)
        ]

        chunks = push_service.chunk_deliveries(deliveries)

        assert [[d.notification_id for d in chunk] for chunk in chunks] == [
            [notification_ids[0]] * 2,
            [notification_ids[1]] * 2 + [notification_ids[2]],
        ]


@pytest.mark.usefixtures("push_disabled")
class TestDisabled:
    async def test_marks_skipped_without_sending(self, db_session: AsyncSession, fcm: FakeFcm):
        user = await _user(db_session)
        await _device(db_session, user, "token-1")
        notification = await _notification(db_session, user)

        _dispatch()

        saved = await _reload_notification(db_session, notification.id)
        assert saved.push_status == NotificationPushStatus.skipped
        assert saved.push_processed_at is not None
        assert fcm.calls == []

    async def test_retry_task_noop(self, db_session: AsyncSession, fcm: FakeFcm):
        user = await _user(db_session)
        device = await _device(db_session, user, "token-1")
        notification = await _notification(db_session, user)
        push_tasks.retry_push_delivery(str(notification.id), [str(device.id)], 1)
        assert fcm.calls == []


@pytest.mark.usefixtures("push_enabled")
class TestFcmResponses:
    async def _send_one(
        self, db_session: AsyncSession, fcm: FakeFcm, error: BaseException, **device_kw: Any
    ) -> tuple[PushDevice, Notification]:
        user = await _user(db_session)
        device = await _device(db_session, user, "token-1", **device_kw)
        notification = await _notification(db_session, user)
        fcm.errors["token-1"] = error
        _dispatch()
        return device, notification

    @pytest.mark.parametrize(
        "error",
        [
            messaging.UnregisteredError("Requested entity was not found."),
            messaging.SenderIdMismatchError("SenderId mismatch"),
            fb_exceptions.InvalidArgumentError(
                "The registration token is not a valid FCM registration token"
            ),
        ],
        ids=["unregistered", "sender_id_mismatch", "invalid_token"],
    )
    async def test_dead_token_removes_device(
        self,
        db_session: AsyncSession,
        fcm: FakeFcm,
        retries: MagicMock,
        error: BaseException,
    ):
        device, _ = await self._send_one(db_session, fcm, error)
        assert await _reload_device(db_session, device.id) is None
        retries.assert_not_called()

    async def test_other_invalid_argument_keeps_device(
        self, db_session: AsyncSession, fcm: FakeFcm, retries: MagicMock
    ):
        device, _ = await self._send_one(
            db_session, fcm, fb_exceptions.InvalidArgumentError("Message is too big")
        )
        saved = await _reload_device(db_session, device.id)
        assert saved is not None
        assert saved.failure_count == 0
        retries.assert_not_called()

    @pytest.mark.parametrize(
        "error",
        [
            messaging.QuotaExceededError("quota"),
            fb_exceptions.UnavailableError("unavailable"),
            fb_exceptions.InternalError("internal"),
        ],
        ids=["quota", "unavailable", "internal"],
    )
    async def test_transient_error_counts_and_schedules_retry(
        self,
        db_session: AsyncSession,
        fcm: FakeFcm,
        retries: MagicMock,
        error: BaseException,
    ):
        device, notification = await self._send_one(db_session, fcm, error, failure_count=4)

        saved = await _reload_device(db_session, device.id)
        assert saved is not None
        assert saved.failure_count == 5
        assert saved.last_error_at is not None
        retries.assert_called_once()
        assert retries.call_args.kwargs == {
            "args": [str(notification.id), [str(device.id)], 1],
            "countdown": push_service.RETRY_COUNTDOWNS[0],
        }

    async def test_transient_retried_even_if_other_message_succeeded(
        self, db_session: AsyncSession, fcm: FakeFcm, retries: MagicMock
    ):
        """Два уведомления на одно устройство в одном прогоне: одно прошло, другое
        упёрлось в квоту. Устройство живо (`failure_count = 0`), но повтор для
        второго уведомления всё равно планируется."""
        user = await _user(db_session)
        device = await _device(db_session, user, "token-1", failure_count=3)
        await _notification(db_session, user)
        throttled = await _notification(db_session, user)
        fcm.errors_by_notification[str(throttled.id)] = messaging.QuotaExceededError("quota")

        _dispatch()

        saved = await _reload_device(db_session, device.id)
        assert saved is not None
        assert saved.failure_count == 0
        assert saved.last_success_at is not None
        retries.assert_called_once()
        assert retries.call_args.kwargs["args"] == [str(throttled.id), [str(device.id)], 1]

    async def test_transient_errors_never_remove_device(
        self, db_session: AsyncSession, fcm: FakeFcm, retries: MagicMock
    ):
        """Временные ошибки только считаются: минутный сбой FCM не сносит устройства."""
        device, notification = await self._send_one(
            db_session, fcm, fb_exceptions.UnavailableError("unavailable"), failure_count=500
        )
        saved = await _reload_device(db_session, device.id)
        assert saved is not None
        assert saved.failure_count == 501
        assert retries.call_args.kwargs["args"] == [str(notification.id), [str(device.id)], 1]

    async def test_retry_success_resets_counter(
        self, db_session: AsyncSession, fcm: FakeFcm, retries: MagicMock
    ):
        device, notification = await self._send_one(
            db_session, fcm, fb_exceptions.UnavailableError("unavailable")
        )
        kwargs = retries.call_args.kwargs
        retries.reset_mock()
        fcm.errors.clear()

        push_tasks.retry_push_delivery(*kwargs["args"])

        assert len(fcm.calls) == 2
        retried = fcm.calls[-1][0]
        assert retried.data["notification_id"] == str(notification.id)
        saved = await _reload_device(db_session, device.id)
        assert saved is not None
        assert saved.failure_count == 0
        assert saved.last_success_at is not None
        retries.assert_not_called()

    async def test_retry_schedules_next_attempt(
        self, db_session: AsyncSession, fcm: FakeFcm, retries: MagicMock
    ):
        device, notification = await self._send_one(
            db_session, fcm, fb_exceptions.UnavailableError("unavailable")
        )
        retries.reset_mock()

        push_tasks.retry_push_delivery(str(notification.id), [str(device.id)], 1)

        assert retries.call_args.kwargs == {
            "args": [str(notification.id), [str(device.id)], 2],
            "countdown": push_service.RETRY_COUNTDOWNS[1],
        }
        saved = await _reload_device(db_session, device.id)
        assert saved is not None
        assert saved.failure_count == 2

    async def test_retry_batch_failure_schedules_next_attempt(
        self, db_session: AsyncSession, fcm: FakeFcm, retries: MagicMock
    ):
        """`send_each` упал целиком при повторе: следующий повтор, устройство не
        трогается."""
        device, notification = await self._send_one(
            db_session, fcm, fb_exceptions.UnavailableError("unavailable")
        )
        retries.reset_mock()
        fcm.raise_error = fb_exceptions.UnknownError("oauth")

        push_tasks.retry_push_delivery(str(notification.id), [str(device.id)], 1)

        assert retries.call_args.kwargs == {
            "args": [str(notification.id), [str(device.id)], 2],
            "countdown": push_service.RETRY_COUNTDOWNS[1],
        }
        saved = await _reload_device(db_session, device.id)
        assert saved is not None
        assert saved.failure_count == 1

    def test_retry_task_acks_before_execution(self):
        """Повтор подтверждается до выполнения: упавший после отправки воркер не
        получит задачу снова и не отправит push второй раз (P2)."""
        assert push_tasks.retry_push_delivery.acks_late is False
        assert push_tasks.dispatch_push_notifications.acks_late is True

    async def test_retry_skips_device_moved_to_other_user(
        self, db_session: AsyncSession, fcm: FakeFcm
    ):
        user = await _user(db_session)
        other = await _user(db_session)
        device = await _device(db_session, user, "token-1")
        notification = await _notification(db_session, user)
        device.user_id = other.id
        await db_session.commit()

        push_tasks.retry_push_delivery(str(notification.id), [str(device.id)], 1)
        assert fcm.calls == []

    async def test_retry_skips_stale_notification(self, db_session: AsyncSession, fcm: FakeFcm):
        user = await _user(db_session)
        device = await _device(db_session, user, "token-1")
        notification = await _notification(
            db_session, user, created_at=datetime.now(UTC) - timedelta(hours=7)
        )
        push_tasks.retry_push_delivery(str(notification.id), [str(device.id)], 1)
        assert fcm.calls == []

    @pytest.mark.parametrize(
        "error",
        [
            messaging.ThirdPartyAuthError("auth"),
            fb_exceptions.UnauthenticatedError("auth"),
            fb_exceptions.PermissionDeniedError("denied"),
        ],
        ids=["third_party_auth", "unauthenticated", "permission_denied"],
    )
    async def test_auth_error_logged_without_retry(
        self,
        db_session: AsyncSession,
        fcm: FakeFcm,
        retries: MagicMock,
        monkeypatch: pytest.MonkeyPatch,
        error: BaseException,
    ):
        user = await _user(db_session)
        devices = [await _device(db_session, user, f"token-{i}") for i in range(3)]
        await _notification(db_session, user)
        for device in devices:
            fcm.errors[device.token] = error
        logged: list[tuple[str, dict[str, Any]]] = []

        class _Recorder:
            def error(self, event: str, **kw: Any) -> None:
                logged.append((event, kw))

            def info(self, event: str, **kw: Any) -> None: ...

            def warning(self, event: str, **kw: Any) -> None: ...

        monkeypatch.setattr(push_service, "logger", _Recorder())
        _dispatch()

        assert [event for event, _ in logged] == ["push_auth_failed"]
        assert logged[0][1]["messages"] == 3
        for device in devices:
            saved = await _reload_device(db_session, device.id)
            assert saved is not None
            assert saved.failure_count == 0
        retries.assert_not_called()


class TestCleanupStaleDevices:
    async def test_removes_devices_idle_for_60_days(self, db_session: AsyncSession):
        user = await _user(db_session)
        now = datetime.now(UTC)
        stale = await _device(db_session, user, "token-stale")
        fresh = await _device(db_session, user, "token-fresh")
        await db_session.execute(
            update(PushDevice)
            .where(PushDevice.id == stale.id)
            .values(last_seen_at=now - timedelta(days=60, minutes=1))
        )
        await db_session.execute(
            update(PushDevice)
            .where(PushDevice.id == fresh.id)
            .values(last_seen_at=now - timedelta(days=59))
        )
        await db_session.commit()

        push_tasks.cleanup_stale_push_devices()

        assert await _reload_device(db_session, stale.id) is None
        assert await _reload_device(db_session, fresh.id) is not None


class TestMessage:
    def _notification(self, **kw: Any) -> Notification:
        defaults: dict[str, Any] = {
            "id": uuid.uuid4(),
            "user_id": uuid.uuid4(),
            "type": "test_assigned",
            "title": "Назначен тест",
            "body": "Пройдите тест",
            "payload": {"assignment_id": "a1", "n": 1},
            "organization_id": None,
            "created_at": datetime(2026, 12, 8, 10, 30, tzinfo=UTC),
        }
        return Notification(**{**defaults, **kw})

    def test_data_only_message_with_string_values(self):
        org_id = uuid.uuid4()
        notification = self._notification(organization_id=org_id)
        data = push_service.build_data(notification)

        assert data == {
            "notification_id": str(notification.id),
            "type": "test_assigned",
            "title": "Назначен тест",
            "body": "Пройдите тест",
            "organization_id": str(org_id),
            "payload": '{"assignment_id":"a1","n":1}',
            "tag": f"test_assigned:{notification.id}",
            "created_at": "2026-12-08T10:30:00Z",
        }
        assert all(isinstance(v, str) for v in data.values())

        message = push_service.build_message("token-1", data)
        assert message.token == "token-1"
        assert message.notification is None
        assert message.webpush.headers == {"TTL": "21600", "Urgency": "high"}
        assert message.webpush.notification is None
        # Сообщение кодируется так же, как перед отправкой в FCM (валидация SDK).
        encoded = messaging._MessagingService.encode_message(message)
        assert "notification" not in encoded
        assert encoded["webpush"]["headers"] == {"TTL": "21600", "Urgency": "high"}

    def test_empty_values(self):
        data = push_service.build_data(self._notification(body=None, payload=None))
        assert data["body"] == ""
        assert data["organization_id"] == ""
        assert data["payload"] == "{}"

    @pytest.mark.parametrize(
        "type_",
        [
            "checklist_reminder",
            "checklist_overdue",
            "checklist_incomplete",
            "shift_manual_changed",
        ],
    )
    def test_tag_by_shift(self, type_: str):
        shift_id = str(uuid.uuid4())
        notification = self._notification(type=type_, payload={"shift_id": shift_id})
        assert push_service.push_tag(notification) == f"{type_}:{shift_id}"

    @pytest.mark.parametrize(
        ("type_", "payload"),
        [
            ("payroll_adjustment_changed", {"shift_id": "s1"}),
            ("subscription_expiring", {"organization_id": "o1"}),
            ("checklist_reminder", {}),
            ("checklist_reminder", None),
            ("shift_manual_changed", {"shift_id": None}),
        ],
    )
    def test_tag_by_notification(self, type_: str, payload: dict[str, Any] | None):
        notification = self._notification(type=type_, payload=payload)
        assert push_service.push_tag(notification) == f"{type_}:{notification.id}"

    def test_large_payload_replaced_with_empty_object(self):
        payload = {"checklist_instance_ids": [str(uuid.uuid4()) for _ in range(200)]}
        data = push_service.build_data(self._notification(payload=payload))
        assert data["payload"] == "{}"
        assert data["body"] == "Пройдите тест"
        assert len(json.dumps(data, ensure_ascii=False).encode()) <= push_service.MAX_DATA_BYTES

    def test_small_payload_kept(self):
        payload = {"shift_id": str(uuid.uuid4())}
        data = push_service.build_data(self._notification(payload=payload))
        assert json.loads(data["payload"]) == payload

    def test_huge_body_truncated(self):
        body = "Чек-лист «Открытие смены» не заполнен. " * 200
        data = push_service.build_data(self._notification(body=body))
        size = len(json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode())
        assert size <= push_service.MAX_DATA_BYTES
        assert data["payload"] == "{}"
        assert data["body"].endswith("…")
        assert body.startswith(data["body"].removesuffix("…"))
        assert data["title"] == "Назначен тест"


class TestClassify:
    @pytest.mark.parametrize(
        ("error", "outcome"),
        [
            (None, Outcome.success),
            (messaging.UnregisteredError("x"), Outcome.remove),
            (messaging.SenderIdMismatchError("x"), Outcome.remove),
            (messaging.QuotaExceededError("x"), Outcome.transient),
            (fb_exceptions.UnavailableError("x"), Outcome.transient),
            (fb_exceptions.InternalError("x"), Outcome.transient),
            (fb_exceptions.DeadlineExceededError("x"), Outcome.transient),
            (messaging.ThirdPartyAuthError("x"), Outcome.auth_error),
            (fb_exceptions.PermissionDeniedError("x"), Outcome.auth_error),
            (fb_exceptions.InvalidArgumentError("Message is too big"), Outcome.failed),
            (fb_exceptions.NotFoundError("x"), Outcome.failed),
        ],
    )
    def test_classify(self, error: BaseException | None, outcome: Outcome):
        assert push_service.classify(error) == outcome

    def test_invalid_token_from_field_violation(self):
        response = MagicMock()
        response.json.return_value = {
            "error": {
                "status": "INVALID_ARGUMENT",
                "message": "Invalid value",
                "details": [
                    {
                        "@type": "type.googleapis.com/google.rpc.BadRequest",
                        "fieldViolations": [{"field": "message.token", "description": "bad"}],
                    }
                ],
            }
        }
        error = fb_exceptions.InvalidArgumentError("Invalid value", http_response=response)
        assert push_service.classify(error) == Outcome.remove


class TestRetryCountdown:
    def test_schedule(self):
        now = datetime.now(UTC)
        delays = [
            push_service.retry_countdown(attempt, now, now)
            for attempt in range(1, len(push_service.RETRY_COUNTDOWNS) + 2)
        ]
        assert delays == [*push_service.RETRY_COUNTDOWNS, None]

    def test_no_retry_past_ttl(self):
        now = datetime.now(UTC)
        created_at = now - push_service.PUSH_MAX_AGE + timedelta(seconds=30)
        assert push_service.retry_countdown(1, created_at, now) is None
