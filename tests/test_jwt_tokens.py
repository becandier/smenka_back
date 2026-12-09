"""Access/refresh-токены после перехода с python-jose на PyJWT (pyjwt_migration).

Токены, выпущенные python-jose (прод до миграции), должны приниматься новым кодом,
иначе выкатка разлогинит всех пользователей. Ошибки токенов дают те же коды, что и
раньше: `401 INVALID_TOKEN` и в `get_current_user`, и в `POST /auth/refresh`.
"""

import base64
import hashlib
import hmac
import json
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import jwt
import pytest
from httpx import AsyncClient, Response
from sqlalchemy.ext.asyncio import AsyncSession

from src.app.core.config import get_settings
from src.app.core.security import create_access_token, create_refresh_token, hash_password
from src.app.models.user import RefreshToken, User

COMPAT_SECRET = "pyjwt-migration-compat-secret-0123456789"
COMPAT_SUB = "6f1c2b3a-4d5e-4f60-8a7b-9c0d1e2f3a4b"
COMPAT_JTI = "0b8f6a2e-5c4d-4e3f-9a1b-2c3d4e5f6a7b"
COMPAT_EXP = 4102444800  # 2100-01-01T00:00:00Z

# Выпущены python-jose 3.5.0 тем же вызовом, что и прод до миграции:
# jwt.encode({...,"exp": datetime(2100, 1, 1, tzinfo=UTC)}, COMPAT_SECRET, algorithm="HS256").
JOSE_ACCESS_TOKEN = (
    "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9"
    ".eyJzdWIiOiI2ZjFjMmIzYS00ZDVlLTRmNjAtOGE3Yi05YzBkMWUyZjNhNGIiLCJleHAiOjQxMDI0NDQ4MDB9"
    ".5lHN3YCRYEfbjHQwFNYrqNipH7o2uklU-8aephKDnzc"
)
JOSE_REFRESH_TOKEN = (
    "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9"
    ".eyJzdWIiOiI2ZjFjMmIzYS00ZDVlLTRmNjAtOGE3Yi05YzBkMWUyZjNhNGIiLCJleHAiOjQxMDI0NDQ4MDAsInR5cGUi"
    "OiJyZWZyZXNoIiwianRpIjoiMGI4ZjZhMmUtNWM0ZC00ZTNmLTlhMWItMmMzZDRlNWY2YTdiIn0"
    ".B1IXKxs9sKb6ZrYhG2CDC-I72JyXXhu0ObJ5nuR8I-Q"
)


