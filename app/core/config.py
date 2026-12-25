"""
Application configuration loaded from environment variables using python-dotenv.

Why this module exists:
- Keeps all settings (app name, ports, CORS origins, debug flag) in one place.
- Reads values from a local `.env` file during development so you don't hardcode
  configuration or secrets inside Python source files.
- Real OS environment variables always take priority over `.env` (`override=False`).
"""

from dataclasses import dataclass, field
from functools import lru_cache
import math
import os
from pathlib import Path

from dotenv import load_dotenv

# Resolve project root (`<workspace>/`) regardless of where uvicorn is launched.
BASE_DIR = Path(__file__).resolve().parents[2]
ENV_FILE = BASE_DIR / ".env"

# Load variables from `.env` into `os.environ` without overriding existing shell vars.
load_dotenv(dotenv_path=ENV_FILE, override=False)


def _parse_bool(value: str | None, default: bool = False) -> bool:
    """Convert common string values ('true', '1', 'yes') into a Python boolean."""
    if value is None:
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


def _parse_csv(value: str | None, default: list[str]) -> list[str]:
    """Split a comma-separated environment variable into a clean list of strings."""
    if not value:
        return default
    return [item.strip() for item in value.split(",") if item.strip()]


@dataclass(frozen=True)
class Settings:
    """
    Immutable settings object used across the FastAPI backend.

    Using `frozen=True` prevents accidental mutation of configuration at runtime.
    """

    app_name: str = field(default_factory=lambda: os.getenv("APP_NAME", "Dellivery Rescue AI"))
    app_version: str = field(default_factory=lambda: os.getenv("APP_VERSION", "0.1.0"))
    app_env: str = field(default_factory=lambda: os.getenv("APP_ENV", "development"))
    debug: bool = field(default_factory=lambda: _parse_bool(os.getenv("DEBUG"), default=True))

    host: str = field(default_factory=lambda: os.getenv("HOST", "127.0.0.1"))
    port: int = field(default_factory=lambda: int(os.getenv("PORT", "8000")))

    # Reserved prefix for upcoming versioned endpoints (e.g., /api/v1/ndrs, /api/v1/conversations)
    api_v1_prefix: str = field(default_factory=lambda: os.getenv("API_V1_PREFIX", "/api/v1"))

    # Allowed origins for the React frontend (Vite uses 5173, CRA/Next often uses 3000)
    cors_origins: list[str] = field(
        default_factory=lambda: _parse_csv(
            os.getenv("CORS_ORIGINS"),
            default=[
                "http://localhost:5173",
                "http://127.0.0.1:5173",
                "http://localhost:3000",
                "http://127.0.0.1:3000",
            ],
        )
    )

    log_level: str = field(default_factory=lambda: os.getenv("LOG_LEVEL", "INFO").upper())

    # Local dataset path for development/analysis only.
    # Production evaluation retrieves shipment data from the Dellivery TMS API.
    ndr_dataset_path: Path = field(
        default_factory=lambda: (
            BASE_DIR / os.getenv("NDR_DATASET_PATH", "data/ndr_events.jsonl")
        ).resolve()
    )

    # Dellivery TMS API configuration (sandbox/production).
    # `repr=False` prevents accidental exposure of the bearer token in logs or tracebacks.
    tms_base_url: str = field(
        default_factory=lambda: os.getenv(
            "TMS_BASE_URL", "https://d2fx6o52qv8n2b.cloudfront.net"
        ).rstrip("/")
    )
    tms_api_key: str | None = field(
        default_factory=lambda: (os.getenv("TMS_API_KEY") or "").strip() or None,
        repr=False,
    )
    tms_timeout: float = field(default_factory=lambda: float(os.getenv("TMS_TIMEOUT", "10.0")))
    tms_max_retries: int = field(default_factory=lambda: int(os.getenv("TMS_MAX_RETRIES", "3")))

    # Hard deadline for a complete TMS write operation (including rate-limit waits & retries).
    # SQLite lease duration must exceed this deadline plus a safety buffer.
    tms_operation_timeout_seconds: float = field(
        default_factory=lambda: float(os.getenv("TMS_OPERATION_TIMEOUT_SECONDS", "45.0"))
    )
    tms_operation_lease_seconds: float = field(
        default_factory=lambda: float(os.getenv("TMS_OPERATION_LEASE_SECONDS", "90.0"))
    )

    # Optional PostgreSQL connection URL (e.g., Render PostgreSQL).
    # When set, conversation & idempotency stores automatically use PostgreSQL.
    # `repr=False` prevents exposing credentials in logs or tracebacks.
    database_url: str | None = field(
        default_factory=lambda: (os.getenv("DATABASE_URL") or "").strip() or None,
        repr=False,
    )

    # Persistent SQLite database tracking TMS write operations for idempotency.
    idempotency_db_path: Path = field(
        default_factory=lambda: (
            BASE_DIR / os.getenv("IDEMPOTENCY_DB_PATH", "data/tms_operations.db")
        ).resolve()
    )

    # Separate SQLite database for conversation and message persistence.
    conversations_db_path: Path = field(
        default_factory=lambda: (
            BASE_DIR / os.getenv("CONVERSATIONS_DB_PATH", "data/conversations.db")
        ).resolve()
    )

    # LLM provider configuration (Step 2: Agent Intelligence & Intent Detection).
    # `repr=False` prevents exposing the LLM API key in logs or tracebacks.
    llm_provider: str = field(
        default_factory=lambda: os.getenv("LLM_PROVIDER", "").strip().lower()
    )
    llm_api_key: str | None = field(
        default_factory=lambda: (os.getenv("LLM_API_KEY") or "").strip() or None,
        repr=False,
    )
    llm_model: str = field(default_factory=lambda: os.getenv("LLM_MODEL", "gpt-4o-mini").strip())
    llm_base_url: str = field(
        default_factory=lambda: os.getenv("LLM_BASE_URL", "https://api.openai.com/v1").rstrip("/")
    )
    llm_timeout_seconds: float = field(
        default_factory=lambda: float(os.getenv("LLM_TIMEOUT_SECONDS", "15.0"))
    )
    llm_max_attempts: int = field(
        default_factory=lambda: int(os.getenv("LLM_MAX_ATTEMPTS", "3"))
    )
    llm_total_deadline_seconds: float = field(
        default_factory=lambda: float(os.getenv("LLM_TOTAL_DEADLINE_SECONDS", "60.0"))
    )
    llm_max_retry_after_seconds: float = field(
        default_factory=lambda: float(os.getenv("LLM_MAX_RETRY_AFTER_SECONDS", "15.0"))
    )
    llm_base_backoff_seconds: float = field(
        default_factory=lambda: float(os.getenv("LLM_BASE_BACKOFF_SECONDS", "0.75"))
    )
    llm_max_backoff_seconds: float = field(
        default_factory=lambda: float(os.getenv("LLM_MAX_BACKOFF_SECONDS", "8.0"))
    )
    agent_confidence_threshold: float = field(
        default_factory=lambda: float(os.getenv("AGENT_CONFIDENCE_THRESHOLD", "0.6"))
    )

    # Read-only operations dashboard cache TTL (15-30 seconds to protect TMS 30 req/min limit).
    ops_cache_ttl_seconds: float = field(
        default_factory=lambda: float(os.getenv("OPS_CACHE_TTL_SECONDS", "20.0"))
    )
    # Full NDR/metrics snapshot TTL (default 180s > ~80-120s 41-page TMS scan).
    ops_snapshot_ttl_seconds: float = field(
        default_factory=lambda: float(os.getenv("OPS_SNAPSHOT_TTL_SECONDS", "180.0"))
    )

    # Explicit offline demo toggle: when True, uses in-process DemoMockTMSTransport
    # instead of making HTTP requests to Dellivery TMS. NEVER enabled by default.
    demo_mock_tms: bool = field(
        default_factory=lambda: _parse_bool(os.getenv("DEMO_MOCK_TMS"), default=False)
    )

    # Operator authentication & RBAC (always enforced in APP_ENV=production).
    # `OPS_API_KEYS` uses comma-separated `token:operator_id:role` format.
    ops_auth_enabled: bool = field(
        default_factory=lambda: _parse_bool(os.getenv("OPS_AUTH_ENABLED"), default=False)
    )
    ops_api_keys: str | None = field(
        default_factory=lambda: (os.getenv("OPS_API_KEYS") or "").strip() or None,
        repr=False,
    )
    # Disable Swagger docs, ReDoc, and OpenAPI schema in production unless explicitly enabled.
    enable_api_docs: bool = field(
        default_factory=lambda: _parse_bool(
            os.getenv("ENABLE_API_DOCS"),
            default=os.getenv("APP_ENV", "development").strip().lower() != "production",
        )
    )
    # Inbound rate limiting (protects API & LLM/TMS quotas from flooding).
    inbound_rate_limit_per_minute: int = field(
        default_factory=lambda: int(os.getenv("INBOUND_RATE_LIMIT_PER_MINUTE", "120"))
    )
    trust_proxy_headers: bool = field(
        default_factory=lambda: _parse_bool(os.getenv("TRUST_PROXY_HEADERS"), default=False)
    )
    # Short-lived HMAC-signed conversation-scoped tokens for customer chat clients.
    customer_session_secret: str | None = field(
        default_factory=lambda: (os.getenv("CUSTOMER_SESSION_SECRET") or "").strip() or None,
        repr=False,
    )
    customer_session_ttl_seconds: int = field(
        default_factory=lambda: int(os.getenv("CUSTOMER_SESSION_TTL_SECONDS", "3600"))
    )

    def __post_init__(self) -> None:
        min_buffer_seconds = 15.0
        if (
            not math.isfinite(self.tms_operation_timeout_seconds)
            or self.tms_operation_timeout_seconds <= 0
        ):
            raise ValueError("TMS_OPERATION_TIMEOUT_SECONDS must be a finite number > 0.")
        if (
            not math.isfinite(self.tms_operation_lease_seconds)
            or self.tms_operation_lease_seconds
            < self.tms_operation_timeout_seconds + min_buffer_seconds
        ):
            raise ValueError(
                "TMS_OPERATION_LEASE_SECONDS must be at least "
                f"TMS_OPERATION_TIMEOUT_SECONDS + {min_buffer_seconds:.0f}s "
                f"({self.tms_operation_timeout_seconds + min_buffer_seconds:.1f}s)."
            )
        if not math.isfinite(self.llm_timeout_seconds) or self.llm_timeout_seconds <= 0:
            raise ValueError("LLM_TIMEOUT_SECONDS must be a finite number > 0.")
        if self.llm_max_attempts < 1:
            raise ValueError("LLM_MAX_ATTEMPTS must be >= 1.")
        if (
            not math.isfinite(self.llm_total_deadline_seconds)
            or self.llm_total_deadline_seconds <= 0
        ):
            raise ValueError("LLM_TOTAL_DEADLINE_SECONDS must be a finite number > 0.")
        if (
            not math.isfinite(self.llm_max_retry_after_seconds)
            or self.llm_max_retry_after_seconds < 0
        ):
            raise ValueError("LLM_MAX_RETRY_AFTER_SECONDS must be a finite number >= 0.")
        if (
            not math.isfinite(self.llm_base_backoff_seconds)
            or self.llm_base_backoff_seconds < 0
        ):
            raise ValueError("LLM_BASE_BACKOFF_SECONDS must be a finite number >= 0.")
        if (
            not math.isfinite(self.llm_max_backoff_seconds)
            or self.llm_max_backoff_seconds < 0
        ):
            raise ValueError("LLM_MAX_BACKOFF_SECONDS must be a finite number >= 0.")
        if (
            not math.isfinite(self.agent_confidence_threshold)
            or not (0.0 <= self.agent_confidence_threshold <= 1.0)
        ):
            raise ValueError("AGENT_CONFIDENCE_THRESHOLD must be between 0.0 and 1.0.")
        if (
            not math.isfinite(self.ops_cache_ttl_seconds)
            or not (15.0 <= self.ops_cache_ttl_seconds <= 30.0)
        ):
            raise ValueError("OPS_CACHE_TTL_SECONDS must be between 15.0 and 30.0 seconds.")
        if (
            not math.isfinite(self.ops_snapshot_ttl_seconds)
            or not (30.0 <= self.ops_snapshot_ttl_seconds <= 3600.0)
        ):
            raise ValueError("OPS_SNAPSHOT_TTL_SECONDS must be between 30.0 and 3600.0 seconds.")
        if self.inbound_rate_limit_per_minute < 1:
            raise ValueError("INBOUND_RATE_LIMIT_PER_MINUTE must be >= 1.")
        if self.database_url is not None:
            from app.core.database import normalize_database_url

            normalized = normalize_database_url(self.database_url)
            object.__setattr__(self, "database_url", normalized)


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """
    Return a single cached Settings instance for the lifetime of the process.

    `lru_cache(maxsize=1)` ensures we only read and parse environment variables once.
    """
    return Settings()
