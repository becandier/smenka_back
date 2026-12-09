"""Фича online_payments: `POST /billing/yookassa/webhook` — идемпотентность,
проверка IP источника, сверка суммы/metadata с провайдером, `refund.succeeded`
(`docs/tasks/online_payments/backend.md`, §4 «Уведомления провайдера» + «Возвраты»).

Провайдер всегда мокается (`yookassa_client._create_payment_request` /
`_get_payment_request`) — живых запросов к ЮKassa быть не должно.
"""

import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from src.app.core.config import get_settings
from src.app.core.security import hash_password
from src.app.models.organization import Organization
from src.app.models.payment import Payment, PaymentStatus
from src.app.models.subscription import Subscription, SubscriptionEvent
from src.app.models.user import User
from src.app.services import billing as billing_service
from src.app.services import entitlements, yookassa_client

settings = get_settings()

TRUSTED_IP = "185.71.76.5"  # 185.71.76.0/27 — официальная сеть ЮKassa
UNTRUSTED_IP = "1.2.3.4"


@pytest.fixture
def yookassa_on(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "yookassa_enabled", True)
    monkeypatch.setattr(settings, "yookassa_mode", "test")
    monkeypatch.setattr(settings, "yookassa_shop_id", "test-shop-id")
    monkeypatch.setattr(settings, "yookassa_secret_key", "test-secret-key")
    monkeypatch.setattr(settings, "yookassa_return_url_base", "https://admin.example.com")
    monkeypatch.setattr(settings, "billing_max_payment_minor", 10_000_000)


def _mock_create_payment(monkeypatch: pytest.MonkeyPatch, provider_payment_id: str) -> AsyncMock:
    async def _fake(
        settings_arg: Any, idempotence_key: Any, payload: dict[str, Any]
    ) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "id": provider_payment_id,
                "status": "pending",
                "paid": False,
                "amount": payload["amount"],
                "confirmation": {
                    "type": "redirect",
                    "confirmation_url": f"https://yoomoney.ru/checkout/{provider_payment_id}",
                },
                "created_at": "2026-08-31T10:00:00.000Z",
                "metadata": payload["metadata"],
                "test": True,
            },
        )

    mock = AsyncMock(side_effect=_fake)
    monkeypatch.setattr(yookassa_client, "_create_payment_request", mock)
    return mock


def _mock_get_payment(monkeypatch: pytest.MonkeyPatch, response_json: dict[str, Any]) -> AsyncMock:
    mock = AsyncMock(return_value=httpx.Response(200, json=response_json))
    monkeypatch.setattr(yookassa_client, "_get_payment_request", mock)
    return mock


async def _make_user(db_session: AsyncSession, email: str, name: str = "User") -> User:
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


async def _login(client: AsyncClient, email: str) -> dict[str, str]:
    resp = await client.post("/api/v1/auth/login", json={"email": email, "password": "Test1234"})
    token = resp.json()["data"]["access_token"]
    return {"Authorization": f"Bearer {token}"}


async def _make_org(
    db_session: AsyncSession, owner_id: uuid.UUID, name: str = "Org"
) -> Organization:
    org = Organization(name=name, owner_id=owner_id)
    db_session.add(org)
    await db_session.commit()
    return org


async def _make_subscription(
    db_session: AsyncSession,
    org_id: uuid.UUID,
    *,
    plan_code: str = "standard",
    status: str = "active",
    current_period_start: datetime | None = None,
    current_period_end: datetime | None = None,
    trial_ends_at: datetime | None = None,
) -> Subscription:
    sub = Subscription(
        organization_id=org_id,
        plan_code=plan_code,
        status=status,
        current_period_start=current_period_start,
        current_period_end=current_period_end,
        trial_ends_at=trial_ends_at,
    )
    db_session.add(sub)
    await db_session.commit()
    return sub


async def _org_with_active_sub(
    db_session: AsyncSession, email_prefix: str
) -> tuple[User, Organization]:
    owner = await _make_user(db_session, f"{email_prefix}@example.com", "Owner")
    org = await _make_org(db_session, owner.id, f"{email_prefix}-org")
    now = datetime.now(UTC)
    await _make_subscription(
        db_session,
        org.id,
        plan_code="standard",
        status="active",
        current_period_start=now - timedelta(days=10),
        current_period_end=now + timedelta(days=5),
    )
    return owner, org


def _data(resp: Any) -> Any:
    return resp.json()["data"]


def _err(resp: Any) -> str:
    return resp.json()["error"]["code"]


async def _create_checkout_payment(
    client: AsyncClient,
    org: Organization,
    headers: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
    provider_payment_id: str,
) -> tuple[str, int]:
    """Создаёт платёж через API (checkout), возвращает (payment_id, amount_minor)."""
    _mock_create_payment(monkeypatch, provider_payment_id)
    resp = await client.post(
        f"/api/v1/organizations/{org.id}/billing/checkout",
        headers=headers,
        json={"kind": "extend", "plan_code": "standard", "months": 1},
    )
    assert resp.status_code == 200, resp.text
    data = _data(resp)
    return data["payment_id"], data["amount_minor"]


