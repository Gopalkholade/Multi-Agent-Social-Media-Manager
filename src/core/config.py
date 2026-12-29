"""Application settings, tier defaults, and FinOps/editorial constants."""
from __future__ import annotations

import ipaddress
from enum import StrEnum
from functools import lru_cache
from urllib.parse import urlparse

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


def _is_secure_production_url(value: str, *, origin_only: bool = False) -> bool:
    try:
        parsed = urlparse(value)
        host = parsed.hostname
        if (
            parsed.scheme != "https"
            or not host
            or parsed.username is not None
            or parsed.password is not None
            or parsed.query
            or parsed.fragment
            or (origin_only and parsed.path not in ("", "/"))
        ):
            return False
        host = host.lower()
        if host in ("localhost", "localhost.localdomain") or host.endswith(
            (".localhost", ".local")
        ):
            return False
        try:
            if not ipaddress.ip_address(host).is_global:
                return False
        except ValueError:
            pass
        return True
    except ValueError:
        return False


class ServiceTier(StrEnum):
    LEAN = "LEAN"
    PRO = "PRO"
    STUDIO = "STUDIO"


class WorkspaceMode(StrEnum):
    DRY_RUN = "DRY_RUN"
    HITL_APPROVAL = "HITL_APPROVAL"
    AUTO_PILOT = "AUTO_PILOT"


class BillingSource(StrEnum):
    PLATFORM = "PLATFORM"
    TENANT_BYOK = "TENANT_BYOK"


