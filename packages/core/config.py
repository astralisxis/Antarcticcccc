"""Validated process configuration. Secrets must never be logged."""

import re
from decimal import Decimal
from functools import lru_cache
from typing import Literal
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import tldextract
from pydantic import Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

_extract_domain = tldextract.TLDExtract(cache_dir=None, suffix_list_urls=(), include_psl_private_domains=True)


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env", env_file_encoding="utf-8", extra="ignore", hide_input_in_errors=True
    )

    app_env: Literal["development", "test", "production"] = "development"
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR"] = "INFO"
    database_url: str = Field(default="postgresql+psycopg://antarctic:antarctic@127.0.0.1:5432/antarctic", repr=False)
    redis_url: str = Field(default="redis://127.0.0.1:6379/0", repr=False)
    public_site_url: str = "https://antarctic.cfd"
    admin_site_url: str | None = None
    api_host: str = "127.0.0.1"
    api_port: int = Field(default=8000, ge=1, le=65535)
    admin_api_port: int = Field(default=8001, ge=1, le=65535)
    report_timezone: str = "Asia/Vladivostok"

    customer_bot_token: SecretStr | None = None
    customer_bot_username: str | None = None
    admin_bot_token: SecretStr | None = None
    admin_telegram_ids: str = ""
    admin_emails: str = ""
    reviews_channel_id: str | None = None

    cloudflare_access_team_domain: str | None = None
    cloudflare_access_admin_audience: str | None = None
    cloudflare_tunnel_token: SecretStr | None = None
    session_signing_key: SecretStr | None = None
    artifact_encryption_key: SecretStr | None = None

    lzt_api_token: SecretStr | None = None
    lzt_low_balance_threshold_rub: Decimal = Field(default=Decimal("1000"), ge=0)
    lzt_balance_check_interval_seconds: int = Field(default=300, ge=30)
    google_client_id: str | None = None
    google_client_secret: SecretStr | None = None
    platega_merchant_id: str | None = None
    platega_secret: SecretStr | None = None
    crypto_pay_api_token: SecretStr | None = None
    xrocket_api_token: SecretStr | None = None
    xrocket_webhook_token: SecretStr | None = None
    ton_network: Literal["mainnet", "testnet"] = "mainnet"
    ton_receiving_address: str | None = None
    ton_rpc_api_key: SecretStr | None = None
    ai_provider: str | None = None
    ai_model: str | None = None
    ai_api_key: SecretStr | None = None

    @field_validator(
        "admin_site_url", "customer_bot_token", "customer_bot_username", "admin_bot_token",
        "cloudflare_access_team_domain", "cloudflare_access_admin_audience",
        "cloudflare_tunnel_token", "session_signing_key", "artifact_encryption_key",
        "lzt_api_token", "google_client_id", "google_client_secret", "platega_merchant_id",
        "platega_secret", "crypto_pay_api_token", "xrocket_api_token", "xrocket_webhook_token",
        "ton_receiving_address", "ton_rpc_api_key", "ai_provider", "ai_model", "ai_api_key",
        "reviews_channel_id", mode="before",
    )
    @classmethod
    def empty_means_unconfigured(cls, value):
        return None if isinstance(value, str) and not value.strip() else value

    @field_validator("public_site_url", "admin_site_url")
    @classmethod
    def validate_origin(cls, value: str | None) -> str | None:
        if value is None:
            return None
        parts = urlsplit(value)
        if (
            parts.scheme not in {"http", "https"} or not parts.hostname
            or parts.username or parts.password or parts.query or parts.fragment
            or parts.path not in {"", "/"}
        ):
            raise ValueError("Site URL must be an HTTP(S) origin without path or credentials")
        return value.rstrip("/")

    @field_validator("cloudflare_access_team_domain")
    @classmethod
    def validate_access_domain(cls, value: str | None) -> str | None:
        if value is None:
            return None
        hostname = value.removeprefix("https://").rstrip("/").lower()
        if (
            not hostname.endswith(".cloudflareaccess.com")
            or len(hostname.split(".")) != 3
            or not all(c.isalnum() or c in "-." for c in hostname)
        ):
            raise ValueError("Access team domain must be <team>.cloudflareaccess.com")
        return hostname

    @field_validator("admin_telegram_ids")
    @classmethod
    def validate_telegram_ids(cls, value: str) -> str:
        values = [part.strip() for part in value.split(",") if part.strip()]
        if any(not part.isascii() or not part.isdecimal() or int(part) <= 0 for part in values):
            raise ValueError("ADMIN_TELEGRAM_IDS must contain positive numeric user IDs")
        return ",".join(values)

    @field_validator("customer_bot_username")
    @classmethod
    def validate_bot_username(cls, value: str | None) -> str | None:
        if value is None:
            return None
        value = value.removeprefix("@")
        if not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{4,31}", value):
            raise ValueError("CUSTOMER_BOT_USERNAME must be a Telegram username without a URL")
        return value

    @field_validator("admin_emails")
    @classmethod
    def validate_admin_emails(cls, value: str) -> str:
        values = [part.strip().casefold() for part in value.split(",") if part.strip()]
        if any("@" not in item or any(c.isspace() for c in item) for item in values):
            raise ValueError("ADMIN_EMAILS must contain comma-separated email addresses")
        return ",".join(values)

    @field_validator("report_timezone")
    @classmethod
    def validate_timezone(cls, value: str) -> str:
        try:
            ZoneInfo(value)
        except ZoneInfoNotFoundError as exc:
            raise ValueError("REPORT_TIMEZONE must be a valid IANA timezone") from exc
        return value

    @field_validator("customer_bot_token", "admin_bot_token")
    @classmethod
    def validate_bot_token(cls, value: SecretStr | None) -> SecretStr | None:
        if value is None:
            return None
        raw = value.get_secret_value()
        prefix, separator, secret = raw.partition(":")
        if not separator or not prefix.isascii() or not prefix.isdecimal() or not secret or any(c.isspace() for c in raw):
            raise ValueError("Bot token must have a numeric ID and nonempty secret separated by a colon")
        return value

    @model_validator(mode="after")
    def validate_deployment(self):
        if not self.database_url.startswith(("postgresql+psycopg://", "sqlite+aiosqlite://")):
            raise ValueError("DATABASE_URL must use postgresql+psycopg or sqlite+aiosqlite")
        if urlsplit(self.redis_url).scheme not in {"redis", "rediss"}:
            raise ValueError("REDIS_URL must use redis or rediss")
        if self.api_port == self.admin_api_port:
            raise ValueError("Public and admin API ports must differ")
        if self.admin_bot_token and not self.admin_telegram_ids_set:
            raise ValueError("ADMIN_TELEGRAM_IDS is required when the administrative bot is enabled")
        if self.customer_bot_token and self.admin_bot_token and self.customer_bot_token == self.admin_bot_token:
            raise ValueError("Customer and administrative bots require different tokens")
        if not self.lzt_low_balance_threshold_rub.is_finite():
            raise ValueError("Low-balance threshold must be finite")
        if bool(self.google_client_id) != bool(self.google_client_secret):
            raise ValueError("GOOGLE_CLIENT_ID and GOOGLE_CLIENT_SECRET must be configured together")
        if self.admin_site_url:
            public_host = urlsplit(self.public_site_url).hostname or ""
            admin_host = urlsplit(self.admin_site_url).hostname or ""
            public_domain = _extract_domain(public_host).top_domain_under_public_suffix or public_host
            admin_domain = _extract_domain(admin_host).top_domain_under_public_suffix or admin_host
            if public_domain == admin_domain:
                raise ValueError("Admin site must use a separate registrable domain")
        if self.app_env == "production":
            if not self.database_url.startswith("postgresql+psycopg://"):
                raise ValueError("Production requires PostgreSQL")
            if not self.admin_site_url:
                raise ValueError("Production requires ADMIN_SITE_URL on a separate domain")
            if any(not origin.startswith("https://") for origin in (self.public_site_url, self.admin_site_url)):
                raise ValueError("Production site origins must use HTTPS")
            if not (
                self.cloudflare_access_team_domain and self.cloudflare_access_admin_audience
                and self.admin_emails_set
            ):
                raise ValueError("Production requires Cloudflare Access and an admin email allowlist")
        return self

    @property
    def admin_telegram_ids_set(self) -> set[int]:
        return {int(part) for part in self.admin_telegram_ids.split(",") if part}

    @property
    def admin_emails_set(self) -> set[str]:
        return {part for part in self.admin_emails.split(",") if part}

    @property
    def telegram_login_enabled(self) -> bool:
        return bool(self.customer_bot_token and self.customer_bot_username)

    @property
    def google_login_enabled(self) -> bool:
        return bool(self.google_client_id and self.google_client_secret)


@lru_cache
def get_settings() -> Settings:
    return Settings()
