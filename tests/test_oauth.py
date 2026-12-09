"""Тесты бизнес-логики входа/линковки/регистрации через OAuth и публичных
эндпоинтов /auth/oauth/google, /auth/oauth/apple, /auth/oauth/config.

verify_google_id_token/verify_apple_id_token мокаются напрямую в модуле
src.app.services.oauth (там они импортированы через `from ... import`).
Настоящей сети/JWKS в этих тестах нет — см. tests/test_oauth_tokens.py для
верификации самого id-токена.
"""

import uuid
from collections.abc import Callable
from unittest.mock import AsyncMock

import pytest
from httpx import AsyncClient, Response
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from src.app.core.security import hash_password
from src.app.models.oauth import OAuthIdentity, OAuthProviderSetting
from src.app.models.organization import Organization
from src.app.models.user import RefreshToken, User, VerificationCode
from src.app.services import oauth as oauth_service
from src.app.services import oauth_tokens
from src.app.services.auth import AuthError, _create_refresh_token_db
from src.app.services.oauth_tokens import OAuthClaims
from tests.test_oauth_tokens import FAKE_JWKS, _apple_claims, _sign_token

APPLE_CLIENT_ID = "com.becandier.smenka"  # совпадает с aud в _apple_claims


async def _configure_provider(
    db_session: AsyncSession,
    provider: str,
    client_type: str,
    client_id: str = "configured-client-id",
    enabled: bool = True,
) -> None:
    db_session.add(
        OAuthProviderSetting(
            provider=provider,
            client_type=client_type,
            client_id=client_id,
            enabled=enabled,
        )
    )
    await db_session.commit()


@pytest.fixture
def mock_google(monkeypatch: pytest.MonkeyPatch) -> Callable[..., AsyncMock]:
    def _apply(
        claims: OAuthClaims | None = None, *, side_effect: Exception | None = None
    ) -> AsyncMock:
        mock = AsyncMock(side_effect=side_effect, return_value=claims)
        monkeypatch.setattr(oauth_service, "verify_google_id_token", mock)
        return mock

    return _apply


@pytest.fixture
def mock_apple(monkeypatch: pytest.MonkeyPatch) -> Callable[..., AsyncMock]:
    def _apply(
        claims: OAuthClaims | None = None, *, side_effect: Exception | None = None
    ) -> AsyncMock:
        mock = AsyncMock(side_effect=side_effect, return_value=claims)
        monkeypatch.setattr(oauth_service, "verify_apple_id_token", mock)
        return mock

    return _apply


# --- POST /auth/oauth/google ---


async def test_google_links_to_existing_user_by_email(
    client: AsyncClient,
    db_session: AsyncSession,
    verified_user: User,
    mock_google: Callable[..., AsyncMock],
) -> None:
    await _configure_provider(db_session, "google", "web")
    mock_google(OAuthClaims(sub="google-sub-1", email="test@example.com", email_verified=True))

    response = await client.post(
        "/api/v1/auth/oauth/google",
        json={"id_token": "fake-token", "client_type": "web"},
    )

    assert response.status_code == 200
    body = response.json()
    assert body["error"] is None
    assert "access_token" in body["data"]
    assert "refresh_token" in body["data"]

    result = await db_session.execute(
        select(OAuthIdentity).where(OAuthIdentity.provider_user_id == "google-sub-1")
    )
    identity = result.scalar_one()
    assert identity.user_id == verified_user.id
    assert identity.provider == "google"

    await db_session.refresh(verified_user)
    assert verified_user.is_verified is True


async def test_google_registers_new_user_when_email_unknown(
    client: AsyncClient,
    db_session: AsyncSession,
    mock_google: Callable[..., AsyncMock],
) -> None:
    await _configure_provider(db_session, "google", "web")
    mock_google(
        OAuthClaims(sub="google-sub-new", email="brandnew@example.com", email_verified=True)
    )

    response = await client.post(
        "/api/v1/auth/oauth/google",
        json={"id_token": "fake-token", "client_type": "web"},
    )

    assert response.status_code == 200

    user_result = await db_session.execute(
        select(User).where(User.email == "brandnew@example.com")
    )
    user = user_result.scalar_one()
    assert user.password_hash is None
    assert user.is_verified is True

    identity_result = await db_session.execute(
        select(OAuthIdentity).where(OAuthIdentity.user_id == user.id)
    )
    identity = identity_result.scalar_one()
    assert identity.provider == "google"
    assert identity.provider_user_id == "google-sub-new"
    assert user.name == "Пользователь"


