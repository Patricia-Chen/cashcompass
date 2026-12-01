"""Application configuration.

Every setting comes from the environment (NFR-12). Nothing secret has a default.
"""
from __future__ import annotations

from functools import lru_cache
from typing import Literal

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

# PRD §9.13 / [D7]: the base currency is a system constant, never a column and
# never user-configurable. Changing it is a code change, on purpose.
BASE_CURRENCY: str = "HKD"
SUPPORTED_CURRENCIES: frozenset[str] = frozenset({"HKD", "CNY", "USD"})


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env", env_file_encoding="utf-8", extra="ignore", case_sensitive=False
    )

    # --- runtime ---
    app_env: Literal["dev", "staging", "prod"] = "dev"
    # Deployment fact: v1 is served IP-direct over plain HTTP (no domain, no TLS),
    # where a Secure cookie would never come back to the browser. None derives
    # the flag from app_env (secure whenever not dev); HTTP-only hosts set false.
    cookie_secure: bool | None = None
    secret_key: str = Field(min_length=32)
    base_url: str = "http://localhost:8000"
    port: int = 8000
    log_level: str = "INFO"

    # --- storage ---
    database_url: str = "postgresql+psycopg://cashcompass:cashcompass@localhost:5432/cashcompass"
    redis_url: str = "redis://localhost:6379/0"
    data_dir: str = "data"

    # --- model provider ---
    # Set LLM_ENABLED=false to run the product in rule-based degraded mode on
    # purpose (NFR-08).  Used by CI and by demos where no provider is reachable;
    # every feature must still work, only the narrative is templated.
    llm_enabled: bool = True
    model_main: str = "gpt-4o-mini"
    model_parse: str = "gpt-4o-mini"
    llm_api_key: str = ""
    llm_base_url: str = ""
    embedding_model: str = "text-embedding-3-small"

    # --- agent loop bounds (PRD §9.1) ---
    max_tool_iterations: int = 8
    max_turn_tokens: int = 32_000
    turn_timeout_seconds: float = 45.0
    # Per-attempt bound on a single model call. This is a property of the provider
    # in use, not of the product: an OpenAI-compatible relay was measured at over
    # 25 s narrating one large tool envelope, so a hardcoded 25 s killed healthy
    # calls, reported them as an outage and tripped the circuit breaker -- which
    # then degraded every subsequent turn for its whole cooldown.
    model_attempt_timeout_seconds: float = 25.0
    daily_token_budget: int = 10_000_000

    # --- exchange rates (A3) ---
    fx_api_url: str = "https://api.frankfurter.app"
    fx_base_currency: str = BASE_CURRENCY

    # --- tracing ---
    langfuse_enabled: bool = False
    langfuse_host: str = "http://localhost:3000"
    langfuse_public_key: str = ""
    langfuse_secret_key: str = ""

    # --- feature flags ---
    enable_pgvector: bool = False
    enable_scheduler: bool = True

    # --- clock ---
    # The product's "today". Every engine, tool and route resolves the current date
    # through app.clock so that they cannot disagree. The base currency is HKD and
    # the users are in Hong Kong, so the default is local rather than UTC: a UTC
    # date is still yesterday for the first eight hours of a UTC+8 day.
    app_timezone: str = "Asia/Hong_Kong"

    # --- product defaults (PRD §9.8, [D3]) ---
    default_safety_buffer_hkd: float = 500.0
    default_large_purchase_threshold_hkd: float = 2000.0
    projection_horizon_days: int = 90
    categorisation_confidence_threshold: float = 0.70

    @field_validator("fx_base_currency")
    @classmethod
    def _base_currency_is_fixed(cls, value: str) -> str:
        if value != BASE_CURRENCY:
            # [D7]: refusing here is cheaper than auditing every aggregation later.
            raise ValueError(f"base currency is fixed to {BASE_CURRENCY} and is not configurable")
        return value

    @property
    def is_prod(self) -> bool:
        return self.app_env == "prod"

    @property
    def effective_cookie_secure(self) -> bool:
        return (self.app_env != "dev") if self.cookie_secure is None else self.cookie_secure


@lru_cache
def get_settings() -> Settings:
    return Settings()  # type: ignore[call-arg]