def _succeeded_payload(
    provider_payment_id: str, payment_id: str, org_id: uuid.UUID, amount_minor: int
) -> dict[str, Any]:
    return {
        "id": provider_payment_id,
        "status": "succeeded",
        "paid": True,
        "amount": {
            "value": yookassa_client.minor_to_amount_value(amount_minor),
            "currency": "RUB",
        },
        "metadata": {
            "payment_id": payment_id,
            "organization_id": str(org_id),
            "kind": "extend",
            "plan_code": "standard",
            "months": "1",
        },
        "captured_at": "2026-08-31T10:05:00.000Z",
        "created_at": "2026-08-31T10:00:00.000Z",
    }


def _webhook_body(event: str, obj: dict[str, Any]) -> dict[str, Any]:
    return {"type": "notification", "event": event, "object": obj}


async def _post_webhook(
    client: AsyncClient, body: dict[str, Any], *, ip: str = TRUSTED_IP
) -> httpx.Response:
    return await client.post(
        "/api/v1/billing/yookassa/webhook",
        json=body,
        headers={"X-Forwarded-For": ip},
    )


async def _count_paid_online_events(db_session: AsyncSession, org_id: uuid.UUID) -> int:
    result = await db_session.execute(
        select(SubscriptionEvent).where(
            SubscriptionEvent.organization_id == org_id,
            SubscriptionEvent.type == "paid_online",
        )
    )
    return len(result.scalars().all())


class TestWebhookIpValidation:
    async def test_rejects_untrusted_ip(
        self,
        client: AsyncClient,
        db_session: AsyncSession,
        yookassa_on: None,
        monkeypatch: pytest.MonkeyPatch,
    ):
        owner, org = await _org_with_active_sub(db_session, "wh-ip1")
        headers = await _login(client, "wh-ip1@example.com")
        payment_id, amount_minor = await _create_checkout_payment(
            client, org, headers, monkeypatch, "provider-wh-ip1"
        )

        get_mock = _mock_get_payment(
            monkeypatch, _succeeded_payload("provider-wh-ip1", payment_id, org.id, amount_minor)
        )
        resp = await _post_webhook(
            client,
            _webhook_body("payment.succeeded", {"id": "provider-wh-ip1"}),
            ip=UNTRUSTED_IP,
        )
        assert resp.status_code == 403
        assert _err(resp) == "FORBIDDEN"
        get_mock.assert_not_awaited()  # тело не разбирается, к провайдеру не обращаемся

        payment = await db_session.get(Payment, uuid.UUID(payment_id))
        assert payment is not None
        assert payment.applied_at is None
        assert payment.status == PaymentStatus.pending.value
        del owner

    async def test_accepts_trusted_ip(
        self,
        client: AsyncClient,
        db_session: AsyncSession,
        yookassa_on: None,
        monkeypatch: pytest.MonkeyPatch,
    ):
        owner, org = await _org_with_active_sub(db_session, "wh-ip2")
        headers = await _login(client, "wh-ip2@example.com")
        payment_id, amount_minor = await _create_checkout_payment(
            client, org, headers, monkeypatch, "provider-wh-ip2"
        )
        _mock_get_payment(
            monkeypatch, _succeeded_payload("provider-wh-ip2", payment_id, org.id, amount_minor)
        )

        resp = await _post_webhook(
            client, _webhook_body("payment.succeeded", {"id": "provider-wh-ip2"}), ip=TRUSTED_IP
        )
        assert resp.status_code == 200
        del owner


class TestWebhookIdempotency:
    async def test_duplicate_delivery_applies_once(
        self,
        client: AsyncClient,
        db_session: AsyncSession,
        yookassa_on: None,
        monkeypatch: pytest.MonkeyPatch,
    ):
        owner, org = await _org_with_active_sub(db_session, "wh-idem1")
        headers = await _login(client, "wh-idem1@example.com")
        payment_id, amount_minor = await _create_checkout_payment(
            client, org, headers, monkeypatch, "provider-wh-idem1"
        )
        _mock_get_payment(
            monkeypatch, _succeeded_payload("provider-wh-idem1", payment_id, org.id, amount_minor)
        )
        body = _webhook_body("payment.succeeded", {"id": "provider-wh-idem1"})

        first = await _post_webhook(client, body)
        assert first.status_code == 200

        sub_after_first = await client.get(
            f"/api/v1/organizations/{org.id}/subscription", headers=headers
        )
        period_end_after_first = _data(sub_after_first)["current_period_end"]

        second = await _post_webhook(client, body)
        assert second.status_code == 200

        sub_after_second = await client.get(
            f"/api/v1/organizations/{org.id}/subscription", headers=headers
        )
        period_end_after_second = _data(sub_after_second)["current_period_end"]

        assert period_end_after_first == period_end_after_second
        assert await _count_paid_online_events(db_session, org.id) == 1

        payment = await db_session.get(Payment, uuid.UUID(payment_id))
        assert payment is not None
        assert payment.status == PaymentStatus.succeeded.value
        assert payment.applied_at is not None
        del owner


