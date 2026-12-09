"""Тесты верификации id-токенов Google/Apple (src/app/services/oauth_tokens.py).

Сеть не используется — _fetch_jwks мокается через monkeypatch, JWKS собирается
вручную из тестовой RSA-пары.
"""

import base64
import hashlib
import hmac
import json
import time
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from jwt.algorithms import RSAAlgorithm

from src.app.services import oauth_tokens
from src.app.services.auth import AuthError

KID = "test-kid"


def _generate_rsa_pem_pair() -> tuple[str, str]:
    """Возвращает (private_pem, public_pem)."""
    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    private_pem = private_key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    ).decode()
    public_pem = (
        private_key.public_key()
        .public_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PublicFormat.SubjectPublicKeyInfo,
        )
        .decode()
    )
    return private_pem, public_pem


PRIVATE_PEM, PUBLIC_PEM = _generate_rsa_pem_pair()
OTHER_PRIVATE_PEM, OTHER_PUBLIC_PEM = _generate_rsa_pem_pair()


def _build_jwks(public_pem: str, kid: str) -> dict[str, Any]:
    """JWKS в виде, как у Google/Apple: RSA-ключ с `kid`, `alg`, `use`."""
    public_key = serialization.load_pem_public_key(public_pem.encode())
    key_dict = RSAAlgorithm.to_jwk(public_key, as_dict=True)  # type: ignore[arg-type]
    key_dict.update({"kid": kid, "alg": "RS256", "use": "sig"})
    return {"keys": [key_dict]}


FAKE_JWKS = _build_jwks(PUBLIC_PEM, KID)


def _sign_token(
    claims: dict[str, Any],
    *,
    private_pem: str = PRIVATE_PEM,
    kid: str = KID,
) -> str:
    return jwt.encode(claims, key=private_pem, algorithm="RS256", headers={"kid": kid})


def _base_claims(**overrides: Any) -> dict[str, Any]:
    claims: dict[str, Any] = {
        "iss": "https://accounts.google.com",
        "aud": "expected-client-id",
        "sub": "provider-user-123",
        "email": "user@example.com",
        "email_verified": True,
        "exp": datetime.now(UTC) + timedelta(minutes=5),
        "iat": datetime.now(UTC),
    }
    claims.update(overrides)
    return claims


@pytest.fixture(autouse=True)
def _no_jwks_cache() -> None:
    """Каждый тест видит чистый JWKS-кэш модуля."""
    oauth_tokens._jwks_cache.clear()


@pytest.fixture
def mock_fetch_jwks(monkeypatch: pytest.MonkeyPatch) -> Callable[[dict[str, Any]], AsyncMock]:
    def _apply(jwks: dict[str, Any]) -> AsyncMock:
        mock = AsyncMock(return_value=jwks)
        monkeypatch.setattr(oauth_tokens, "_fetch_jwks", mock)
        return mock

    return _apply


# --- Google ---


async def test_google_valid_token_returns_claims(
    mock_fetch_jwks: Callable[[dict[str, Any]], AsyncMock],
) -> None:
    mock_fetch_jwks(FAKE_JWKS)
    token = _sign_token(_base_claims())

    claims = await oauth_tokens.verify_google_id_token(
        token, expected_client_id="expected-client-id"
    )

    assert claims.sub == "provider-user-123"
    assert claims.email == "user@example.com"
    assert claims.email_verified is True


async def test_google_wrong_audience_raises_invalid_token(
    mock_fetch_jwks: Callable[[dict[str, Any]], AsyncMock],
) -> None:
    mock_fetch_jwks(FAKE_JWKS)
    token = _sign_token(_base_claims(aud="someone-else"))

    with pytest.raises(AuthError) as exc_info:
        await oauth_tokens.verify_google_id_token(token, expected_client_id="expected-client-id")

    assert exc_info.value.code == "INVALID_OAUTH_TOKEN"
    assert exc_info.value.status_code == 400