async def test_google_registers_new_user_with_name_from_token(
    client: AsyncClient,
    db_session: AsyncSession,
    mock_google: Callable[..., AsyncMock],
) -> None:
    """`name` нового Google-пользователя должно браться из claim токена, а не
    всегда падать на дефолт "Пользователь"."""
    await _configure_provider(db_session, "google", "web")
    mock_google(
        OAuthClaims(
            sub="google-sub-named",
            email="named@example.com",
            email_verified=True,
            name="Иван Иванов",
        )
    )

    response = await client.post(
        "/api/v1/auth/oauth/google",
        json={"id_token": "fake-token", "client_type": "web"},
    )

    assert response.status_code == 200

    user_result = await db_session.execute(select(User).where(User.email == "named@example.com"))
    user = user_result.scalar_one()
    assert user.name == "Иван Иванов"


async def test_google_repeat_login_finds_by_sub_without_email(
    client: AsyncClient,
    db_session: AsyncSession,
    verified_user: User,
    mock_google: Callable[..., AsyncMock],
) -> None:
    await _configure_provider(db_session, "google", "web")
    db_session.add(
        OAuthIdentity(
            user_id=verified_user.id,
            provider="google",
            provider_user_id="google-sub-existing",
            email="test@example.com",
        )
    )
    await db_session.commit()

    # claims.email отсутствует — поиск не должен обращаться к email-матчингу.
    mock_google(OAuthClaims(sub="google-sub-existing", email=None, email_verified=None))

    response = await client.post(
        "/api/v1/auth/oauth/google",
        json={"id_token": "fake-token", "client_type": "web"},
    )

    assert response.status_code == 200

    result = await db_session.execute(
        select(OAuthIdentity).where(OAuthIdentity.provider == "google")
    )
    identities = result.scalars().all()
    assert len(identities) == 1  # не создалась новая привязка


async def test_google_email_not_verified_returns_400(
    client: AsyncClient,
    db_session: AsyncSession,
    mock_google: Callable[..., AsyncMock],
) -> None:
    await _configure_provider(db_session, "google", "web")
    mock_google(side_effect=AuthError("OAUTH_EMAIL_NOT_VERIFIED", "Email не подтверждён", 400))

    response = await client.post(
        "/api/v1/auth/oauth/google",
        json={"id_token": "fake-token", "client_type": "web"},
    )

    assert response.status_code == 400
    assert response.json()["error"]["code"] == "OAUTH_EMAIL_NOT_VERIFIED"


async def test_google_invalid_token_returns_400(
    client: AsyncClient,
    db_session: AsyncSession,
    mock_google: Callable[..., AsyncMock],
) -> None:
    await _configure_provider(db_session, "google", "web")
    mock_google(side_effect=AuthError("INVALID_OAUTH_TOKEN", "Невалидный токен", 400))

    response = await client.post(
        "/api/v1/auth/oauth/google",
        json={"id_token": "fake-token", "client_type": "web"},
    )

    assert response.status_code == 400
    assert response.json()["error"]["code"] == "INVALID_OAUTH_TOKEN"


async def test_google_case_insensitive_email_matching_links_same_user(
    client: AsyncClient,
    db_session: AsyncSession,
    mock_google: Callable[..., AsyncMock],
) -> None:
    user = User(
        id=uuid.uuid4(),
        email="Ivan@Gmail.com",
        password_hash=None,
        name="Ivan",
        is_verified=True,
    )
    db_session.add(user)
    await db_session.commit()

    await _configure_provider(db_session, "google", "web")
    mock_google(OAuthClaims(sub="google-sub-ivan", email="ivan@gmail.com", email_verified=True))

    response = await client.post(
        "/api/v1/auth/oauth/google",
        json={"id_token": "fake-token", "client_type": "web"},
    )

    assert response.status_code == 200

    user_result = await db_session.execute(select(User).where(User.email == "Ivan@Gmail.com"))
    users = user_result.scalars().all()
    assert len(users) == 1  # дубль не создан

    identity_result = await db_session.execute(
        select(OAuthIdentity).where(OAuthIdentity.provider_user_id == "google-sub-ivan")
    )
    identity = identity_result.scalar_one()
    assert identity.user_id == user.id