class TestWebhookAmountMismatch:
    async def test_amount_mismatch_is_not_applied(
        self,
        client: AsyncClient,
        db_session: AsyncSession,
        yookassa_on: None,
        monkeypatch: pytest.MonkeyPatch,
    ):
        owner, org = await _org_with_active_sub(db_session, "wh-amt1")
        headers = await _login(client, "wh-amt1@example.com")
        payment_id, amount_minor = await _create_checkout_payment(
            client, org, headers, monkeypatch, "provider-wh-amt1"
        )
        assert amount_minor == 500_000

        # Провайдер отвечает суммой, отличной от нашей записи (подделка/расхождение).
        forged = _succeeded_payload("provider-wh-amt1", payment_id, org.id, amount_minor)
        forged["amount"] = {"value": "1.00", "currency": "RUB"}
        _mock_get_payment(monkeypatch, forged)

        resp = await _post_webhook(
            client, _webhook_body("payment.succeeded", {"id": "provider-wh-amt1"})
        )
        assert resp.status_code == 200  # провайдера не долбим ретраями

        payment = await db_session.get(Payment, uuid.UUID(payment_id))
        assert payment is not None
        assert payment.applied_at is None
        assert payment.status == PaymentStatus.pending.value

        sub_resp = await client.get(
            f"/api/v1/organizations/{org.id}/subscription", headers=headers
        )
        # Период не сдвинулся — платёж не применён.
        assert _data(sub_resp)["current_period_end"] is not None
        del owner

    async def test_organization_metadata_mismatch_is_not_applied(
        self,
        client: AsyncClient,
        db_session: AsyncSession,
        yookassa_on: None,
        monkeypatch: pytest.MonkeyPatch,
    ):
        owner, org = await _org_with_active_sub(db_session, "wh-amt2")
        headers = await _login(client, "wh-amt2@example.com")
        payment_id, amount_minor = await _create_checkout_payment(
            client, org, headers, monkeypatch, "provider-wh-amt2"
        )

        forged = _succeeded_payload("provider-wh-amt2", payment_id, org.id, amount_minor)
        forged["metadata"]["organization_id"] = str(uuid.uuid4())
        _mock_get_payment(monkeypatch, forged)

        resp = await _post_webhook(
            client, _webhook_body("payment.succeeded", {"id": "provider-wh-amt2"})
        )
        assert resp.status_code == 200

        payment = await db_session.get(Payment, uuid.UUID(payment_id))
        assert payment is not None
        assert payment.applied_at is None
        del owner


async def _org_with_start_sub(
    db_session: AsyncSession, email_prefix: str
) -> tuple[User, Organization, Subscription]:
    owner = await _make_user(db_session, f"{email_prefix}@example.com", "Owner")
    org = await _make_org(db_session, owner.id, f"{email_prefix}-org")
    now = datetime.now(UTC)
    sub = await _make_subscription(
        db_session,
        org.id,
        plan_code="start",
        status="active",
        current_period_start=now - timedelta(days=10),
        current_period_end=now + timedelta(days=40),
    )
    return owner, org, sub


@dataclass
class _Checkout:
    payment_id: str
    amount_minor: int
    provider_payment_id: str
    metadata: dict[str, str]


async def _checkout(
    client: AsyncClient,
    org: Organization,
    headers: dict[str, str],
    monkeypatch: pytest.MonkeyPatch,
    provider_payment_id: str,
    body: dict[str, Any],
) -> _Checkout:
    """Checkout через API; metadata — ровно то, что ушло провайдеру (её же
    провайдер вернёт при опросе платежа)."""
    create_mock = _mock_create_payment(monkeypatch, provider_payment_id)
    resp = await client.post(
        f"/api/v1/organizations/{org.id}/billing/checkout", headers=headers, json=body
    )
    assert resp.status_code == 200, resp.text
    await_args = create_mock.await_args
    assert await_args is not None
    return _Checkout(
        payment_id=_data(resp)["payment_id"],
        amount_minor=_data(resp)["amount_minor"],
        provider_payment_id=provider_payment_id,
        metadata=dict(await_args.args[2]["metadata"]),
    )


async def _pay(
    client: AsyncClient,
    org: Organization,
    monkeypatch: pytest.MonkeyPatch,
    checkout: _Checkout,
    *,
    metadata: dict[str, str] | None = None,
) -> None:
    """Провайдер сообщает об успешной оплате checkout'а (вебхук → опрос → применение)."""
    payload = _succeeded_payload(
        checkout.provider_payment_id, checkout.payment_id, org.id, checkout.amount_minor
    )
    payload["metadata"] = metadata if metadata is not None else checkout.metadata
    _mock_get_payment(monkeypatch, payload)
    resp = await _post_webhook(
        client, _webhook_body("payment.succeeded", {"id": checkout.provider_payment_id})
    )
    assert resp.status_code == 200


async def _paid_online_events(
    db_session: AsyncSession, org_id: uuid.UUID
) -> list[SubscriptionEvent]:
    result = await db_session.execute(
        select(SubscriptionEvent).where(
            SubscriptionEvent.organization_id == org_id,
            SubscriptionEvent.type == "paid_online",
        )
    )
    return list(result.scalars().all())