# Default LiteLLM model mappings by tier and agent role
TIER_LLM_DEFAULTS: dict[ServiceTier, dict[str, str]] = {
    ServiceTier.LEAN: {
        "auditor": "ollama/qwen2.5:3b",
        "moderator": "ollama/llama3.2:3b",
        "researcher": "gemini/gemini-2.0-flash",
        "formatter": "gemini/gemini-2.0-flash",
        "creator": "gemini/gemini-2.0-flash",
        "legal_checker": "gemini/gemini-2.0-flash",
        "penalizer": "gemini/gemini-2.0-flash-lite",
        "embedding": "text-embedding-3-small",
    },
    ServiceTier.PRO: {
        "auditor": "gemini/gemini-2.0-flash-lite",
        "moderator": "gemini/gemini-2.0-flash-lite",
        "researcher": "gemini/gemini-2.5-pro",
        "formatter": "anthropic/claude-3-5-sonnet-latest",
        "creator": "anthropic/claude-3-5-sonnet-latest",
        "legal_checker": "openai/gpt-4o",
        "penalizer": "openai/gpt-4o-mini",
        "embedding": "text-embedding-3-small",
    },
    ServiceTier.STUDIO: {
        "auditor": "openai/gpt-4o",
        "moderator": "gemini/gemini-2.0-flash-lite",
        "researcher": "gemini/gemini-2.5-pro",
        "formatter": "anthropic/claude-3-5-sonnet-latest",
        "creator": "anthropic/claude-3-5-sonnet-latest",
        "legal_checker": "anthropic/claude-3-5-sonnet-latest",
        "penalizer": "openai/gpt-4o",
        "embedding": "text-embedding-3-small",
    },
}


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    app_env: str = "development"
    log_level: str = "INFO"
    api_host: str = "127.0.0.1"
    api_port: int = 8000

    # 32-byte AES-256 key encoded as base64url or hex
    encryption_master_key: str = Field(
        default="AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA=",
        description="Base64url or hex encoded 32-byte key for AES-256-GCM encryption at rest.",
    )

    # PostgreSQL + pgvector & Redis
    database_url: str = "postgresql+asyncpg://postgres:postgres@localhost:5432/social_agent"
    langgraph_pg_uri: str = "postgresql://postgres:postgres@localhost:5432/social_agent"
    redis_url: str = "redis://localhost:6379/0"

    # LLM & Search Provider Keys (Platform Defaults)
    ollama_base_url: str = "http://localhost:11434"
    ollama_default_model: str = "ollama/qwen2.5:3b"
    ollama_embedding_model: str = ""
    gemini_api_key: str = ""
    openrouter_api_key: str = ""
    openai_api_key: str = ""
    anthropic_api_key: str = ""
    tavily_api_key: str = ""
    firecrawl_api_key: str = ""
    fal_key: str = ""
    elevenlabs_api_key: str = ""
    pexels_api_key: str = ""

    # Cloudflare R2 / S3 Object Storage
    r2_endpoint_url: str = ""
    r2_access_key_id: str = ""
    r2_secret_access_key: str = ""
    r2_bucket_name: str = "social-agent-assets"
    r2_public_base_url: str = ""

    # API authentication (only loopback-bound development may omit the key)
    api_key: str = ""
    rate_limit_rpm: int = 120
    public_base_url: str = "http://localhost:8000"
    frontend_base_url: str = "http://localhost:3000"
    cors_origins: list[str] = Field(
        default_factory=lambda: ["http://localhost:3000", "http://127.0.0.1:3000"]
    )
    trusted_proxies: list[str] = Field(default_factory=list)

    # OAuth App Credentials (for automated token refresh)
    linkedin_client_id: str = ""
    linkedin_client_secret: str = ""
    x_client_id: str = ""
    x_client_secret: str = ""
    facebook_app_id: str = ""
    facebook_app_secret: str = ""

    # Telegram Bot
    telegram_bot_token: str = ""
    telegram_webhook_secret: str = ""

    # HMAC-SHA256 secret for platform comment webhooks (X-Webhook-Signature)
    comment_webhook_secret: str = ""

    # Langfuse Observability
    langfuse_public_key: str = ""
    langfuse_secret_key: str = ""
    langfuse_host: str = "http://localhost:3000"

    # Editorial & FinOps Guardrails (from PRD & workflow_and_schema.md)
    max_verification_retries: int = 2
    default_monthly_budget_usd: float = 5.0
    quality_boost_budget_cap_usd: float = 0.50
    default_campaign_budget_usd: float = 0.25
    dedup_similarity_threshold: float = 0.82
    dedup_lookback_days: int = 60
    penalizer_pass_threshold: float = 8.0
    token_expiry_warning_hours: int = 48
    outlier_winner_multiplier: float = 1.5
    embedding_dimensions: int = 1536
    local_assets_dir: str = "artifacts"

    @property
    def is_local_development(self) -> bool:
        if self.app_env.lower() not in ("development", "dev"):
            return False
        host = self.api_host.strip().strip("[]").lower()
        if host == "localhost":
            return True
        try:
            return ipaddress.ip_address(host).is_loopback
        except ValueError:
            return False

    def validate_production_safety(self) -> None:
        """Fail fast when running in production with insecure dev defaults."""
        is_production = self.app_env.lower() in ("production", "prod")
        if not is_production:
            if not self.api_key and not self.is_local_development:
                raise RuntimeError(
                    "API_KEY must be configured unless development API access is bound to loopback."
                )
            if self.rate_limit_rpm < 1 and not self.is_local_development:
                raise RuntimeError(
                    "RATE_LIMIT_RPM must be positive outside loopback-bound development."
                )
            return
        if (
            self.encryption_master_key == "AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA="
            or len(self.encryption_master_key.strip()) < 32
        ):
            raise RuntimeError(
                "Insecure ENCRYPTION_MASTER_KEY default is forbidden when APP_ENV=production."
            )
        if not self.api_key or len(self.api_key.strip()) < 16:
            raise RuntimeError(
                "API_KEY (>= 16 chars) must be configured when APP_ENV=production."
            )
        if self.rate_limit_rpm < 1:
            raise RuntimeError("RATE_LIMIT_RPM must be positive in production.")
        if self.telegram_bot_token and not self.telegram_webhook_secret:
            raise RuntimeError(
                "TELEGRAM_WEBHOOK_SECRET must be set when TELEGRAM_BOT_TOKEN is configured in production."
            )
        if (
            "postgres:postgres@" in self.database_url
            or "postgres:postgres@" in self.langgraph_pg_uri
            or "CHANGE_ME" in self.database_url
            or "CHANGE_ME" in self.langgraph_pg_uri
        ):
            raise RuntimeError(
                "Default or placeholder PostgreSQL credentials are forbidden when APP_ENV=production."
            )
        parsed_redis = urlparse(self.redis_url)
        if not parsed_redis.password or "CHANGE_ME" in parsed_redis.password:
            raise RuntimeError(
                "REDIS_URL must configure a non-placeholder password when APP_ENV=production."
            )
        if not self.cors_origins or any(
            not _is_secure_production_url(origin, origin_only=True)
            for origin in self.cors_origins
        ):
            raise RuntimeError(
                "CORS_ORIGINS must contain explicit HTTPS origins in production."
            )
        if not _is_secure_production_url(self.public_base_url):
            raise RuntimeError("PUBLIC_BASE_URL must be an HTTPS URL in production.")
        if not _is_secure_production_url(self.frontend_base_url):
            raise RuntimeError("FRONTEND_BASE_URL must be an HTTPS URL in production.")


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()
