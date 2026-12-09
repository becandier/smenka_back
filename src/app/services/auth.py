import secrets
import uuid
from datetime import UTC, datetime, timedelta

import jwt
from sqlalchemy import delete, func, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from src.app.core.config import get_settings
from src.app.core.logging import get_logger
from src.app.core.security import (
    ALGORITHM,
    create_access_token,
    create_refresh_token,
    hash_password,
    verify_password,
)
from src.app.models.user import RefreshToken, User, VerificationCode
from src.app.services import lockout
from src.app.services import push_device as push_device_service

logger = get_logger(__name__)
settings = get_settings()


class AuthError(Exception):
    def __init__(self, code: str, message: str, status_code: int = 400):
        self.code = code
        self.message = message
        self.status_code = status_code


def normalize_email(email: str) -> str:
    """Каноническая форма email для хранения и поиска (oauth_unverified_link).

    Email хранится в нижнем регистре без пробелов по краям; уникальность —
    индекс `uq_users_email_lower` по `lower(email)`. Регистр локальной части
    формально значим (RFC 5321), но почтовые сервисы его не различают, а
    регистрозависимая уникальность позволяла занять `Victim@x.com` рядом с
    `victim@x.com`.
    """
    return email.strip().lower()


async def get_user_by_email(session: AsyncSession, email: str) -> User | None:
    result = await session.execute(
        select(User).where(func.lower(User.email) == normalize_email(email))
    )
    return result.scalar_one_or_none()


async def register(
    session: AsyncSession,
    email: str,
    password: str,
    name: str,
) -> tuple[User, str]:
    """Register a new user and generate a verification code.

    Returns (user, code).
    """
    email = normalize_email(email)
    existing = await get_user_by_email(session, email)
    if existing is not None:
        raise AuthError("EMAIL_TAKEN", "Пользователь с таким email уже существует", 409)

    user = User(
        email=email,
        password_hash=hash_password(password),
        name=name,
    )
    session.add(user)
    try:
        await session.flush()
    except IntegrityError as exc:
        # Гонка двух регистраций одного адреса: проверку выше прошли обе.
        raise AuthError("EMAIL_TAKEN", "Пользователь с таким email уже существует", 409) from exc

    code = _generate_code()
    expire_minutes = settings.verification_code_expire_minutes
    verification = VerificationCode(
        user_id=user.id,
        code=code,
        expires_at=datetime.now(UTC) + timedelta(minutes=expire_minutes),
    )
    session.add(verification)
    await session.flush()

    _log_code("verification_code_generated", email, code)
    logger.info("user_registered", user_id=str(user.id), email=email)
    return user, code


async def verify_email(
    session: AsyncSession,
    email: str,
    code: str,
) -> tuple[str, str]:
    """Verify email with code. Returns (access_token, refresh_token) on success."""
    user = await get_user_by_email(session, email)
    if user is None:
        raise AuthError("USER_NOT_FOUND", "Пользователь не найден", 404)

    if user.is_verified:
        raise AuthError("ALREADY_VERIFIED", "Email уже подтверждён", 400)

    # Берём последний активный (непросроченный) код пользователя независимо от
    # введённого значения — чтобы считать попытки именно по этому коду.
    result = await session.execute(
        select(VerificationCode)
        .where(
            VerificationCode.user_id == user.id,
            VerificationCode.expires_at > datetime.now(UTC),
        )
        .order_by(VerificationCode.created_at.desc())
        .limit(1)
    )
    verification = result.scalar_one_or_none()

    if verification is None:
        raise AuthError("INVALID_CODE", "Неверный или просроченный код", 400)

    # Код «сожжён» — лимит попыток исчерпан, нужен новый (resend-code).
    if verification.attempts >= settings.max_code_attempts:
        raise AuthError(
            "TOO_MANY_CODE_ATTEMPTS",
            "Исчерпан лимит попыток ввода кода — запросите новый",
            429,
        )

    if verification.code != code:
        # Атомарный инкремент (UPDATE на уровне БД, без потери при гонке) и
        # commit — счётчик должен сохраниться даже при откате эндпоинта.
        await session.execute(
            update(VerificationCode)
            .where(VerificationCode.id == verification.id)
            .values(attempts=VerificationCode.attempts + 1)
        )
        await session.commit()
        raise AuthError("INVALID_CODE", "Неверный или просроченный код", 400)

    user.is_verified = True
    await session.execute(delete(VerificationCode).where(VerificationCode.user_id == user.id))
    await session.flush()

    access_token = create_access_token(str(user.id))
    refresh_token = await _create_refresh_token_db(session, user.id)
    logger.info("email_verified", email=email)
    return access_token, refresh_token