async def _payment(db_session: AsyncSession, checkout: _Checkout) -> Payment:
    payment = await db_session.get(Payment, uuid.UUID(checkout.payment_id))
    assert payment is not None
    return payment


_UPGRADE_TO_STANDARD = {"kind": "upgrade", "plan_code": "standard"}
_UPGRADE_TO_PREMIUM = {"kind": "upgrade", "plan_code": "premium"}


@pytest.fixture
def billing_log(monkeypatch: pytest.MonkeyPatch) -> MagicMock:
    """Логгер модуля billing: причина пропуска платежа видна только в логе."""
    log = MagicMock()
    monkeypatch.setattr(billing_service, "logger", log)
    return log


def _not_applied(log: MagicMock) -> list[tuple[str, str]]:
    """(событие, reason) пропущенных при применении платежей."""
    return [
        (call.args[0], call.kwargs["reason"])
        for call in log.error.call_args_list
        if call.args and str(call.args[0]).endswith("_not_applied")
    ]


class TestWebhookTariffStart:
    """tariff_start: применение оплаты апгрейда ставит тариф из платежа, а не
    Премиум; период не сдвигается. Апгрейд, посчитанный от тарифа, на котором
    подписки уже нет, не применяется. Продление Старта — как у остальных."""

    @pytest.mark.parametrize(
        ("target_plan", "target_name"), [("standard", "Стандарт"), ("premium", "Премиум")]
    )
    async def test_upgrade_from_start_applies_payment_plan(
        self,
        client: AsyncClient,
        db_session: AsyncSession,
        yookassa_on: None,
        monkeypatch: pytest.MonkeyPatch,
        target_plan: str,
        target_name: str,
    ):
        prefix = f"wh-up-{target_plan}"
        owner, org, sub = await _org_with_start_sub(db_session, prefix)
        period_end_before = sub.current_period_end
        headers = await _login(client, f"{prefix}@example.com")
        checkout = await _checkout(
            client,
            org,
            headers,
            monkeypatch,
            f"provider-{prefix}",
            {"kind": "upgrade", "plan_code": target_plan},
        )
        assert checkout.metadata["from_plan_code"] == "start"

        await _pay(client, org, monkeypatch, checkout)

        await db_session.refresh(sub)
        assert sub.plan_code == target_plan
        assert sub.current_period_end == period_end_before
        payment = await _payment(db_session, checkout)
        assert payment.status == PaymentStatus.succeeded.value
        assert payment.applied_at is not None
        events = await _paid_online_events(db_session, org.id)
        assert len(events) == 1
        assert (events[0].from_plan_code, events[0].to_plan_code) == ("start", target_plan)
        assert events[0].note == f"апгрейд до тарифа {target_name}, 2 мес (онлайн-оплата)"
        del owner

    async def test_upgrade_counted_from_previous_plan_is_not_applied(
        self,
        client: AsyncClient,
        db_session: AsyncSession,
        yookassa_on: None,
        monkeypatch: pytest.MonkeyPatch,
        billing_log: MagicMock,
    ):
        """Оплачены два апгрейда со Старта: Стандарт применился, а доплата за
        Премиум посчитана от Старта — переплата. Не применяем, succeeded без
        `applied_at`, разбор и возврат — вручную."""
        owner, org, sub = await _org_with_start_sub(db_session, "wh-up-two")
        headers = await _login(client, "wh-up-two@example.com")
        to_standard = await _checkout(
            client, org, headers, monkeypatch, "provider-wh-up-two-std", _UPGRADE_TO_STANDARD
        )
        to_premium = await _checkout(
            client, org, headers, monkeypatch, "provider-wh-up-two-prem", _UPGRADE_TO_PREMIUM
        )

        await _pay(client, org, monkeypatch, to_standard)
        await _pay(client, org, monkeypatch, to_premium)

        await db_session.refresh(sub)
        assert sub.plan_code == "standard"
        assert (await _payment(db_session, to_standard)).applied_at is not None
        premium_payment = await _payment(db_session, to_premium)
        assert premium_payment.status == PaymentStatus.succeeded.value
        assert premium_payment.applied_at is None
        assert len(await _paid_online_events(db_session, org.id)) == 1
        assert _not_applied(billing_log) == [
            ("billing_upgrade_not_applied", "source_plan_changed")
        ]
        del owner

    async def test_upgrade_after_manual_plan_change_is_not_applied(
        self,
        client: AsyncClient,
        db_session: AsyncSession,
        yookassa_on: None,
        monkeypatch: pytest.MonkeyPatch,
        billing_log: MagicMock,
    ):
        """Пока платёж за апгрейд Старт → Стандарт висел, super_admin перевёл
        подписку на Премиум: доплата посчитана от Старта, поздняя оплата не
        применяется (и не понижает тариф)."""
        owner, org, sub = await _org_with_start_sub(db_session, "wh-up-stale")
        headers = await _login(client, "wh-up-stale@example.com")
        checkout = await _checkout(
            client, org, headers, monkeypatch, "provider-wh-up-stale", _UPGRADE_TO_STANDARD
        )
        sub.plan_code = "premium"
        await db_session.commit()

        await _pay(client, org, monkeypatch, checkout)

        await db_session.refresh(sub)
        assert sub.plan_code == "premium"
        payment = await _payment(db_session, checkout)
        assert payment.status == PaymentStatus.succeeded.value
        assert payment.applied_at is None
        assert await _paid_online_events(db_session, org.id) == []
        assert _not_applied(billing_log) == [
            ("billing_upgrade_not_applied", "source_plan_changed")
        ]
        del owner

    async def test_duplicate_upgrade_payment_is_not_applied(
        self,
        client: AsyncClient,
        db_session: AsyncSession,
        yookassa_on: None,
        monkeypatch: pytest.MonkeyPatch,
        billing_log: MagicMock,
    ):
        """Два счёта на один апгрейд (второй — после окна переиспользования):
        второй оплаченный не применяется молча, а уходит на ручной возврат."""
        owner, org, sub = await _org_with_start_sub(db_session, "wh-up-dup")
        headers = await _login(client, "wh-up-dup@example.com")
        first = await _checkout(
            client, org, headers, monkeypatch, "provider-wh-up-dup-1", _UPGRADE_TO_STANDARD
        )
        first_payment = await _payment(db_session, first)
        first_payment.created_at = datetime.now(UTC) - timedelta(minutes=20)
        await db_session.commit()
        second = await _checkout(
            client, org, headers, monkeypatch, "provider-wh-up-dup-2", _UPGRADE_TO_STANDARD
        )
        assert second.payment_id != first.payment_id

        await _pay(client, org, monkeypatch, first)
        await _pay(client, org, monkeypatch, second)

        await db_session.refresh(sub)
        assert sub.plan_code == "standard"
        assert (await _payment(db_session, first)).applied_at is not None
        second_payment = await _payment(db_session, second)
        assert second_payment.status == PaymentStatus.succeeded.value
        assert second_payment.applied_at is None
        assert len(await _paid_online_events(db_session, org.id)) == 1
        assert _not_applied(billing_log) == [
            ("billing_upgrade_not_applied", "source_plan_changed")
        ]
        del owner

    @pytest.mark.parametrize(
        ("plan_at_payment", "skip_reason"),
        [("standard", None), ("premium", "target_not_more_expensive")],
    )
    async def test_legacy_upgrade_without_from_plan_code(
        self,
        client: AsyncClient,
        db_session: AsyncSession,
        yookassa_on: None,
        monkeypatch: pytest.MonkeyPatch,
        billing_log: MagicMock,
        plan_at_payment: str,
        skip_reason: str | None,
    ):
        """Платёж, созданный до выкатки, не несёт `from_plan_code`: применяется,
        только если целевой тариф дороже текущего (повторный Премиум — нет)."""
        prefix = f"wh-up-legacy-{plan_at_payment}"
        owner, org, sub = await _org_with_start_sub(db_session, prefix)
        sub.plan_code = "standard"
        await db_session.commit()
        headers = await _login(client, f"{prefix}@example.com")
        checkout = await _checkout(
            client, org, headers, monkeypatch, f"provider-{prefix}", _UPGRADE_TO_PREMIUM
        )
        sub.plan_code = plan_at_payment
        await db_session.commit()
        legacy_metadata = {k: v for k, v in checkout.metadata.items() if k != "from_plan_code"}

        await _pay(client, org, monkeypatch, checkout, metadata=legacy_metadata)

        await db_session.refresh(sub)
        assert sub.plan_code == "premium"
        payment = await _payment(db_session, checkout)
        assert payment.status == PaymentStatus.succeeded.value
        assert (payment.applied_at is None) is (skip_reason is not None)
        expected = [] if skip_reason is None else [("billing_upgrade_not_applied", skip_reason)]
        assert _not_applied(billing_log) == expected
        del owner

    async def test_extend_start_applies_and_advances_period(
        self,
        client: AsyncClient,
        db_session: AsyncSession,
        yookassa_on: None,
        monkeypatch: pytest.MonkeyPatch,
    ):
        owner, org, sub = await _org_with_start_sub(db_session, "wh-ext-start")
        period_end_before = sub.current_period_end
        assert period_end_before is not None
        headers = await _login(client, "wh-ext-start@example.com")
        checkout = await _checkout(
            client,
            org,
            headers,
            monkeypatch,
            "provider-wh-ext-start",
            {"kind": "extend", "plan_code": "start", "months": 1},
        )
        assert checkout.amount_minor == 250_000
        assert "from_plan_code" not in checkout.metadata

        await _pay(client, org, monkeypatch, checkout)

        await db_session.refresh(sub)
        assert sub.plan_code == "start"
        assert sub.status == "active"
        assert sub.current_period_end == entitlements.add_months(period_end_before, 1)
        assert (await _payment(db_session, checkout)).applied_at is not None
        del owner

    async def test_upgrade_target_not_more_expensive_is_not_applied(
        self,
        client: AsyncClient,
        db_session: AsyncSession,
        yookassa_on: None,
        monkeypatch: pytest.MonkeyPatch,
        billing_log: MagicMock,
    ):
        """Платёж без `from_plan_code` (до tariff_start) на апгрейд до Стандарта,
        а подписка уже на Стандарте: целевой тариф не дороже текущего."""
        owner, org, sub = await _org_with_start_sub(db_session, "wh-up-not-pricier")
        headers = await _login(client, "wh-up-not-pricier@example.com")
        checkout = await _checkout(
            client, org, headers, monkeypatch, "provider-wh-up-not-pricier", _UPGRADE_TO_STANDARD
        )
        sub.plan_code = "standard"
        await db_session.commit()
        legacy_metadata = {k: v for k, v in checkout.metadata.items() if k != "from_plan_code"}

        await _pay(client, org, monkeypatch, checkout, metadata=legacy_metadata)

        assert (await _payment(db_session, checkout)).applied_at is None
        assert _not_applied(billing_log) == [
            ("billing_upgrade_not_applied", "target_not_more_expensive")
        ]
        del owner

    async def test_stale_upgrade_after_extend_is_not_applied(
        self,
        client: AsyncClient,
        db_session: AsyncSession,
        yookassa_on: None,
        monkeypatch: pytest.MonkeyPatch,
        billing_log: MagicMock,
    ):
        """Счёт на апгрейд посчитан за 2 месяца остатка; потом оплачено продление
        Старта на 6 мес. Старая ссылка на апгрейд дала бы Стандарт на ~8 мес по
        цене двух — не применяется."""
        owner, org, sub = await _org_with_start_sub(db_session, "wh-up-after-ext")
        headers = await _login(client, "wh-up-after-ext@example.com")
        upgrade = await _checkout(
            client, org, headers, monkeypatch, "provider-wh-up-after-ext-up", _UPGRADE_TO_STANDARD
        )
        assert (await _payment(db_session, upgrade)).months == 2
        extend = await _checkout(
            client,
            org,
            headers,
            monkeypatch,
            "provider-wh-up-after-ext-ext",
            {"kind": "extend", "plan_code": "start", "months": 6},
        )
        await _pay(client, org, monkeypatch, extend)
        await db_session.refresh(sub)
        period_end_after_extend = sub.current_period_end

        await _pay(client, org, monkeypatch, upgrade)

        await db_session.refresh(sub)
        assert sub.plan_code == "start"
        assert sub.current_period_end == period_end_after_extend
        upgrade_payment = await _payment(db_session, upgrade)
        assert upgrade_payment.status == PaymentStatus.succeeded.value
        assert upgrade_payment.applied_at is None
        assert _not_applied(billing_log) == [("billing_upgrade_not_applied", "period_changed")]
        del owner

    async def test_stale_extend_of_start_after_upgrade_is_not_applied(
        self,
        client: AsyncClient,
        db_session: AsyncSession,
        yookassa_on: None,
        monkeypatch: pytest.MonkeyPatch,
        billing_log: MagicMock,
    ):
        """Счёт на продление Старта выставлен до апгрейда на Стандарт; оплачен
        после — в оплаченный период Стандарта он понизил бы тариф."""
        owner, org, sub = await _org_with_start_sub(db_session, "wh-ext-after-up")
        headers = await _login(client, "wh-ext-after-up@example.com")
        extend = await _checkout(
            client,
            org,
            headers,
            monkeypatch,
            "provider-wh-ext-after-up-ext",
            {"kind": "extend", "plan_code": "start", "months": 1},
        )
        upgrade = await _checkout(
            client, org, headers, monkeypatch, "provider-wh-ext-after-up-up", _UPGRADE_TO_STANDARD
        )
        await _pay(client, org, monkeypatch, upgrade)
        await db_session.refresh(sub)
        assert sub.plan_code == "standard"
        period_end_after_upgrade = sub.current_period_end

        await _pay(client, org, monkeypatch, extend)

        await db_session.refresh(sub)
        assert sub.plan_code == "standard"
        assert sub.current_period_end == period_end_after_upgrade
        extend_payment = await _payment(db_session, extend)
        assert extend_payment.status == PaymentStatus.succeeded.value
        assert extend_payment.applied_at is None
        assert len(await _paid_online_events(db_session, org.id)) == 1
        assert _not_applied(billing_log) == [
            ("billing_extend_not_applied", "plan_changed_during_paid_period")
        ]
        del owner

    async def test_skipped_payment_is_not_applied_on_redelivery_after_period_end(
        self,
        client: AsyncClient,
        db_session: AsyncSession,
        yookassa_on: None,
        monkeypatch: pytest.MonkeyPatch,
        billing_log: MagicMock,
    ):
        """Пропуск окончательный: правило оплаченного периода зависит от времени,
        и повторная доставка вебхука после конца периода (или после ручного
        возврата) не должна применить отклонённый платёж."""
        owner, org, sub = await _org_with_start_sub(db_session, "wh-skip-redeliver")
        headers = await _login(client, "wh-skip-redeliver@example.com")
        extend = await _checkout(
            client,
            org,
            headers,
            monkeypatch,
            "provider-wh-skip-redeliver-ext",
            {"kind": "extend", "plan_code": "start", "months": 1},
        )
        upgrade = await _checkout(
            client,
            org,
            headers,
            monkeypatch,
            "provider-wh-skip-redeliver-up",
            _UPGRADE_TO_STANDARD,
        )
        await _pay(client, org, monkeypatch, upgrade)
        await _pay(client, org, monkeypatch, extend)
        assert _not_applied(billing_log) == [
            ("billing_extend_not_applied", "plan_changed_during_paid_period")
        ]

        await db_session.refresh(sub)
        ended_at = datetime.now(UTC) - timedelta(days=1)
        sub.current_period_end = ended_at
        await db_session.commit()

        await _pay(client, org, monkeypatch, extend)

        await db_session.refresh(sub)
        assert sub.plan_code == "standard"
        assert sub.current_period_end == ended_at
        extend_payment = await _payment(db_session, extend)
        assert extend_payment.status == PaymentStatus.succeeded.value
        assert extend_payment.applied_at is None
        assert len(await _paid_online_events(db_session, org.id)) == 1
        assert len(_not_applied(billing_log)) == 1
        del owner


