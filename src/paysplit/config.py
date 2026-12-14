"""Configuration.

Everything comes from the environment. Nothing has a real default that would
let the app run insecurely by accident: SECRET_KEY has no fallback, so a
deployment that forgets it fails to start instead of signing tokens with a
guessable string.
"""

from __future__ import annotations

from functools import lru_cache

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )

    app_env: str = "development"
    app_name: str = "PaySplit"

    # No defaults on these two. The app refuses to boot rather than signing
    # tokens with a guessable key or connecting to a localhost database.
    secret_key: str = Field(...)
    database_url: str = Field(...)

    access_token_ttl_minutes: int = 60
    refresh_token_ttl_days: int = 30
    algorithm: str = "HS256"

    db_pool_size: int = 10
    db_max_overflow: int = 5

    hepaid_key: str = ""
    hepaid_base_url: str = ""
    hepaid_webhook_secret: str = ""

    # Enables the sandbox endpoints that stand in for provider callbacks
    # (email verification, KYC approval, pay-in). Off by default; the deployed
    # demo sets it explicitly. These simulate a provider, they don't bypass a
    # check — see docs/DECISIONS.md.
    sandbox_mode: bool = False

    # Create tables on startup if they're missing. Off by default because it is
    # not a migration strategy; on for the demo so a fresh database boots into a
    # working state instead of 500ing on the first query.
    auto_create_schema: bool = False

    smtp_host: str = "smtp.zeptomail.com"
    smtp_port: int = 587
    smtp_user: str = "emailapikey"
    smtp_password: str = ""
    mail_from: str = "noreply@talentnation.ai"

    # "smtp" or "api". ZeptoMail exposes both, and many PaaS hosts block
    # outbound port 587/465 - in that case SMTP can never work no matter how
    # correct the credentials are, while HTTPS egress almost always does.
    mail_transport: str = "smtp"
    mail_api_url: str = "https://api.zeptomail.com/v1.1/email"

    # Dojah (Nigeria KYC: BVN / NIN / liveness).
    # The secret key is sent raw in the Authorization header - no "Bearer".
    dojah_app_id: str = ""
    dojah_secret_key: str = ""
    dojah_base_url: str = "https://sandbox.dojah.io"
    # Webhook signing secret, which is NOT the same as the API secret key.
    dojah_webhook_secret: str = ""

    # Absolute base URL used in emailed links, e.g. https://paysplit-api.onrender.com
    #
    # Not derived from the request: behind a proxy `request.base_url` often comes
    # back as http:// on an internal hostname, which produces links that look
    # valid and are dead. An explicit value is the only reliable source.
    public_base_url: str = "http://127.0.0.1:8000"

    # Return the verification token in the API response when email cannot be
    # sent. Default OFF, and NOT tied to APP_ENV: an earlier version keyed this
    # off `is_production`, which meant a deployment that forgot APP_ENV leaked a
    # working token to anyone who registered. An explicit opt-in cannot be
    # switched on by forgetting something.
    expose_verification_token: bool = False

    # Sentry is optional: set the DSN to enable error tracking. If the SDK is
    # not installed the app logs a warning and continues, so an uninstalled
    # optional dependency can never stop the service booting.
    sentry_dsn: str = ""

    @field_validator("secret_key")
    @classmethod
    def key_must_be_strong(cls, value: str) -> str:
        # An empty string satisfies "required", so a blank SECRET_KEY= would
        # otherwise boot happily and sign every token with nothing. Refuse.
        if len(value) < 32:
            raise ValueError(
                "SECRET_KEY must be at least 32 characters. "
                "Generate one with: openssl rand -hex 32"
            )
        return value

    @property
    def is_production(self) -> bool:
        return self.app_env.lower() == "production"


@lru_cache
def get_settings() -> Settings:
    return Settings()