async def test_google_expired_token_raises_invalid_token(
    mock_fetch_jwks: Callable[[dict[str, Any]], AsyncMock],
) -> None:
    mock_fetch_jwks(FAKE_JWKS)
    token = _sign_token(_base_claims(exp=datetime.now(UTC) - timedelta(minutes=5)))

    with pytest.raises(AuthError) as exc_info:
        await oauth_tokens.verify_google_id_token(token, expected_client_id="expected-client-id")

    assert exc_info.value.code == "INVALID_OAUTH_TOKEN"


async def test_google_email_not_verified_raises_specific_error(
    mock_fetch_jwks: Callable[[dict[str, Any]], AsyncMock],
) -> None:
    mock_fetch_jwks(FAKE_JWKS)
    token = _sign_token(_base_claims(email_verified=False))

    with pytest.raises(AuthError) as exc_info:
        await oauth_tokens.verify_google_id_token(token, expected_client_id="expected-client-id")

    assert exc_info.value.code == "OAUTH_EMAIL_NOT_VERIFIED"
    assert exc_info.value.status_code == 400


async def test_google_invalid_signature_raises_invalid_token(
    mock_fetch_jwks: Callable[[dict[str, Any]], AsyncMock],
) -> None:
    """Токен подписан приватным ключом, который НЕ соответствует ключу в JWKS."""
    mock_fetch_jwks(FAKE_JWKS)
    token = _sign_token(_base_claims(), private_pem=OTHER_PRIVATE_PEM)

    with pytest.raises(AuthError) as exc_info:
        await oauth_tokens.verify_google_id_token(token, expected_client_id="expected-client-id")

    assert exc_info.value.code == "INVALID_OAUTH_TOKEN"


async def test_google_wrong_issuer_raises_invalid_token(
    mock_fetch_jwks: Callable[[dict[str, Any]], AsyncMock],
) -> None:
    mock_fetch_jwks(FAKE_JWKS)
    token = _sign_token(_base_claims(iss="https://evil.example.com"))

    with pytest.raises(AuthError) as exc_info:
        await oauth_tokens.verify_google_id_token(token, expected_client_id="expected-client-id")

    assert exc_info.value.code == "INVALID_OAUTH_TOKEN"
    # Тот же текст, что у прежней ручной проверки iss (до переноса в PyJWT).
    assert exc_info.value.message == "Невалидный издатель токена"


async def test_google_accepts_both_issuer_spellings(
    mock_fetch_jwks: Callable[[dict[str, Any]], AsyncMock],
) -> None:
    mock_fetch_jwks(FAKE_JWKS)
    for issuer in ("accounts.google.com", "https://accounts.google.com"):
        token = _sign_token(_base_claims(iss=issuer))
        claims = await oauth_tokens.verify_google_id_token(
            token, expected_client_id="expected-client-id"
        )
        assert claims.sub == "provider-user-123"


def _without(claims: dict[str, Any], name: str) -> dict[str, Any]:
    return {key: value for key, value in claims.items() if key != name}


@pytest.mark.parametrize(
    ("missing", "message"),
    [
        ("aud", "Невалидный id-токен"),
        ("exp", "Невалидный id-токен"),
        ("iat", "Невалидный id-токен"),
        ("iss", "Невалидный издатель токена"),
        ("sub", "В токене отсутствует sub"),
    ],
)
async def test_google_token_without_required_claim_rejected(
    mock_fetch_jwks: Callable[[dict[str, Any]], AsyncMock], missing: str, message: str
) -> None:
    """exp/iat/iss/aud/sub обязательны. Без aud python-jose пропускал проверку
    аудитории целиком — теперь такой токен отклоняется."""
    mock_fetch_jwks(FAKE_JWKS)
    token = _sign_token(_without(_base_claims(), missing))

    with pytest.raises(AuthError) as exc_info:
        await oauth_tokens.verify_google_id_token(token, expected_client_id="expected-client-id")

    assert exc_info.value.code == "INVALID_OAUTH_TOKEN"
    assert exc_info.value.status_code == 400
    assert exc_info.value.message == message


