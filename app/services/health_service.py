"""
Health-check service.

Separating logic into a service layer keeps routers thin and easy to test.
Later, readiness checks (such as database status) can be added here without
cluttering `app/routers/health.py`.
"""

from datetime import datetime, timezone
import time

from app.core.config import Settings
from app.models.common import HealthResponse

# Monotonic clock is unaffected by system clock adjustments, making it ideal for uptime.
_PROCESS_START_MONOTONIC = time.monotonic()


def get_health_status(settings: Settings) -> HealthResponse:
    """Build the current service health report."""
    uptime_seconds = round(time.monotonic() - _PROCESS_START_MONOTONIC, 2)

    return HealthResponse(
        status="ok",
        service=settings.app_name,
        version=settings.app_version,
        environment=settings.app_env,
        timestamp_utc=datetime.now(timezone.utc),
        uptime_seconds=uptime_seconds,
    )