def _b64url(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def _legacy_token(
    claims: dict[str, Any],
    secret: str,
    *,
    header: dict[str, Any] | None = None,
) -> str:
    """Токен в сериализации python-jose: заголовок с отсортированными ключами,
    компактный JSON без пробелов, base64url без padding, подпись HMAC (SHA-512 для
    `alg=HS512`, иначе SHA-256). Для `alg=none` подпись отрезается."""
    header = header or {"alg": "HS256", "typ": "JWT"}
    header_json = json.dumps(header, separators=(",", ":"), sort_keys=True)
    payload_json = json.dumps(claims, separators=(",", ":"))
    signing_input = f"{_b64url(header_json.encode())}.{_b64url(payload_json.encode())}"
    if header["alg"] == "none":
        return f"{signing_input}."
    digest = hashlib.sha512 if header["alg"] == "HS512" else hashlib.sha256
    signature = hmac.new(secret.encode(), signing_input.encode(), digest).digest()
    return f"{signing_input}.{_b64url(signature)}"


def _exp(delta: timedelta) -> int:
    return int((datetime.now(UTC) + delta).timestamp())


async def _me(client: AsyncClient, token: str) -> Response:
    return await client.get("/api/v1/users/me", headers={"Authorization": f"Bearer {token}"})


async def _refresh(client: AsyncClient, token: str) -> Response:
    return await client.post("/api/v1/auth/refresh", json={"refresh_token": token})


def _assert_invalid_token(resp: Response) -> None:
    assert resp.status_code == 401, resp.text
    assert resp.json()["error"]["code"] == "INVALID_TOKEN"


@pytest.fixture
def compat_secret(monkeypatch: pytest.MonkeyPatch) -> None:
    """Подменить SECRET_KEY на ключ, которым подписаны эталонные токены python-jose.

    `settings` в security/deps/auth — один и тот же lru_cache-объект."""
    monkeypatch.setattr(get_settings(), "secret_key", COMPAT_SECRET)


@pytest.fixture
async def compat_user(db_session: AsyncSession) -> User:
    user = User(
        id=uuid.UUID(COMPAT_SUB),
        email="compat@example.com",
        password_hash=hash_password("Test1234"),
        name="Compat User",
        is_verified=True,
    )
    db_session.add(user)
    await db_session.commit()
    return user


# --- Совместимость с токенами python-jose ----------------------------------------
def test_legacy_builder_matches_python_jose_output() -> None:
    """Ручная сборка повторяет python-jose байт в байт — значит, тесты ниже на
    `_legacy_token` проверяют именно формат токенов текущего прода."""
    access = _legacy_token({"sub": COMPAT_SUB, "exp": COMPAT_EXP}, COMPAT_SECRET)
    refresh = _legacy_token(
        {"sub": COMPAT_SUB, "exp": COMPAT_EXP, "type": "refresh", "jti": COMPAT_JTI},
        COMPAT_SECRET,
    )
    assert access == JOSE_ACCESS_TOKEN
    assert refresh == JOSE_REFRESH_TOKEN


async def test_python_jose_access_token_accepted(
    client: AsyncClient, compat_secret: None, compat_user: User
) -> None:
    resp = await _me(client, JOSE_ACCESS_TOKEN)
    assert resp.status_code == 200, resp.text
    assert resp.json()["data"]["id"] == COMPAT_SUB


async def test_python_jose_refresh_token_rotates(
    client: AsyncClient, db_session: AsyncSession, compat_secret: None, compat_user: User
) -> None:
    db_session.add(
        RefreshToken(
            user_id=compat_user.id,
            token=JOSE_REFRESH_TOKEN,
            expires_at=datetime.now(UTC) + timedelta(days=30),
        )
    )
    await db_session.commit()

    resp = await _refresh(client, JOSE_REFRESH_TOKEN)
    assert resp.status_code == 200, resp.text
    new_access = resp.json()["data"]["access_token"]
    assert (await _me(client, new_access)).status_code == 200
    # Старый refresh отозван ротацией.
    _assert_invalid_token(await _refresh(client, JOSE_REFRESH_TOKEN))


async def test_legacy_format_tokens_with_current_secret(
    client: AsyncClient, db_session: AsyncSession, verified_user: User
) -> None:
    secret = get_settings().secret_key
    access = _legacy_token(
        {"sub": str(verified_user.id), "exp": _exp(timedelta(minutes=5))}, secret
    )
    assert (await _me(client, access)).status_code == 200

    refresh = _legacy_token(
        {
            "sub": str(verified_user.id),
            "exp": _exp(timedelta(days=1)),
            "type": "refresh",
            "jti": str(uuid.uuid4()),
        },
        secret,
    )
    db_session.add(
        RefreshToken(
            user_id=verified_user.id,
            token=refresh,
            expires_at=datetime.now(UTC) + timedelta(days=1),
        )
    )
    await db_session.commit()
    assert (await _refresh(client, refresh)).status_code == 200


# --- Формат новых токенов -----------------------------------------------------------
def test_new_tokens_keep_format() -> None:
    secret = get_settings().secret_key
    subject = str(uuid.uuid4())
    before = int(datetime.now(UTC).timestamp())

    access = create_access_token(subject)
    refresh = create_refresh_token(subject)

    for token in (access, refresh):
        assert jwt.get_unverified_header(token) == {"alg": "HS256", "typ": "JWT"}

    access_claims = jwt.decode(access, secret, algorithms=["HS256"])
    assert set(access_claims) == {"sub", "exp"}
    assert access_claims["sub"] == subject
    assert isinstance(access_claims["exp"], int)
    assert access_claims["exp"] > before

    refresh_claims = jwt.decode(refresh, secret, algorithms=["HS256"])
    assert set(refresh_claims) == {"sub", "exp", "type", "jti"}
    assert refresh_claims["type"] == "refresh"
    assert isinstance(refresh_claims["jti"], str)
    assert isinstance(refresh_claims["exp"], int)
    assert refresh_claims["exp"] > access_claims["exp"]


# --- Ошибки: те же коды, что и до миграции -----------------------------------------
async def test_invalid_access_tokens_rejected(client: AsyncClient, verified_user: User) -> None:
    secret = get_settings().secret_key
    sub = str(verified_user.id)
    live = _exp(timedelta(minutes=5))
    bad_tokens = {
        "expired": _legacy_token({"sub": sub, "exp": _exp(timedelta(minutes=-5))}, secret),
        "foreign_signature": _legacy_token(
            {"sub": sub, "exp": live}, "another-secret-0123456789-abcdef"
        ),
        "refresh_as_access": create_refresh_token(sub),
        "alg_none": _legacy_token({"sub": sub, "exp": live}, secret, header={"alg": "none"}),
        "hs512_same_secret": _legacy_token(
            {"sub": sub, "exp": live}, secret, header={"alg": "HS512", "typ": "JWT"}
        ),
        "non_string_sub": _legacy_token({"sub": 12345, "exp": live}, secret),
        "missing_sub": _legacy_token({"exp": live}, secret),
        "garbage": "garbage.token.here",
    }
    for name, token in bad_tokens.items():
        resp = await _me(client, token)
        assert resp.status_code == 401, (name, resp.text)
        assert resp.json()["error"]["code"] == "INVALID_TOKEN", name


async def test_invalid_refresh_tokens_rejected(
    client: AsyncClient, db_session: AsyncSession, verified_user: User
) -> None:
    secret = get_settings().secret_key
    sub = str(verified_user.id)
    live = _exp(timedelta(days=1))

    def refresh_claims(**overrides: Any) -> dict[str, Any]:
        claims: dict[str, Any] = {"sub": sub, "exp": live, "type": "refresh"}
        claims["jti"] = str(uuid.uuid4())  # каждому токену — своя строка в БД
        claims.update(overrides)
        return claims

    bad_tokens = {
        "expired": _legacy_token(refresh_claims(exp=_exp(timedelta(days=-1))), secret),
        "foreign_signature": _legacy_token(refresh_claims(), "another-secret-0123456789-abcdef"),
        "access_as_refresh": create_access_token(sub),
        "alg_none": _legacy_token(refresh_claims(), secret, header={"alg": "none"}),
        "hs512_same_secret": _legacy_token(
            refresh_claims(), secret, header={"alg": "HS512", "typ": "JWT"}
        ),
        "non_string_sub": _legacy_token(refresh_claims(sub=12345), secret),
        "missing_sub": _legacy_token(
            {key: value for key, value in refresh_claims().items() if key != "sub"}, secret
        ),
        "garbage": "garbage.token.here",
    }
    # Каждый токен лежит в refresh_tokens неотозванным: отказать может только
    # разбор JWT, а не поиск по БД — иначе тест не отличил бы одно от другого.
    for token in bad_tokens.values():
        db_session.add(
            RefreshToken(
                user_id=verified_user.id,
                token=token,
                expires_at=datetime.now(UTC) + timedelta(days=1),
            )
        )
    await db_session.commit()

    for name, token in bad_tokens.items():
        resp = await _refresh(client, token)
        assert resp.status_code == 401, (name, resp.text)
        assert resp.json()["error"]["code"] == "INVALID_TOKEN", name