async def _org_with_sub(
    db_session: AsyncSession, email_prefix: str, **sub_fields: Any
) -> tuple[Organization, Subscription]:
    owner = await _make_user(db_session, f"{email_prefix}@example.com", "Owner")
    org = await _make_org(db_session, owner.id, f"{email_prefix}-org")
    sub = await _make_subscription(db_session, org.id, **sub_fields)
    return org, sub


class TestWebhookExtendApplied:
    """Главный путь: продление на другой тариф вне оплаченного периода
    применяется. Ломается, если запрет `_extend_plan_locked` расширить на
    trialing/past_due."""

    async def test_trial_on_premium_extends_start_from_trial_end(
        self,
        client: AsyncClient,
        db_session: AsyncSession,
        yookassa_on: None,
        monkeypatch: pytest.MonkeyPatch,
    ):
        trial_ends_at = datetime.now(UTC) + timedelta(days=7)
        org, sub = await _org_with_sub(
            db_session,
            "wh-trial-start",
            plan_code="premium",
            status="trialing",
            trial_ends_at=trial_ends_at,
        )
        headers = await _login(client, "wh-trial-start@example.com")
        extend = await _checkout(
            client,
            org,
            headers,
            monkeypatch,
            "provider-wh-trial-start",
            {"kind": "extend", "plan_code": "start", "months": 3},
        )

        await _pay(client, org, monkeypatch, extend)

        await db_session.refresh(sub)
        assert sub.plan_code == "start"
        assert sub.status == "active"
        assert sub.current_period_end == entitlements.add_months(trial_ends_at, 3)
        payment = await _payment(db_session, extend)
        assert payment.status == PaymentStatus.succeeded.value
        assert payment.applied_at is not None
        assert len(await _paid_online_events(db_session, org.id)) == 1

    async def test_past_due_standard_extends_start_from_now(
        self,
        client: AsyncClient,
        db_session: AsyncSession,
        yookassa_on: None,
        monkeypatch: pytest.MonkeyPatch,
    ):
        now = datetime.now(UTC)
        org, sub = await _org_with_sub(
            db_session,
            "wh-pastdue-start",
            plan_code="standard",
            status="active",
            current_period_start=now - timedelta(days=33),
            current_period_end=now - timedelta(days=2),
        )
        assert entitlements.compute_effective_status(sub) == entitlements.EffectiveStatus.past_due
        headers = await _login(client, "wh-pastdue-start@example.com")
        extend = await _checkout(
            client,
            org,
            headers,
            monkeypatch,
            "provider-wh-pastdue-start",
            {"kind": "extend", "plan_code": "start", "months": 1},
        )

        before = datetime.now(UTC)
        await _pay(client, org, monkeypatch, extend)
        after = datetime.now(UTC)

        await db_session.refresh(sub)
        assert sub.plan_code == "start"
        assert sub.status == "active"
        assert sub.current_period_end is not None
        assert (
            entitlements.add_months(before, 1)
            <= sub.current_period_end
            <= entitlements.add_months(after, 1)
        )
        payment = await _payment(db_session, extend)
        assert payment.status == PaymentStatus.succeeded.value
        assert payment.applied_at is not None
        assert len(await _paid_online_events(db_session, org.id)) == 1

    @pytest.mark.parametrize("plan_code", ["standard", "start"])
    async def test_canceled_with_future_period_end_extends_from_now(
        self,
        client: AsyncClient,
        db_session: AsyncSession,
        yookassa_on: None,
        monkeypatch: pytest.MonkeyPatch,
        plan_code: str,
    ):
        """Отменённая подписка с ещё не наступившим `current_period_end`:
        период от `now`, остаток отменённого периода не дарится."""
        now = datetime.now(UTC)
        prefix = f"wh-canceled-{plan_code}"
        org, sub = await _org_with_sub(
            db_session,
            prefix,
            plan_code="standard",
            status="canceled",
            current_period_start=now - timedelta(days=10),
            current_period_end=now + timedelta(days=20),
        )
        headers = await _login(client, f"{prefix}@example.com")
        extend = await _checkout(
            client,
            org,
            headers,
            monkeypatch,
            f"provider-{prefix}",
            {"kind": "extend", "plan_code": plan_code, "months": 1},
        )

        before = datetime.now(UTC)
        await _pay(client, org, monkeypatch, extend)
        after = datetime.now(UTC)

        await db_session.refresh(sub)
        assert sub.plan_code == plan_code
        assert sub.status == "active"
        assert sub.current_period_end is not None
        assert (
            entitlements.add_months(before, 1)
            <= sub.current_period_end
            <= entitlements.add_months(after, 1)
        )
        assert (await _payment(db_session, extend)).applied_at is not None