async def test_google_links_lowercase_stored_email_from_mixed_case_claim(
    client: AsyncClient,
    db_session: AsyncSession,
    mock_google: Callable[..., AsyncMock],
) -> None:
    """oauth_unverified_link: email хранится в нижнем регистре; провайдер может
    прислать его в другом — привязка к тому же пользователю, без дублей. Дубли
    по регистру невозможны (`uq_users_email_lower`), ветка OAUTH_LINK_AMBIGUOUS
    осталась защитой."""
    reg = await client.post(
        "/api/v1/auth/register",
        json={"email": "Case.User@Example.com", "password": "Password1", "name": "Case"},
    )
    assert reg.status_code == 201, reg.text
    user_id = uuid.UUID(reg.json()["data"]["user_id"])
    verify = await client.post(
        "/api/v1/auth/verify",
        json={"email": "case.user@example.com", "code": reg.json()["data"]["verification_code"]},
    )
    assert verify.status_code == 200, verify.text

    await _configure_provider(db_session, "google", "web")
    mock_google(
        OAuthClaims(sub="google-sub-case", email="CASE.USER@example.COM", email_verified=True)
    )
    response = await client.post(
        "/api/v1/auth/oauth/google",
        json={"id_token": "fake-token", "client_type": "web"},
    )

    assert response.status_code == 200, response.text
    (identity,) = await _identities(db_session)
    assert identity.user_id == user_id
    login = await _login_password(client, "case.user@example.com", "Password1")
    assert login.status_code == 200, login.text


async def test_oauth_registration_stores_lowercase_email(
    client: AsyncClient,
    db_session: AsyncSession,
    mock_google: Callable[..., AsyncMock],
) -> None:
    await _configure_provider(db_session, "google", "web")
    mock_google(
        OAuthClaims(sub="google-sub-new-case", email="New.Person@Gmail.com", email_verified=True)
    )

    response = await client.post(
        "/api/v1/auth/oauth/google",
        json={"id_token": "fake-token", "client_type": "web"},
    )

    assert response.status_code == 200, response.text
    result = await db_session.execute(
        select(User.email).join(OAuthIdentity, OAuthIdentity.user_id == User.id)
    )
    assert result.scalar_one() == "new.person@gmail.com"


async def test_google_provider_not_configured_returns_503_without_verifying_token(
    client: AsyncClient,
    mock_google: Callable[..., AsyncMock],
) -> None:
    mock = mock_google(OAuthClaims(sub="whatever", email="x@example.com", email_verified=True))

    response = await client.post(
        "/api/v1/auth/oauth/google",
        json={"id_token": "fake-token", "client_type": "web"},
    )

    assert response.status_code == 503
    assert response.json()["error"]["code"] == "OAUTH_PROVIDER_NOT_CONFIGURED"
    mock.assert_not_awaited()


async def test_google_provider_disabled_returns_503(
    client: AsyncClient,
    db_session: AsyncSession,
    mock_google: Callable[..., AsyncMock],
) -> None:
    await _configure_provider(db_session, "google", "web", enabled=False)
    mock = mock_google(OAuthClaims(sub="whatever", email="x@example.com", email_verified=True))

    response = await client.post(
        "/api/v1/auth/oauth/google",
        json={"id_token": "fake-token", "client_type": "web"},
    )

    assert response.status_code == 503
    assert response.json()["error"]["code"] == "OAUTH_PROVIDER_NOT_CONFIGURED"
    mock.assert_not_awaited()


# --- POST /auth/oauth/apple ---