async def resend_code(session: AsyncSession, email: str) -> str:
    """Resend verification code. Returns the code (for dev logging)."""
    user = await get_user_by_email(session, email)
    if user is None:
        raise AuthError("USER_NOT_FOUND", "Пользователь не найден", 404)

    if user.is_verified:
        raise AuthError("ALREADY_VERIFIED", "Email уже подтверждён", 400)

    # Check cooldown — last code must be older than cooldown_seconds
    result = await session.execute(
        select(VerificationCode)
        .where(VerificationCode.user_id == user.id)
        .order_by(VerificationCode.created_at.desc())
        .limit(1)
    )
    last_code = result.scalar_one_or_none()

    if last_code is not None:
        elapsed = (datetime.now(UTC) - last_code.created_at).total_seconds()
        if elapsed < settings.verification_code_cooldown_seconds:
            remaining = int(settings.verification_code_cooldown_seconds - elapsed)
            raise AuthError(
                "COOLDOWN",
                f"Повторная отправка доступна через {remaining} сек",
                429,
            )

    code = _generate_code()
    expire_minutes = settings.verification_code_expire_minutes
    verification = VerificationCode(
        user_id=user.id,
        code=code,
        expires_at=datetime.now(UTC) + timedelta(minutes=expire_minutes),
    )
    session.add(verification)
    await session.flush()

    _log_code("verification_code_resent", email, code)
    return code


async def _find_user_by_ident(session: AsyncSession, normalized_ident: str) -> User | None:
    """Найти пользователя по логину или email (admin_created_accounts).

    Приоритет: `lower(login)`, затем — если нет совпадения — `lower(email)`.
    Email уникален без учёта регистра (`uq_users_email_lower`, миграция
    d4f7a2c9e315, oauth_unverified_link) и хранится в нижнем регистре, поэтому
    совпадение по email не больше одного. Ветка с несколькими совпадениями —
    защитная (на случай рассинхрона схемы): вход отклоняется, не гадаем, какой
    аккаунт имелся в виду.

    Один запрос вместо двух последовательных (login, потом email) — на
    каждый логин без совпадения по login (большинство существующих учёток,
    у них login не задан) старая версия делала два round-trip'а подряд;
    `login` и `email` уникальны на платформе, поэтому кандидатов не может
    быть много — приоритизация и disambiguation после fetch дешевле в Python.
    """
    result = await session.execute(
        select(User).where(
            (func.lower(User.login) == normalized_ident)
            | (func.lower(User.email) == normalized_ident)
        )
    )
    candidates = list(result.scalars().all())

    login_match = next(
        (u for u in candidates if u.login is not None and u.login.lower() == normalized_ident),
        None,
    )
    if login_match is not None:
        # uq_users_login_lower — не более одного совпадения по login.
        return login_match

    email_matches = [
        u for u in candidates if u.email is not None and u.email.lower() == normalized_ident
    ]
    if len(email_matches) > 1:
        logger.warning("login_ambiguous_email_match", ident=normalized_ident)
        return None
    return email_matches[0] if email_matches else None


async def login(
    session: AsyncSession,
    ident: str,
    password: str,
) -> tuple[str, str]:
    """Authenticate user by login or email. Returns (access_token, refresh_token)."""
    normalized = ident.strip().lower()

    # Блокировка проверяется до пароля и одинаково для существующего и
    # несуществующего идентификатора — чтобы lockout не стал enumeration-оракулом.
    if await lockout.is_locked(normalized):
        raise AuthError(
            "ACCOUNT_LOCKED",
            "Аккаунт временно заблокирован после серии неудачных входов",
            423,
        )

    user = await _find_user_by_ident(session, normalized)
    # password_hash is None для OAuth-only пользователей (нет пароля — нечего сверять).
    if (
        user is None
        or user.password_hash is None
        or not verify_password(password, user.password_hash)
    ):
        await lockout.register_failure(normalized)
        raise AuthError("INVALID_CREDENTIALS", "Неверный логин или пароль", 401)

    if not user.is_verified:
        raise AuthError("NOT_VERIFIED", "Email не подтверждён", 403)

    await lockout.reset(normalized)
    access_token = create_access_token(str(user.id))
    refresh_token = await _create_refresh_token_db(session, user.id)
    logger.info("user_logged_in", user_id=str(user.id))
    return access_token, refresh_token


