"""Проверки конфигурации при старте (`Settings`, model_validator'ы)."""

from typing import Any

import pytest
from pydantic import ValidationError

from src.app.core.config import Settings

_PROD_SECRET = "a" * 64


def _settings(**overrides: Any) -> Settings:
    values: dict[str, Any] = {
        "app_env": "production",
        "secret_key": _PROD_SECRET,
        "email_provider": "sendpulse",
        "sendpulse_api_key": "sp_apikey_test",
        "sendpulse_from_email": "noreply@example.com",
    }
    values.update(overrides)
    return Settings(_env_file=None, **values)


class TestProductionEmailGuard:
    """oauth_unverified_link: в production без отправки писем код подтверждения
    ушёл бы в ответ регистрации — старт запрещён."""

    def test_production_with_sendpulse_configured_starts(self) -> None:
        assert _settings().email_enabled is True

    @pytest.mark.parametrize(
        "overrides",
        [
            {"email_provider": "none"},
            {"email_provider": "unknown"},
            {"sendpulse_api_key": ""},
            {"sendpulse_from_email": ""},
        ],
    )
    def test_production_without_email_fails(self, overrides: dict[str, Any]) -> None:
        with pytest.raises(ValidationError, match="Email sending must be configured"):
            _settings(**overrides)

    def test_non_production_without_email_starts(self) -> None:
        settings = _settings(app_env="development", email_provider="none")
        assert settings.email_enabled is False


class TestProductionSecretGuard:
    def test_default_secret_rejected_in_production(self) -> None:
        with pytest.raises(ValidationError, match="SECRET_KEY must be set"):
            _settings(secret_key="change-me-in-production")
