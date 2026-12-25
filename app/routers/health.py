"""
Health-check router.

Exposes `GET /health` so you (and deployment platforms or the React frontend)
can verify the backend is up and responding.
"""

from fastapi import APIRouter, Depends

from app.core.config import Settings, get_settings
from app.models.common import HealthResponse
from app.services.health_service import get_health_status

router = APIRouter(tags=["Health"])


@router.get(
    "/health",
    response_model=HealthResponse,
    summary="Service health check",
    description="Returns basic service status, version, environment, UTC timestamp, and uptime.",
)
def health_check(settings: Settings = Depends(get_settings)) -> HealthResponse:
    """Verify that the FastAPI server is running."""
    return get_health_status(settings)