class TestWebhookCanceled:
    async def test_payment_canceled_event_marks_payment_canceled(
        self,
        client: AsyncClient,
        db_session: AsyncSession,
        yookassa_on: None,
        monkeypatch: pytest.MonkeyPatch,
    ):
        owner, org = await _org_with_active_sub(db_session, "wh-canc1")
        headers = await _login(client, "wh-canc1@example.com")
        payment_id, amount_minor = await _create_checkout_payment(
            client, org, headers, monkeypatch, "provider-wh-canc1"
        )
        canceled_payload = {
            "id": "provider-wh-canc1",
            "status": "canceled",
            "paid": False,
            "amount": {
                "value": yookassa_client.minor_to_amount_value(amount_minor),
                "currency": "RUB",
            },
            "metadata": {
                "payment_id": payment_id,
                "organization_id": str(org.id),
                "kind": "extend",
                "plan_code": "standard",
                "months": "1",
            },
            "cancellation_details": {"reason": "3d_secure_failed"},
        }
        _mock_get_payment(monkeypatch, canceled_payload)

        resp = await _post_webhook(
            client, _webhook_body("payment.canceled", {"id": "provider-wh-canc1"})
        )
        assert resp.status_code == 200

        payment = await db_session.get(Payment, uuid.UUID(payment_id))
        assert payment is not None
        assert payment.status == PaymentStatus.canceled.value
        assert payment.cancellation_reason == "3d_secure_failed"
        del owner