async def test_google_iat_in_future_beyond_leeway_rejected(
    mock_fetch_jwks: Callable[[dict[str, Any]], AsyncMock],
) -> None:
    mock_fetch_jwks(FAKE_JWKS)
    token = _sign_token(_base_claims(iat=datetime.now(UTC) + timedelta(seconds=60)))

    with pytest.raises(AuthError) as exc_info:
        await oauth_tokens.verify_google_id_token(token, expected_client_id="expected-client-id")

    assert exc_info.value.code == "INVALID_OAUTH_TOKEN"
    assert exc_info.value.status_code == 400


async def test_google_clock_jitter_within_leeway_accepted(
    mock_fetch_jwks: Callable[[dict[str, Any]], AsyncMock],
) -> None:
    """Допуск 10 с: iat чуть впереди наших часов и только что истёкший exp проходят."""
    mock_fetch_jwks(FAKE_JWKS)
    now = datetime.now(UTC)
    token = _sign_token(
        _base_claims(iat=now + timedelta(seconds=3), exp=now - timedelta(seconds=3))
    )

    claims = await oauth_tokens.verify_google_id_token(
        token, expected_client_id="expected-client-id"
    )

    assert claims.sub == "provider-user-123"


async def test_google_malformed_token_raises_invalid_token(
    mock_fetch_jwks: Callable[[dict[str, Any]], AsyncMock],
) -> None:
    fetch = mock_fetch_jwks(FAKE_JWKS)

    with pytest.raises(AuthError) as exc_info:
        await oauth_tokens.verify_google_id_token(
            "not-a-jwt", expected_client_id="expected-client-id"
        )

    assert exc_info.value.code == "INVALID_OAUTH_TOKEN"
    assert exc_info.value.status_code == 400
    fetch.assert_not_awaited()


