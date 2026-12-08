"""API composition root; the worker owns all heavy model initialization."""

from __future__ import annotations

from contextlib import asynccontextmanager

import httpx
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app.api.errors import install_error_handlers
from app.api.limits import RequestSizeLimit
from app.api.routes.auth import router as auth_router
from app.api.routes.documents import chunks_router
from app.api.routes.documents import router as documents_router
from app.api.routes.health import router as health_router
from app.api.routes.meetings import jobs_router
from app.api.routes.meetings import router as meetings_router
from app.api.schemas import APIErrorResponse
from app.application.exports import ExportService
from app.application.jobs import JobQueue
from app.application.meetings import MeetingService
from app.application.publication import PublicationService
from app.core.config import Settings
from app.core.logging import setup_logging
from app.core.security import AdminAuth, LoginLimiter
from app.db.session import sessions, sqlite_engine
from app.rag.qdrant import QdrantIndex
from app.storage.files import FileStorage


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Own service dependencies for one process and dispose them on shutdown."""
    settings = app.state.settings
    settings.validate_api_secrets()
    setup_logging("api", settings.log_level)
    engine = sqlite_engine(settings)
    app.state.sessions = sessions(engine)
    storage = FileStorage(settings)
    queue = JobQueue(app.state.sessions, settings)
    app.state.meeting_service = MeetingService(storage, queue)
    app.state.publication_service = PublicationService(storage, queue)
    app.state.export_service = ExportService(settings, storage)
    app.state.admin_auth = AdminAuth(settings, app.state.sessions)
    app.state.login_limiter = LoginLimiter()
    try:
        with httpx.Client(base_url=settings.qdrant_url, timeout=5, trust_env=False) as client:
            app.state.qdrant = QdrantIndex(settings, client)
            yield
    finally:
        engine.dispose()


def root() -> dict[str, str]:
    """Describe the service entry points."""
    return {
        "service": "meeting-transcription-service",
        "docs": "/docs",
        "health": "/health",
    }


def create_app(settings: Settings | None = None) -> FastAPI:
    """Build the HTTP service without instantiating the ML pipeline."""
    settings = settings or Settings()
    api = FastAPI(
        title="Meeting Transcription API",
        version=settings.service_version,
        lifespan=lifespan,
        responses={
            code: {"model": APIErrorResponse}
            for code in (400, 401, 403, 404, 409, 413, 415, 422, 429, 503)
        },
    )
    api.state.settings = settings
    install_error_handlers(api)
    api.add_middleware(RequestSizeLimit, upload_bytes=settings.max_upload_size_mb * 1024 * 1024)
    if settings.cors_allowed_origins:
        api.add_middleware(
            CORSMiddleware,
            allow_origins=settings.cors_allowed_origins,
            allow_methods=["GET", "POST", "PATCH", "PUT", "DELETE"],
            allow_headers=["Authorization", "Content-Type", "If-Match"],
            expose_headers=["Content-Disposition"],
        )
    api.include_router(health_router)
    api.include_router(auth_router)
    api.include_router(meetings_router)
    api.include_router(jobs_router)
    api.include_router(documents_router)
    api.include_router(chunks_router)
    api.add_api_route("/", root, methods=["GET"], tags=["system"])
    return api


app = create_app()