class TestWebhookRefund:
    async def test_refund_succeeded_marks_payment_refunded_and_is_idempotent(
        self,
        client: AsyncClient,
        db_session: AsyncSession,
        yookassa_on: None,
        monkeypatch: pytest.MonkeyPatch,
    ):
        owner, org = await _org_with_active_sub(db_session, "wh-ref1")
        headers = await _login(client, "wh-ref1@example.com")
        payment_id, amount_minor = await _create_checkout_payment(
            client, org, headers, monkeypatch, "provider-wh-ref1"
        )
        _mock_get_payment(
            monkeypatch, _succeeded_payload("provider-wh-ref1", payment_id, org.id, amount_minor)
        )
        await _post_webhook(client, _webhook_body("payment.succeeded", {"id": "provider-wh-ref1"}))

        refund_obj = {
            "id": "refund-1",
            "payment_id": "provider-wh-ref1",
            "status": "succeeded",
            "amount": {"value": "5000.00", "currency": "RUB"},
        }
        first = await _post_webhook(client, _webhook_body("refund.succeeded", refund_obj))
        assert first.status_code == 200

        payment = await db_session.get(Payment, uuid.UUID(payment_id))
        assert payment is not None
        assert payment.status == PaymentStatus.refunded.value

        refund_events = (
            (
                await db_session.execute(
                    select(SubscriptionEvent).where(
                        SubscriptionEvent.organization_id == org.id,
                        SubscriptionEvent.type == "payment_refunded",
                    )
                )
            )
            .scalars()
            .all()
        )
        assert len(refund_events) == 1
        assert refund_events[0].amount_minor == -500_000

        # Повторная доставка того же вебхука — без дублей.
        second = await _post_webhook(client, _webhook_body("refund.succeeded", refund_obj))
        assert second.status_code == 200
        refund_events_after = (
            (
                await db_session.execute(
                    select(SubscriptionEvent).where(
                        SubscriptionEvent.organization_id == org.id,
                        SubscriptionEvent.type == "payment_refunded",
                    )
                )
            )
            .scalars()
            .all()
        )
        assert len(refund_events_after) == 1
        del owner


class TestWebhookMisc:
    async def test_unknown_event_returns_200_noop(
        self, client: AsyncClient, db_session: AsyncSession, yookassa_on: None
    ):
        resp = await _post_webhook(
            client, _webhook_body("payment.waiting_for_capture", {"id": "whatever"})
        )
        assert resp.status_code == 200

    async def test_missing_object_id_returns_400(
        self, client: AsyncClient, db_session: AsyncSession, yookassa_on: None
    ):
        resp = await _post_webhook(client, _webhook_body("payment.succeeded", {}))
        assert resp.status_code == 400
        assert _err(resp) == "VALIDATION_ERROR"
