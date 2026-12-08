"""System probes that never import or initialize ML components."""

from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session, sessionmaker

from app.api.dependencies import session_factory
from app.api.schemas import HealthResponse
from app.db.models import AdminUser

router = APIRouter(tags=["system"])


@router.get("/health", response_model=HealthResponse)
def health(request: Request) -> HealthResponse:
    """Report that the HTTP process is serving requests."""
    settings = request.app.state.settings
    return HealthResponse(
        status="ok",
        service=settings.service_name,
        version=settings.service_version,
    )


@router.get("/ready", response_model=HealthResponse)
def ready(
    request: Request,
    factory: Annotated[sessionmaker[Session], Depends(session_factory)],
) -> HealthResponse:
    """Check that the initialized database and vector index service are reachable."""
    try:
        with factory() as session:
            has_admin = session.get(AdminUser, 1) is not None
    except SQLAlchemyError as exc:
        raise HTTPException(503, "Service unavailable") from exc
    if not has_admin:
        raise HTTPException(503, "Service unavailable")
    if not request.app.state.qdrant.ready():
        raise HTTPException(503, "Service unavailable")
    return health(request)