async def test_apple_registers_new_user_with_token_email_and_body_name(
    client: AsyncClient,
    db_session: AsyncSession,
    mock_apple: Callable[..., AsyncMock],
) -> None:
    """Первая авторизация: Apple кладёт email в сам id-токен (claims.email).

    Тело запроса дублирует то же значение (как это в реальности делает
    Apple SDK на клиенте) плюс `name`, которого в JWT нет никогда — email из
    тела не используется для поиска/регистрации (см. `authenticate_apple`),
    используется только `claims.email` (из проверенного токена) для
    идентификации и `name` из тела — только как отображаемое имя нового
    аккаунта.
    """
    await _configure_provider(db_session, "apple", "ios")
    mock_apple(
        OAuthClaims(sub="apple-sub-new", email="appleuser@example.com", email_verified=True)
    )

    response = await client.post(
        "/api/v1/auth/oauth/apple",
        json={
            "identity_token": "fake-token",
            "client_type": "ios",
            "email": "appleuser@example.com",
            "name": "Apple User",
        },
    )

    assert response.status_code == 200

    result = await db_session.execute(select(User).where(User.email == "appleuser@example.com"))
    user = result.scalar_one()
    assert user.name == "Apple User"
    assert user.password_hash is None
    assert user.is_verified is True


@pytest.mark.parametrize(("body_name", "expected"), [("   ", "Пользователь"), ("  Ann  ", "Ann")])
async def test_apple_body_name_is_stripped_and_blank_falls_back(
    client: AsyncClient,
    db_session: AsyncSession,
    mock_apple: Callable[..., AsyncMock],
    body_name: str,
    expected: str,
) -> None:
    """`name` из тела обрезается; из одних пробелов — как отсутствующее,
    новому аккаунту достаётся имя по умолчанию."""
    await _configure_provider(db_session, "apple", "ios")
    mock_apple(
        OAuthClaims(sub="apple-sub-blank-name", email="blankname@example.com", email_verified=True)
    )

    response = await client.post(
        "/api/v1/auth/oauth/apple",
        json={"identity_token": "fake-token", "client_type": "ios", "name": body_name},
    )

    assert response.status_code == 200, response.text
    user = (
        await db_session.execute(select(User).where(User.email == "blankname@example.com"))
    ).scalar_one()
    assert user.name == expected


async def test_apple_body_name_longer_than_255_is_rejected(
    client: AsyncClient,
    db_session: AsyncSession,
    mock_apple: Callable[..., AsyncMock],
) -> None:
    await _configure_provider(db_session, "apple", "ios")
    verify = mock_apple(
        OAuthClaims(sub="apple-sub-long-name", email="longname@example.com", email_verified=True)
    )

    response = await client.post(
        "/api/v1/auth/oauth/apple",
        json={"identity_token": "fake-token", "client_type": "ios", "name": "Я" * 256},
    )

    assert response.status_code == 422, response.text
    assert response.json()["error"]["code"] == "VALIDATION_ERROR"
    verify.assert_not_awaited()
    assert (
        await db_session.execute(select(User).where(User.email == "longname@example.com"))
    ).scalar_one_or_none() is None


async def test_apple_body_email_cannot_link_to_existing_user_when_token_has_no_email(
    client: AsyncClient,
    db_session: AsyncSession,
    verified_user: User,
    mock_apple: Callable[..., AsyncMock],
) -> None:
    """Регрессия на account takeover: id-токен без claims.email (как у
    Apple при неполной/повторной авторизации) не должен позволять привязать
    чужую Apple-идентичность к существующему пользователю через
    client-supplied `email` в теле запроса — это непроверенное значение,
    подделываемое любым вызывающим (эндпоинт public).
    """
    await _configure_provider(db_session, "apple", "ios")
    mock_apple(OAuthClaims(sub="attacker-apple-sub", email=None, email_verified=None))

    response = await client.post(
        "/api/v1/auth/oauth/apple",
        json={
            "identity_token": "fake-token",
            "client_type": "ios",
            "email": verified_user.email,
            "name": "Attacker",
        },
    )

    assert response.status_code == 400
    assert response.json()["error"]["code"] == "INVALID_OAUTH_TOKEN"

    identity_result = await db_session.execute(
        select(OAuthIdentity).where(OAuthIdentity.provider_user_id == "attacker-apple-sub")
    )
    assert identity_result.scalar_one_or_none() is None

    await db_session.refresh(verified_user)
    identities_result = await db_session.execute(
        select(OAuthIdentity).where(OAuthIdentity.user_id == verified_user.id)
    )
    assert identities_result.scalars().all() == []


