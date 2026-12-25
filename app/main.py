"""
Main entry point for the Dellivery Rescue AI FastAPI backend.

Run locally with:
    uvicorn app.main:app --reload
"""

from contextlib import asynccontextmanager
import logging
from uuid import uuid4

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware

from app.core.config import get_settings
from app.core.exceptions import register_exception_handlers
from app.core.logging_config import configure_logging
from app.models.common import RootResponse
from app.routers import conversations, eval as eval_router, health, ndr, ops

# Load configuration and initialize logging before creating the FastAPI app.
settings = get_settings()
configure_logging(settings.log_level)
logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI):
    """
    Runs setup code when the server starts and cleanup code when it stops.
    In later phases, database pools or background pollers can start/stop here.
    """
    logger.info(
        "Starting %s v%s (env=%s, debug=%s)",
        settings.app_name,
        settings.app_version,
        settings.app_env,
        settings.debug,
    )
    yield
    logger.info("Shutting down %s", settings.app_name)


def create_app() -> FastAPI:
    """Application factory that builds and configures the FastAPI instance."""
    application = FastAPI(
        title=settings.app_name,
        version=settings.app_version,
        description=(
            "Backend API for Dellivery Rescue AI — an NDR rescue pilot "
            "(initial scaffold; AI and TMS integrations are not implemented yet)."
        ),
        debug=settings.debug,
        lifespan=lifespan,
    )

    # 1. CORS middleware: allows the React frontend running on another port
    #    (e.g., localhost:5173) to call this backend (localhost:8000).
    application.add_middleware(
        CORSMiddleware,
        allow_origins=settings.cors_origins,
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )

    # 2. Request-ID middleware: tags every request/response with a unique ID
    #    to make logs and error reports easy to trace.
    @application.middleware("http")
    async def add_request_id(request: Request, call_next):
        request_id = request.headers.get("X-Request-ID") or str(uuid4())
        request.state.request_id = request_id
        response = await call_next(request)
        response.headers["X-Request-ID"] = request_id
        return response

    # 3. Global error handlers: ensures consistent JSON errors across all endpoints.
    register_exception_handlers(application)

    # 4. Routers: register endpoint modules here.
    application.include_router(health.router)
    # Local development/analysis dataset routes (not production TMS integration).
    application.include_router(ndr.router, prefix=settings.api_v1_prefix)
    # Step 1 conversation management routes.
    application.include_router(conversations.router, prefix=settings.api_v1_prefix)
    # Step 4 official challenge evaluation API routes.
    application.include_router(eval_router.router, prefix="/api/eval")
    # Phase 1 read-only operations dashboard & KPI routes.
    application.include_router(ops.router, prefix=settings.api_v1_prefix)

    # 5. Root endpoint: handy quick-check pointing to interactive docs and health check.
    @application.get("/", response_model=RootResponse, tags=["Meta"], summary="API root info")
    def root() -> RootResponse:
        return RootResponse(
            service=settings.app_name,
            version=settings.app_version,
            environment=settings.app_env,
            docs_url="/docs",
            health_url="/health",
        )

    return application


# ASGI app object that uvicorn imports (`app.main:app`).
app = create_app()
