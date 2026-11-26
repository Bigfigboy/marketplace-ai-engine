"""Application settings.

Every tunable value (limits, prices, model, timeouts) comes from environment variables
or a ``.env`` file. Nothing here is a secret except ``OPENAI_API_KEY`` and ``JWT_SECRET``,
which have no default and must never be committed.
"""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic import Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

BASE_DIR = Path(__file__).resolve().parents[2]  # .../ai-engine


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=str(BASE_DIR / ".env"),
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )

    # ── Application ──────────────────────────────────────────────────────────
    app_name: str = "AI Agent Marketplace Engine"
    app_env: Literal["development", "test", "production"] = "development"
    log_level: str = "INFO"
    default_language: Literal["ru", "kk", "en"] = "ru"
    enable_demo_ui: bool = True
    enable_docs: bool = True

    # ── LLM ──────────────────────────────────────────────────────────────────
    # LLM_PROVIDER selects the backend: mock | openai | groq | gemini | openrouter | ollama.
    # There is no automatic fallback between providers or models.
    llm_provider: Literal["mock", "openai", "groq", "gemini", "openrouter", "ollama"] | None = None
    # Legacy switch kept for compatibility; used only when LLM_PROVIDER is not set.
    llm_mode: Literal["openai", "mock"] = "openai"
    llm_model: str | None = None            # overrides the provider-specific model below
    llm_base_url: str | None = None         # overrides the provider's base URL
    llm_allowed_models: str | None = None   # comma-separated; replaces the built-in free allowlist
    llm_requests_per_minute: int | None = Field(default=None, ge=1)  # engine-side guard
    llm_requests_per_day: int | None = Field(default=None, ge=1)     # engine-side guard
    llm_max_retry_after_seconds: float = Field(default=20.0, ge=0, le=600)
    llm_json_mode: Literal["auto", "native", "prompt"] = "auto"
    # reasoning_effort for thinking models; unset = provider default, "off" = do not send.
    llm_reasoning_effort: str | None = None

    groq_api_key: SecretStr | None = None
    groq_model: str | None = None
    gemini_api_key: SecretStr | None = None
    gemini_model: str | None = None
    openrouter_api_key: SecretStr | None = None
    openrouter_model: str | None = None
    openrouter_app_url: str | None = None   # optional HTTP-Referer for OpenRouter attribution
    ollama_base_url: str = "http://localhost:11434/v1"
    ollama_model: str | None = None

    openai_api_key: SecretStr | None = None
    openai_model: str = "gpt-4.1-mini"
    openai_base_url: str | None = None
    # Optional. Some reasoning models reject a non-default temperature, so it is only
    # sent when explicitly configured.
    openai_temperature: float | None = Field(default=None, ge=0, le=2)

    llm_timeout_seconds: float = Field(default=60.0, gt=0, le=600)
    llm_max_retries: int = Field(default=2, ge=0, le=5)
    llm_retry_base_delay_seconds: float = Field(default=0.5, ge=0, le=30)
    request_timeout_seconds: float = Field(default=120.0, gt=0, le=900)

    max_input_tokens: int = Field(default=12_000, ge=500, le=500_000)
    max_output_tokens: int = Field(default=1_500, ge=50, le=64_000)
    max_message_chars: int = Field(default=8_000, ge=100, le=100_000)

    # ── Cost control (prices are configuration, not code) ────────────────────
    price_input_per_1m_tokens: float | None = Field(default=None, ge=0)
    price_output_per_1m_tokens: float | None = Field(default=None, ge=0)
    price_currency: str = "USD"
    daily_spend_limit: float | None = Field(default=5.0, ge=0)
    company_daily_spend_limit: float | None = Field(default=1.0, ge=0)

    # ── Demo limits ──────────────────────────────────────────────────────────
    demo_mode: bool = True
    daily_run_limit_per_user: int = Field(default=10, ge=1)
    quota_timezone: str = "Asia/Almaty"

    # ── Rate limiting ────────────────────────────────────────────────────────
    rate_limit_per_minute: int = Field(default=30, ge=1)
    auth_failures_per_minute: int = Field(default=20, ge=1)

    # ── Files ────────────────────────────────────────────────────────────────
    max_file_size_mb: float = Field(default=10.0, gt=0, le=100)
    max_pdf_pages: int = Field(default=200, ge=1)
    max_extracted_chars: int = Field(default=500_000, ge=1_000)
    extraction_timeout_seconds: float = Field(default=30.0, gt=0, le=600)
    extraction_memory_mb: int = Field(default=1024, ge=0, le=16_384)  # 0 = no limit
    storage_dir: Path = BASE_DIR / "data" / "uploads"

    # ── RAG ──────────────────────────────────────────────────────────────────
    rag_chunk_chars: int = Field(default=900, ge=200, le=5_000)
    rag_chunk_overlap: int = Field(default=150, ge=0, le=1_000)
    rag_top_k: int = Field(default=5, ge=1, le=20)
    rag_min_score: float = Field(default=0.5, ge=0)

    # ── Database ─────────────────────────────────────────────────────────────
    database_url: str = f"sqlite:///{(BASE_DIR / 'data' / 'ai_engine.db').as_posix()}"
    auto_migrate: bool = True

    # ── Security ─────────────────────────────────────────────────────────────
    cors_origins: str = "http://localhost:8000,http://127.0.0.1:8000"
    jwt_secret: SecretStr | None = None
    jwt_algorithm: Literal["HS256", "HS384", "HS512"] = "HS256"
    jwt_audience: str | None = None
    jwt_issuer: str | None = None
    # Optional key created on startup so a local demo can be used immediately.
    demo_api_key: SecretStr | None = None
    demo_company_name: str = "Demo Company (fictional)"

    # ── Agents ───────────────────────────────────────────────────────────────
    # Comma-separated list of trusted, in-repository agent modules to load.
    agent_modules: str = "app.agents.marketing,app.agents.support,app.agents.hr"

    # ── Third-party (external_http) agents ───────────────────────────────────
    # Registry API (/registry/*) for the trusted Backend 2 / platform admin. A separate secret
    # from JWT_SECRET: business tokens can never manage agents. Unset = registry disabled.
    registry_jwt_secret: SecretStr | None = None
    registry_jwt_audience: str = "ai-engine-registry"
    registry_jwt_issuer: str | None = None            # defaults to JWT_ISSUER
    registry_token_max_ttl_seconds: int = Field(default=900, ge=60, le=3600)
    # Fernet key that encrypts external agents' credentials at rest (and keys pseudonymous ids).
    external_agent_secrets_key: SecretStr | None = None
    external_agents_enabled: bool = True
    # Optional allowlist of host suffixes (e.g. "example.com,agents.example.org"); empty = any public host.
    external_agent_allowed_host_suffixes: str = ""
    external_agent_allowed_ports: str = "443"
    external_agent_default_timeout_seconds: float = Field(default=30.0, gt=0, le=120)
    external_agent_max_timeout_seconds: float = Field(default=60.0, gt=0, le=120)
    external_agent_connect_timeout_seconds: float = Field(default=5.0, gt=0, le=30)
    external_agent_max_request_bytes: int = Field(default=64 * 1024, ge=1024, le=1024 * 1024)
    external_agent_max_response_bytes: int = Field(default=256 * 1024, ge=1024, le=4 * 1024 * 1024)
    external_agent_max_concurrency: int = Field(default=16, ge=1, le=1000)          # whole engine
    external_agent_default_concurrency: int = Field(default=4, ge=1, le=100)        # per agent

    @field_validator("openai_api_key", "jwt_secret", "demo_api_key", "groq_api_key", "gemini_api_key",
                     "openrouter_api_key", "registry_jwt_secret", "external_agent_secrets_key", mode="before")
    @classmethod
    def _empty_secret_is_none(cls, value: object) -> object:
        if isinstance(value, str) and not value.strip():
            return None
        return value

    @field_validator(
        "openai_temperature",
        "price_input_per_1m_tokens",
        "price_output_per_1m_tokens",
        "daily_spend_limit",
        "company_daily_spend_limit",
        "openai_base_url",
        "jwt_audience",
        "jwt_issuer",
        "llm_provider",
        "llm_model",
        "llm_base_url",
        "llm_allowed_models",
        "llm_requests_per_minute",
        "llm_requests_per_day",
        "groq_model",
        "gemini_model",
        "openrouter_model",
        "openrouter_app_url",
        "ollama_model",
        "registry_jwt_issuer",
        mode="before",
    )
    @classmethod
    def _empty_is_none(cls, value: object) -> object:
        if isinstance(value, str) and not value.strip():
            return None
        return value

    @property
    def max_file_size_bytes(self) -> int:
        return int(self.max_file_size_mb * 1024 * 1024)

    @property
    def cors_origin_list(self) -> list[str]:
        origins = [o.strip() for o in self.cors_origins.split(",") if o.strip()]
        # A wildcard together with credentials is unsafe; it is never allowed.
        return [o for o in origins if o != "*"]

    @property
    def registry_secret_problem(self) -> str | None:
        """Why the registry is unusable, or None. A weak or reused secret disables it (fail closed)."""
        if self.registry_jwt_secret is None:
            return "REGISTRY_JWT_SECRET is not set"
        value = self.registry_jwt_secret.get_secret_value()
        if len(value) < 32:
            return "REGISTRY_JWT_SECRET is shorter than 32 characters"
        if self.jwt_secret is not None and value == self.jwt_secret.get_secret_value():
            return "REGISTRY_JWT_SECRET must differ from JWT_SECRET"
        return None

    @property
    def external_allowed_host_suffixes(self) -> tuple[str, ...]:
        return tuple(h.strip().lower().lstrip(".") for h in self.external_agent_allowed_host_suffixes.split(",")
                     if h.strip())

    @property
    def external_allowed_ports(self) -> frozenset[int]:
        return frozenset(int(p) for p in self.external_agent_allowed_ports.split(",") if p.strip().isdigit())

    @property
    def agent_module_list(self) -> list[str]:
        return [m.strip() for m in self.agent_modules.split(",") if m.strip()]

    @property
    def active_llm_provider(self) -> str:
        if self.llm_provider:
            return self.llm_provider
        return "mock" if self.llm_mode == "mock" else "openai"

    @property
    def llm_allowed_model_list(self) -> tuple[str, ...] | None:
        if not self.llm_allowed_models:
            return None
        items = tuple(m.strip() for m in self.llm_allowed_models.split(",") if m.strip())
        return items or None

    @property
    def openai_configured(self) -> bool:
        return self.openai_api_key is not None and bool(self.openai_api_key.get_secret_value())


@lru_cache
def get_settings() -> Settings:
    return Settings()