async def test_apple_repeat_login_ignores_body_email_when_found_by_sub(
    client: AsyncClient,
    db_session: AsyncSession,
    verified_user: User,
    mock_apple: Callable[..., AsyncMock],
) -> None:
    await _configure_provider(db_session, "apple", "web")
    db_session.add(
        OAuthIdentity(
            user_id=verified_user.id,
            provider="apple",
            provider_user_id="apple-sub-existing",
            email="test@example.com",
        )
    )
    await db_session.commit()

    mock_apple(OAuthClaims(sub="apple-sub-existing", email=None, email_verified=None))

    response = await client.post(
        "/api/v1/auth/oauth/apple",
        json={"identity_token": "fake-token", "client_type": "web"},
    )

    assert response.status_code == 200
    result = await db_session.execute(
        select(OAuthIdentity).where(OAuthIdentity.provider == "apple")
    )
    identities = result.scalars().all()
    assert len(identities) == 1


async def test_apple_missing_email_and_body_email_returns_invalid_token(
    client: AsyncClient,
    db_session: AsyncSession,
    mock_apple: Callable[..., AsyncMock],
) -> None:
    await _configure_provider(db_session, "apple", "ios")
    mock_apple(OAuthClaims(sub="apple-sub-orphan", email=None, email_verified=None))

    response = await client.post(
        "/api/v1/auth/oauth/apple",
        json={"identity_token": "fake-token", "client_type": "ios"},
    )

    assert response.status_code == 400
    assert response.json()["error"]["code"] == "INVALID_OAUTH_TOKEN"


# --- GET /auth/oauth/config ---


async def test_oauth_config_unconfigured_returns_nulls(client: AsyncClient) -> None:
    response = await client.get("/api/v1/auth/oauth/config", params={"client_type": "web"})

    assert response.status_code == 200
    data = response.json()["data"]
    assert data == {"google": None, "apple": None}