async def refresh_tokens(
    session: AsyncSession,
    refresh_token: str,
) -> tuple[str, str]:
    """Rotate refresh token. Returns (new_access_token, new_refresh_token)."""
    try:
        payload = jwt.decode(refresh_token, settings.secret_key, algorithms=[ALGORITHM])
        user_id = payload.get("sub")
        # PyJWT проверяет только тип присутствующего `sub`; отсутствие — наша проверка.
        if payload.get("type") != "refresh" or not isinstance(user_id, str):
            raise AuthError("INVALID_TOKEN", "Невалидный refresh-токен", 401)
    except jwt.InvalidTokenError as exc:
        raise AuthError("INVALID_TOKEN", "Невалидный refresh-токен", 401) from exc

    # Check token exists in DB and is not revoked
    result = await session.execute(
        select(RefreshToken).where(
            RefreshToken.token == refresh_token,
            RefreshToken.revoked.is_(False),
        )
    )
    db_token = result.scalar_one_or_none()
    if db_token is None:
        raise AuthError("INVALID_TOKEN", "Токен отозван или не существует", 401)

    # Revoke old, issue new
    db_token.revoked = True
    await session.flush()

    new_access = create_access_token(user_id)
    new_refresh = await _create_refresh_token_db(session, db_token.user_id)
    logger.info("tokens_refreshed", user_id=user_id)
    return new_access, new_refresh


async def logout(
    session: AsyncSession, refresh_token: str, *, push_token: str | None = None
) -> None:
    """Revoke a refresh token.

    `push_token` (web_push): удалить push-устройство с этим токеном, если оно
    принадлежит пользователю refresh-токена. Пользователь определяется и по уже
    отозванному токену: повторный выход (или выход после сбоя сети) всё равно должен
    остановить push на этом браузере. Чужой или неизвестный токен — тихо."""
    result = await session.execute(select(RefreshToken).where(RefreshToken.token == refresh_token))
    db_token = result.scalar_one_or_none()
    if db_token is not None:
        if not db_token.revoked:
            db_token.revoked = True
            await session.flush()
        if push_token:
            await push_device_service.delete_device_by_token(session, db_token.user_id, push_token)
    logger.info("user_logged_out")


async def get_user_by_id(session: AsyncSession, user_id: str) -> User | None:
    """Get user by UUID string."""
    result = await session.execute(select(User).where(User.id == user_id))
    return result.scalar_one_or_none()


async def revoke_all_refresh_tokens(session: AsyncSession, user_id: uuid.UUID) -> None:
    """Отозвать все действующие refresh-токены пользователя (все его сессии)."""
    await session.execute(
        update(RefreshToken)
        .where(RefreshToken.user_id == user_id, RefreshToken.revoked.is_(False))
        .values(revoked=True)
    )


async def _create_refresh_token_db(session: AsyncSession, user_id: uuid.UUID) -> str:
    """Create a refresh token JWT and store it in the DB."""
    token_str = create_refresh_token(str(user_id))
    db_token = RefreshToken(
        user_id=user_id,
        token=token_str,
        expires_at=datetime.now(UTC) + timedelta(days=settings.refresh_token_expire_days),
    )
    session.add(db_token)
    await session.flush()
    return token_str


def _generate_code() -> str:
    """Generate a random N-digit numeric code."""
    length = settings.verification_code_length
    upper = 10**length
    return str(secrets.randbelow(upper)).zfill(length)


def _log_code(event: str, email: str, code: str) -> None:
    """Залогировать выдачу кода. В проде (отправка письмом включена) код в логи
    не пишем — он уходит письмом; в dev/CI (выключена) код логируем для отладки."""
    if settings.email_enabled:
        logger.info(event, email=email)
    else:
        logger.info(event, email=email, code=code)
