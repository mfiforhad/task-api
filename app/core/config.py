from functools import lru_cache
from typing import Literal

from pydantic import BaseModel, Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

Environment = Literal["development", "test", "staging", "production"]
StorageBackend = Literal["local", "s3"]

DEFAULT_DEV_SECRET = "dev-only-change-me-0123456789abcdef"


def _async_database_url(url: str) -> str:
    if url.startswith("postgresql+psycopg://"):
        return url.replace("postgresql+psycopg://", "postgresql+asyncpg://", 1)
    return url


class IntegrationTarget(BaseModel):
    name: str
    url: str


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )

    app_name: str = "Task API"
    environment: Environment = "development"
    debug: bool = False
    api_v1_prefix: str = "/api/v1"
    database_url: str = "postgresql+psycopg://app:app@localhost:5433/app"
    test_database_url: str = "postgresql+psycopg://app:app@localhost:5433/ch06_test"
    secret_key: SecretStr = Field(default=SecretStr(DEFAULT_DEV_SECRET), min_length=32)
    log_level: str = "INFO"
    cors_origins: list[str] = []
    docs_enabled: bool = True
    idempotency_ttl_seconds: int = 86_400
    job_step_delay_seconds: float = 0.05
    job_max_attempts: int = 5
    job_retry_backoff_seconds: float = 2.0
    worker_poll_interval_seconds: float = 1.0
    worker_stale_after_seconds: int = 300
    max_bulk_tasks: int = 100
    redis_url: str = "redis://localhost:6379/0"
    cache_enabled: bool = True
    cache_ttl_seconds: int = 30
    rate_limit_enabled: bool = True
    import_rate_limit_per_minute: int = 10
    chat_presence_ttl_seconds: int = Field(default=30, gt=0)
    chat_presence_heartbeat_seconds: int = Field(default=10, gt=0)
    chat_sse_keepalive_seconds: int = Field(default=15, gt=0)
    chat_replay_limit: int = Field(default=500, ge=1)
    integration_timeout_seconds: float = 2.0
    integration_max_concurrency: int = 5
    integration_targets: list[IntegrationTarget] = Field(
        default_factory=lambda: [
            IntegrationTarget(
                name="payments", url="https://example.test/payments/health"
            ),
            IntegrationTarget(
                name="inventory", url="https://example.test/inventory/health"
            ),
            IntegrationTarget(
                name="shipping", url="https://example.test/shipping/health"
            ),
        ]
    )
    storage_backend: StorageBackend = "local"
    storage_dir: str = "./var/uploads"
    max_upload_bytes: int = Field(default=5_242_880, gt=0)
    allowed_upload_types: list[str] = Field(
        default_factory=lambda: [
            "image/png",
            "image/jpeg",
            "image/webp",
            "application/pdf",
            "text/csv",
            "text/plain",
        ]
    )
    presign_expiry_seconds: int = Field(default=300, gt=0)
    s3_bucket: str | None = None
    s3_endpoint_url: str | None = None
    s3_region: str | None = None
    s3_access_key: str | None = None
    s3_secret_key: SecretStr | None = None
    webhook_timeout_seconds: float = Field(default=5.0, gt=0)
    webhook_connect_timeout_seconds: float = Field(default=3.0, gt=0)
    webhook_lease_seconds: int = Field(default=60, gt=0)
    webhook_secret_encryption_key: SecretStr | None = None
    webhook_secret_rotation_grace_seconds: int = Field(default=86_400, gt=0)
    webhook_max_attempts: int = Field(default=8, ge=1)
    webhook_backoff_seconds: float = Field(default=2.0, gt=0)
    webhook_signature_tolerance_seconds: int = Field(default=300, gt=0)
    inbound_webhook_secret: SecretStr = SecretStr("dev-inbound-webhook-secret")
    import_max_rows: int = Field(default=50_000, ge=1)
    email_via_worker: bool = True

    jwt_issuer: str = "task-api"
    jwt_audience: str = "task-api-users"
    access_token_minutes: int = 15
    refresh_token_days: int = 7
    email_token_minutes: int = 60
    password_reset_minutes: int = 30
    max_login_attempts: int = 5
    login_lock_minutes: int = 15
    login_rate_limit_per_minute: int = 10
    secure_cookies: bool = False
    smtp_host: str | None = None
    smtp_port: int = 1025
    smtp_from: str = "no-reply@taskapi.local"
    smtp_use_tls: bool = False
    smtp_user: str | None = None
    smtp_password: SecretStr | None = None
    email_links_base_url: str = "http://localhost:8000"
    totp_encryption_key: SecretStr | None = None
    totp_rate_limit_per_minute: int = Field(default=5, ge=1)
    oidc_issuer: str | None = None
    oidc_client_id: str | None = None
    oidc_client_secret: SecretStr | None = None
    oidc_redirect_uri: str | None = None
    oauth_state_ttl_seconds: int = Field(default=300, ge=60, le=600)

    @property
    def async_database_url(self) -> str:
        return _async_database_url(self.database_url)

    @property
    def test_async_database_url(self) -> str:
        return _async_database_url(self.test_database_url)

    @field_validator(
        "totp_encryption_key",
        "oidc_issuer",
        "oidc_client_id",
        "oidc_client_secret",
        "oidc_redirect_uri",
        mode="before",
    )
    @classmethod
    def normalize_empty_auth_settings(cls, value: object) -> object:
        if isinstance(value, str) and not value.strip():
            return None
        return value

    @field_validator("log_level")
    @classmethod
    def normalize_log_level(cls, value: str) -> str:
        value = value.upper()
        allowed = {"DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"}
        if value not in allowed:
            raise ValueError(f"log_level must be one of: {', '.join(sorted(allowed))}")
        return value

    @model_validator(mode="after")
    def guard_production(self) -> "Settings":
        oidc_values = (
            self.oidc_issuer,
            self.oidc_client_id,
            self.oidc_client_secret,
            self.oidc_redirect_uri,
        )
        if any(value is not None for value in oidc_values) and not all(
            value is not None for value in oidc_values
        ):
            raise ValueError(
                "OIDC_ISSUER, OIDC_CLIENT_ID, OIDC_CLIENT_SECRET, and OIDC_REDIRECT_URI must be configured together"
            )
        if self.oidc_issuer is not None:
            from urllib.parse import urlsplit

            issuer = urlsplit(self.oidc_issuer)
            redirect = urlsplit(self.oidc_redirect_uri or "")
            if (
                issuer.scheme not in {"https", "http"}
                or not issuer.netloc
                or issuer.username
                or issuer.password
                or issuer.query
                or issuer.fragment
            ):
                raise ValueError("OIDC_ISSUER must be an absolute issuer URL")
            if (
                redirect.scheme not in {"https", "http"}
                or not redirect.netloc
                or redirect.username
                or redirect.password
                or redirect.query
                or redirect.fragment
            ):
                raise ValueError("OIDC_REDIRECT_URI must be an absolute redirect URL")
            if self.environment == "production" and (
                issuer.scheme != "https" or redirect.scheme != "https"
            ):
                raise ValueError(
                    "OIDC issuer and redirect URI must use HTTPS in production"
                )
        if self.environment == "production":
            if self.secret_key.get_secret_value() == DEFAULT_DEV_SECRET:
                raise ValueError(
                    "SECRET_KEY must be set to a non-default value in production"
                )
            if self.debug:
                raise ValueError("DEBUG must be false in production")
            if not self.secure_cookies:
                raise ValueError("SECURE_COOKIES must be true in production")
        return self


@lru_cache
def get_settings() -> Settings:
    return Settings()