def _b64url(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


async def test_google_hs256_token_signed_with_public_key_rejected(
    mock_fetch_jwks: Callable[[dict[str, Any]], AsyncMock],
) -> None:
    """Подмена алгоритма: HS256 с публичным ключом из JWKS как HMAC-секретом."""
    mock_fetch_jwks(FAKE_JWKS)
    claims = _base_claims()
    claims["exp"] = int(claims["exp"].timestamp())
    claims["iat"] = int(claims["iat"].timestamp())
    header = {"alg": "HS256", "kid": KID, "typ": "JWT"}
    signing_input = (
        f"{_b64url(json.dumps(header).encode())}.{_b64url(json.dumps(claims).encode())}"
    )
    signature = hmac.new(PUBLIC_PEM.encode(), signing_input.encode(), hashlib.sha256).digest()
    token = f"{signing_input}.{_b64url(signature)}"

    with pytest.raises(AuthError) as exc_info:
        await oauth_tokens.verify_google_id_token(token, expected_client_id="expected-client-id")

    assert exc_info.value.code == "INVALID_OAUTH_TOKEN"


async def test_google_non_rsa_jwk_raises_invalid_token(
    mock_fetch_jwks: Callable[[dict[str, Any]], AsyncMock],
) -> None:
    """Ключ из JWKS провайдера не строится как RSA — тот же INVALID_OAUTH_TOKEN, не 500."""
    mock_fetch_jwks({"keys": [{"kty": "oct", "k": _b64url(b"secret"), "kid": KID}]})
    token = _sign_token(_base_claims())

    with pytest.raises(AuthError) as exc_info:
        await oauth_tokens.verify_google_id_token(token, expected_client_id="expected-client-id")

    assert exc_info.value.code == "INVALID_OAUTH_TOKEN"


async def test_google_token_with_at_hash_accepted(
    mock_fetch_jwks: Callable[[dict[str, Any]], AsyncMock],
) -> None:
    """Изменение поведения при переходе на PyJWT: `at_hash` не сверяется.

    python-jose отклонял id_token с `at_hash`, если не передан access_token (а мы
    его не передаём: клиент присылает только id_token). Подпись, aud, exp и iss
    проверяются как прежде."""
    mock_fetch_jwks(FAKE_JWKS)
    token = _sign_token(_base_claims(at_hash="HK6E_P6Dh8Y93mRNtsDB1Q"))

    claims = await oauth_tokens.verify_google_id_token(
        token, expected_client_id="expected-client-id"
    )

    assert claims.sub == "provider-user-123"


async def test_google_jwks_fetch_failure_raises_provider_unavailable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    mock = AsyncMock(side_effect=httpx.HTTPError("boom"))
    monkeypatch.setattr(oauth_tokens, "_fetch_jwks", mock)
    token = _sign_token(_base_claims())

    with pytest.raises(AuthError) as exc_info:
        await oauth_tokens.verify_google_id_token(token, expected_client_id="expected-client-id")

    assert exc_info.value.code == "OAUTH_PROVIDER_UNAVAILABLE"
    assert exc_info.value.status_code == 502


async def test_google_jwks_cached_between_calls(
    mock_fetch_jwks: Callable[[dict[str, Any]], AsyncMock],
) -> None:
    mock = mock_fetch_jwks(FAKE_JWKS)
    token = _sign_token(_base_claims())

    await oauth_tokens.verify_google_id_token(token, expected_client_id="expected-client-id")
    await oauth_tokens.verify_google_id_token(token, expected_client_id="expected-client-id")

    mock.assert_awaited_once()


async def test_google_forces_jwks_refetch_when_kid_unknown(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Регрессия: неизвестный `kid` (кэш ещё не видел ротированный ключ
    провайдера) обязан форсировать повторный fetch JWKS перед отказом —
    иначе легитимные токены отклонялись бы вплоть до истечения TTL кэша."""
    rotated_kid = "rotated-kid"
    rotated_jwks = _build_jwks(OTHER_PUBLIC_PEM, rotated_kid)
    mock = AsyncMock(side_effect=[FAKE_JWKS, rotated_jwks])
    monkeypatch.setattr(oauth_tokens, "_fetch_jwks", mock)

    token = _sign_token(_base_claims(), private_pem=OTHER_PRIVATE_PEM, kid=rotated_kid)

    claims = await oauth_tokens.verify_google_id_token(
        token, expected_client_id="expected-client-id"
    )

    assert claims.sub == "provider-user-123"
    assert mock.await_count == 2


async def test_google_jwks_refetches_even_if_cache_not_yet_expired(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Даже "тёплый" (не протухший по TTL) кэш не должен блокировать токен,
    подписанный ключом, которого в нём ещё нет — TTL не гарантирует, что
    провайдер не ротировал ключи прямо перед этим запросом."""
    oauth_tokens._jwks_cache[oauth_tokens.GOOGLE_JWKS_URL] = (FAKE_JWKS, time.monotonic())

    rotated_kid = "rotated-kid-2"
    rotated_jwks = _build_jwks(OTHER_PUBLIC_PEM, rotated_kid)
    mock = AsyncMock(return_value=rotated_jwks)
    monkeypatch.setattr(oauth_tokens, "_fetch_jwks", mock)

    token = _sign_token(_base_claims(), private_pem=OTHER_PRIVATE_PEM, kid=rotated_kid)

    claims = await oauth_tokens.verify_google_id_token(
        token, expected_client_id="expected-client-id"
    )

    assert claims.sub == "provider-user-123"
    mock.assert_awaited_once()


async def test_google_unknown_kid_after_refetch_raises_invalid_token(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """kid, которого нет ни в кэше, ни в свежем JWKS — валидная ошибка
    `INVALID_OAUTH_TOKEN`, а не бесконечные рефетчи (форсируется только раз)."""
    mock = AsyncMock(side_effect=[FAKE_JWKS, FAKE_JWKS])
    monkeypatch.setattr(oauth_tokens, "_fetch_jwks", mock)
    token = _sign_token(_base_claims(), kid="totally-unknown-kid")

    with pytest.raises(AuthError) as exc_info:
        await oauth_tokens.verify_google_id_token(token, expected_client_id="expected-client-id")

    assert exc_info.value.code == "INVALID_OAUTH_TOKEN"
    assert mock.await_count == 2


# --- Apple ---


def _apple_claims(**overrides: Any) -> dict[str, Any]:
    claims: dict[str, Any] = {
        "iss": "https://appleid.apple.com",
        "aud": "com.becandier.smenka",
        "sub": "apple-sub-456",
        "exp": datetime.now(UTC) + timedelta(minutes=5),
        "iat": datetime.now(UTC),
    }
    claims.update(overrides)
    return claims


async def test_apple_valid_token_returns_claims(
    mock_fetch_jwks: Callable[[dict[str, Any]], AsyncMock],
) -> None:
    mock_fetch_jwks(FAKE_JWKS)
    token = _sign_token(_apple_claims(email="user@icloud.com", email_verified=True))

    claims = await oauth_tokens.verify_apple_id_token(
        token, expected_client_id="com.becandier.smenka"
    )

    assert claims.sub == "apple-sub-456"
    assert claims.email == "user@icloud.com"
    assert claims.email_verified is True


async def test_apple_wrong_audience_raises_invalid_token(
    mock_fetch_jwks: Callable[[dict[str, Any]], AsyncMock],
) -> None:
    mock_fetch_jwks(FAKE_JWKS)
    token = _sign_token(_apple_claims(aud="wrong.bundle.id"))

    with pytest.raises(AuthError) as exc_info:
        await oauth_tokens.verify_apple_id_token(token, expected_client_id="com.becandier.smenka")

    assert exc_info.value.code == "INVALID_OAUTH_TOKEN"


async def test_apple_missing_email_claims_does_not_raise(
    mock_fetch_jwks: Callable[[dict[str, Any]], AsyncMock],
) -> None:
    """Apple не всегда присылает email/email_verified (повторные входы)."""
    mock_fetch_jwks(FAKE_JWKS)
    token = _sign_token(_apple_claims())

    claims = await oauth_tokens.verify_apple_id_token(
        token, expected_client_id="com.becandier.smenka"
    )

    assert claims.sub == "apple-sub-456"
    assert claims.email is None
    assert claims.email_verified is None


# --- email_verified: Apple присылает и bool, и строку ---


@pytest.mark.parametrize(
    ("raw", "expected"),
    [(True, True), ("true", True), ("yes", None), ("True", None), (1, None), (None, None)],
)
async def test_apple_email_verified_normalized(
    mock_fetch_jwks: Callable[[dict[str, Any]], AsyncMock], raw: Any, expected: bool | None
) -> None:
    mock_fetch_jwks(FAKE_JWKS)
    extra = {} if raw is None else {"email_verified": raw}
    token = _sign_token(_apple_claims(email="user@icloud.com", **extra))

    claims = await oauth_tokens.verify_apple_id_token(
        token, expected_client_id="com.becandier.smenka"
    )

    assert claims.email_verified is expected


@pytest.mark.parametrize("raw", [False, "false"])
async def test_apple_email_verified_false_rejected(
    mock_fetch_jwks: Callable[[dict[str, Any]], AsyncMock], raw: Any
) -> None:
    """Строка "false" раньше проходила проверку `is False` — теперь это тот же отказ."""
    mock_fetch_jwks(FAKE_JWKS)
    token = _sign_token(_apple_claims(email="user@icloud.com", email_verified=raw))

    with pytest.raises(AuthError) as exc_info:
        await oauth_tokens.verify_apple_id_token(token, expected_client_id="com.becandier.smenka")

    assert exc_info.value.code == "OAUTH_EMAIL_NOT_VERIFIED"
    assert exc_info.value.status_code == 400