async def test_oauth_config_after_google_configured(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    await _configure_provider(db_session, "google", "web", client_id="google-web-id")

    response = await client.get("/api/v1/auth/oauth/config", params={"client_type": "web"})

    assert response.status_code == 200
    data = response.json()["data"]
    assert data["google"] == {"client_id": "google-web-id", "enabled": True}
    assert data["apple"] is None


async def test_oauth_config_apple_android_reads_apple_web_combo(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    await _configure_provider(db_session, "apple", "web", client_id="apple-web-id")

    response = await client.get("/api/v1/auth/oauth/config", params={"client_type": "android"})

    assert response.status_code == 200
    data = response.json()["data"]
    assert data["apple"] == {"client_id": "apple-web-id", "enabled": True}


async def test_oauth_config_disabled_provider_returns_null(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    await _configure_provider(db_session, "google", "ios", enabled=False)

    response = await client.get("/api/v1/auth/oauth/config", params={"client_type": "ios"})

    assert response.status_code == 200
    data = response.json()["data"]
    assert data["google"] is None


# --- email_verified и автопривязка по email ---


@pytest.fixture
def apple_token(monkeypatch: pytest.MonkeyPatch) -> Callable[..., str]:
    """Настоящая проверка Apple identity_token: подпись тестовым ключом, JWKS
    подменён, verify_apple_id_token не мокается."""
    monkeypatch.setattr(oauth_tokens, "_jwks_cache", {})
    monkeypatch.setattr(oauth_tokens, "_fetch_jwks", AsyncMock(return_value=FAKE_JWKS))

    def _token(**claims: object) -> str:
        return _sign_token(_apple_claims(**claims))

    return _token


async def _apple_login(client: AsyncClient, token: str) -> Response:
    return await client.post(
        "/api/v1/auth/oauth/apple",
        json={"identity_token": token, "client_type": "ios"},
    )


async def _identities(db_session: AsyncSession) -> list[OAuthIdentity]:
    result = await db_session.execute(select(OAuthIdentity))
    return list(result.scalars().all())


async def test_apple_string_true_links_existing_user(
    client: AsyncClient,
    db_session: AsyncSession,
    verified_user: User,
    apple_token: Callable[..., str],
) -> None:
    await _configure_provider(db_session, "apple", "ios", client_id=APPLE_CLIENT_ID)
    user_id = verified_user.id
    token = apple_token(sub="apple-sub-link", email="test@example.com", email_verified="true")

    response = await _apple_login(client, token)

    assert response.status_code == 200, response.text
    (identity,) = await _identities(db_session)
    assert identity.provider_user_id == "apple-sub-link"
    assert identity.user_id == user_id


async def test_apple_string_false_does_not_link_existing_user(
    client: AsyncClient,
    db_session: AsyncSession,
    verified_user: User,
    apple_token: Callable[..., str],
) -> None:
    """Строка "false" раньше проходила как «не False» и включала автопривязку."""
    await _configure_provider(db_session, "apple", "ios", client_id=APPLE_CLIENT_ID)
    token = apple_token(sub="apple-sub-attacker", email="test@example.com", email_verified="false")

    response = await _apple_login(client, token)

    assert response.status_code == 400, response.text
    assert response.json()["error"]["code"] == "OAUTH_EMAIL_NOT_VERIFIED"
    assert await _identities(db_session) == []


async def test_unconfirmed_email_does_not_link_existing_user(
    client: AsyncClient,
    db_session: AsyncSession,
    verified_user: User,
    mock_google: Callable[..., AsyncMock],
) -> None:
    """email_verified отсутствует/не распознан (None) — привязки к существующему нет."""
    await _configure_provider(db_session, "google", "web")
    mock_google(
        OAuthClaims(sub="google-sub-unknown", email="test@example.com", email_verified=None)
    )

    response = await client.post(
        "/api/v1/auth/oauth/google",
        json={"id_token": "fake-token", "client_type": "web"},
    )

    assert response.status_code == 400, response.text
    assert response.json()["error"]["code"] == "OAUTH_EMAIL_NOT_VERIFIED"
    assert await _identities(db_session) == []


async def test_unconfirmed_email_still_registers_new_user(
    client: AsyncClient,
    db_session: AsyncSession,
    mock_apple: Callable[..., AsyncMock],
) -> None:
    """Регистрация нового пользователя без email_verified — как до исправления."""
    await _configure_provider(db_session, "apple", "ios")
    mock_apple(OAuthClaims(sub="apple-sub-fresh", email="fresh@example.com", email_verified=None))

    response = await client.post(
        "/api/v1/auth/oauth/apple",
        json={"identity_token": "fake-token", "client_type": "ios"},
    )

    assert response.status_code == 200, response.text
    result = await db_session.execute(select(User).where(User.email == "fresh@example.com"))
    assert result.scalar_one().is_verified is True


async def test_apple_login_by_linked_sub_without_email_in_token(
    client: AsyncClient,
    db_session: AsyncSession,
    verified_user: User,
    apple_token: Callable[..., str],
) -> None:
    await _configure_provider(db_session, "apple", "ios", client_id=APPLE_CLIENT_ID)
    db_session.add(
        OAuthIdentity(
            user_id=verified_user.id,
            provider="apple",
            provider_user_id="apple-sub-linked",
            email="test@example.com",
        )
    )
    await db_session.commit()

    response = await _apple_login(client, apple_token(sub="apple-sub-linked"))

    assert response.status_code == 200, response.text
    assert len(await _identities(db_session)) == 1


# --- oauth_unverified_link: автопривязка к неподтверждённому аккаунту ---


async def _login_password(client: AsyncClient, email: str, password: str) -> Response:
    return await client.post("/api/v1/auth/login", json={"email": email, "password": password})


async def test_autolink_to_unverified_account_drops_attacker_password(
    client: AsyncClient,
    db_session: AsyncSession,
    verified_user: User,
    apple_token: Callable[..., str],
) -> None:
    """Сценарий захвата: посторонний регистрируется на чужой email со своим
    паролем и не подтверждает его; владелец почты входит через Apple с
    подтверждённым email. Привязка создаётся, но пароль постороннего больше не
    действует — ответ как на неверный пароль."""
    await _configure_provider(db_session, "apple", "ios", client_id=APPLE_CLIENT_ID)
    victim_email = "victim@example.com"
    attacker_password = "Attacker123"

    register = await client.post(
        "/api/v1/auth/register",
        json={"email": victim_email, "password": attacker_password, "name": "Attacker"},
    )
    assert register.status_code == 201, register.text
    user_id = uuid.UUID(register.json()["data"]["user_id"])
    blocked = await _login_password(client, victim_email, attacker_password)
    assert blocked.json()["error"]["code"] == "NOT_VERIFIED"  # до привязки вход закрыт

    # Настоящий refresh-JWT в БД: без отзыва `/auth/refresh` его бы принял.
    stale_refresh = await _create_refresh_token_db(db_session, user_id)
    await db_session.commit()

    token = apple_token(sub="apple-sub-victim", email=victim_email, email_verified=True)
    oauth_resp = await _apple_login(client, token)
    assert oauth_resp.status_code == 200, oauth_resp.text

    (identity,) = await _identities(db_session)
    assert identity.user_id == user_id
    user = await db_session.get(User, user_id)
    assert user is not None
    await db_session.refresh(user)
    assert user.is_verified is True
    assert user.password_hash is None
    assert user.name == "Пользователь"  # имя регистранта не сохраняется
    codes = await db_session.execute(
        select(VerificationCode).where(VerificationCode.user_id == user_id)
    )
    assert codes.scalars().all() == []

    attacker_login = await _login_password(client, victim_email, attacker_password)
    wrong_password = await _login_password(client, verified_user.email or "", "Wrong1234")
    assert attacker_login.status_code == wrong_password.status_code == 401
    assert attacker_login.json() == wrong_password.json()
    assert attacker_login.json()["error"]["code"] == "INVALID_CREDENTIALS"

    refresh = await client.post("/api/v1/auth/refresh", json={"refresh_token": stale_refresh})
    assert refresh.status_code == 401, refresh.text
    assert refresh.json()["error"]["message"] == "Токен отозван или не существует"
    revoked = await db_session.execute(
        select(RefreshToken.revoked).where(RefreshToken.token == stale_refresh)
    )
    assert revoked.scalar_one() is True

    # Сессия, выданная владельцу почты при привязке, отзывом не задета.
    link_refresh = oauth_resp.json()["data"]["refresh_token"]
    rotated = await client.post("/api/v1/auth/refresh", json={"refresh_token": link_refresh})
    assert rotated.status_code == 200, rotated.text

    # Владелец почты продолжает входить через Apple.
    again = await _apple_login(
        client, apple_token(sub="apple-sub-victim", email=victim_email, email_verified=True)
    )
    assert again.status_code == 200, again.text


async def test_autolink_to_verified_account_keeps_password_and_sessions(
    client: AsyncClient,
    db_session: AsyncSession,
    verified_user: User,
    mock_google: Callable[..., AsyncMock],
) -> None:
    """Подтверждённый кодом аккаунт — пароль его владельца: привязка ничего не гасит."""
    await _configure_provider(db_session, "google", "web")
    user_id = verified_user.id
    password_hash = verified_user.password_hash
    session_refresh = await _create_refresh_token_db(db_session, user_id)
    await db_session.commit()
    mock_google(OAuthClaims(sub="google-sub-keep", email="test@example.com", email_verified=True))

    response = await client.post(
        "/api/v1/auth/oauth/google",
        json={"id_token": "fake-token", "client_type": "web"},
    )
    assert response.status_code == 200, response.text

    user = await db_session.get(User, user_id)
    assert user is not None
    await db_session.refresh(user)
    assert user.password_hash == password_hash
    login = await _login_password(client, "test@example.com", "Test1234")
    assert login.status_code == 200, login.text
    refresh = await client.post("/api/v1/auth/refresh", json={"refresh_token": session_refresh})
    assert refresh.status_code == 200, refresh.text


async def test_autolink_to_org_managed_account_is_rejected(
    client: AsyncClient,
    db_session: AsyncSession,
    verified_user: User,
    mock_google: Callable[..., AsyncMock],
) -> None:
    """Учётку завела организация (is_verified=true без подтверждения владельцем
    почты): автопривязка запрещена, пароль и данные учётки не меняются."""
    await _configure_provider(db_session, "google", "web")
    org = Organization(name="Кофейня", owner_id=verified_user.id)
    db_session.add(org)
    await db_session.flush()
    managed = User(
        email="managed@example.com",
        password_hash=hash_password("OrgIssued1"),
        name="Сотрудник",
        is_verified=True,
        created_by_org_id=org.id,
    )
    db_session.add(managed)
    await db_session.commit()
    managed_id = managed.id
    password_hash = managed.password_hash
    mock_google(
        OAuthClaims(sub="google-sub-managed", email="Managed@Example.com", email_verified=True)
    )

    response = await client.post(
        "/api/v1/auth/oauth/google",
        json={"id_token": "fake-token", "client_type": "web"},
    )

    assert response.status_code == 409, response.text
    error = response.json()["error"]
    assert error["code"] == "OAUTH_LINK_ORG_MANAGED"
    assert error["message"] == (
        "Эта почта привязана к учётке, которую создала организация. "
        "Войдите по логину и паролю, которые выдала организация."
    )
    assert await _identities(db_session) == []
    user = await db_session.get(User, managed_id)
    assert user is not None
    await db_session.refresh(user)
    assert user.password_hash == password_hash
    login = await _login_password(client, "managed@example.com", "OrgIssued1")
    assert login.status_code == 200, login.text


async def test_org_managed_account_login_by_linked_sub_still_works(
    client: AsyncClient,
    db_session: AsyncSession,
    verified_user: User,
    mock_google: Callable[..., AsyncMock],
) -> None:
    """Привязка, сделанная раньше, продолжает работать: вход по sub не проверяет
    происхождение учётки."""
    await _configure_provider(db_session, "google", "web")
    org = Organization(name="Кофейня", owner_id=verified_user.id)
    db_session.add(org)
    await db_session.flush()
    managed = User(
        email="linked-managed@example.com",
        password_hash=hash_password("OrgIssued1"),
        name="Сотрудник",
        is_verified=True,
        created_by_org_id=org.id,
    )
    db_session.add(managed)
    await db_session.flush()
    db_session.add(
        OAuthIdentity(
            user_id=managed.id,
            provider="google",
            provider_user_id="google-sub-linked-managed",
            email="linked-managed@example.com",
        )
    )
    await db_session.commit()
    mock_google(
        OAuthClaims(
            sub="google-sub-linked-managed",
            email="linked-managed@example.com",
            email_verified=True,
        )
    )

    response = await client.post(
        "/api/v1/auth/oauth/google",
        json={"id_token": "fake-token", "client_type": "web"},
    )

    assert response.status_code == 200, response.text


async def test_autolink_to_unverified_account_takes_name_from_provider(
    client: AsyncClient,
    db_session: AsyncSession,
    mock_google: Callable[..., AsyncMock],
) -> None:
    await _configure_provider(db_session, "google", "web")
    register = await client.post(
        "/api/v1/auth/register",
        json={"email": "named@example.com", "password": "Attacker123", "name": "Служба поддержки"},
    )
    assert register.status_code == 201, register.text
    user_id = uuid.UUID(register.json()["data"]["user_id"])
    mock_google(
        OAuthClaims(
            sub="google-sub-named",
            email="named@example.com",
            email_verified=True,
            name="Анна Иванова",
        )
    )

    response = await client.post(
        "/api/v1/auth/oauth/google",
        json={"id_token": "fake-token", "client_type": "web"},
    )

    assert response.status_code == 200, response.text
    user = await db_session.get(User, user_id)
    assert user is not None
    await db_session.refresh(user)
    assert user.name == "Анна Иванова"
