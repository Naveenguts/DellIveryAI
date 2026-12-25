"""
PostgreSQL connection configuration and pooling helpers.

Security & safety guarantees:
- Normalizes Render-style `postgres://` URLs to `postgresql://` for psycopg v3.
- Never logs or includes raw DATABASE_URL credentials in error messages.
- Creates connection pools lazily and only when `DATABASE_URL` is configured.
- Supports clean shutdown via `close_postgres_pools()`.
"""

from __future__ import annotations

import threading
from urllib.parse import urlparse

_POOL_LOCK = threading.Lock()
_POOLS: dict[tuple[str, str | None], object] = {}


def normalize_database_url(raw_url: str | None) -> str | None:
    """
    Validate and normalize a PostgreSQL connection URL for psycopg v3.

    Returns `None` when unset or blank. Converts `postgres://` (used by Render
    and some PaaS providers) to `postgresql://`. Raises `ValueError` without
    echoing the URL if an unsupported scheme is supplied.
    """
    if raw_url is None:
        return None
    cleaned = raw_url.strip()
    if not cleaned:
        return None
    if cleaned.startswith("postgres://"):
        cleaned = "postgresql://" + cleaned[len("postgres://") :]
    parsed = urlparse(cleaned)
    if parsed.scheme not in {"postgresql", "postgresql+psycopg"}:
        raise ValueError(
            "DATABASE_URL must be a valid PostgreSQL URL starting with "
            "'postgres://' or 'postgresql://'."
        )
    if parsed.scheme == "postgresql+psycopg":
        cleaned = "postgresql://" + cleaned[len("postgresql+psycopg://") :]
        parsed = urlparse(cleaned)
    if not parsed.hostname:
        raise ValueError("DATABASE_URL is missing a hostname.")
    return cleaned


def redact_database_url(raw_url: str | None) -> str:
    """Return a non-secret display form of DATABASE_URL for safe diagnostics."""
    if not raw_url or not raw_url.strip():
        return "not_configured"
    try:
        normalized = normalize_database_url(raw_url)
    except ValueError:
        return "invalid_url"
    if not normalized:
        return "not_configured"
    parsed = urlparse(normalized)
    host = parsed.hostname or "unknown-host"
    port = f":{parsed.port}" if parsed.port else ""
    db = parsed.path or ""
    return f"postgresql://***@{host}{port}{db}"


def _configure_search_path_callback(schema: str):
    """Build a psycopg ConnectionPool configure hook pinning `search_path`."""
    from psycopg import sql

    def _configure(conn) -> None:
        conn.execute(sql.SQL("SET search_path TO {}").format(sql.Identifier(schema)))
        conn.commit()

    return _configure


def get_postgres_pool(database_url: str, *, schema: str | None = None):
    """
    Return a thread-safe cached `psycopg_pool.ConnectionPool` keyed by
    `(normalized_url, schema)`. Uses `dict_row` so queries behave like SQLite Row.
    """
    from psycopg.rows import dict_row
    from psycopg_pool import ConnectionPool

    normalized = normalize_database_url(database_url)
    if not normalized:
        raise ValueError("DATABASE_URL is required to open a PostgreSQL pool.")
    key = (normalized, schema)

    with _POOL_LOCK:
        pool = _POOLS.get(key)
        if pool is None:
            kwargs = {"row_factory": dict_row, "autocommit": False}
            configure = _configure_search_path_callback(schema) if schema else None
            pool = ConnectionPool(
                conninfo=normalized,
                min_size=1,
                max_size=10,
                open=True,
                kwargs=kwargs,
                configure=configure,
            )
            _POOLS[key] = pool
        return pool


def close_postgres_pools() -> None:
    """Close all cached PostgreSQL pools cleanly (called during app shutdown)."""
    with _POOL_LOCK:
        pools = list(_POOLS.values())
        _POOLS.clear()
    for pool in pools:
        try:
            pool.close()  # type: ignore[attr-defined]
        except Exception:
            pass
