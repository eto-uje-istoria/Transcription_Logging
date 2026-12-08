"""Shared HTTP dependencies for identity and persistence."""

from typing import Annotated, cast

from fastapi import Depends, HTTPException, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy.orm import Session, sessionmaker

from app.application.publication import PublicationService
from app.application.reading import View
from app.core.security import AdminAuth

bearer_auth = HTTPBearer(auto_error=False)


def session_factory(request: Request) -> sessionmaker[Session]:
    """Return the process's application session factory."""
    return cast(sessionmaker[Session], request.app.state.sessions)


def admin_auth(request: Request) -> AdminAuth:
    """Return the authentication service initialized at API startup."""
    return cast(AdminAuth, request.app.state.admin_auth)


def require_admin(
    request: Request,
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer_auth)],
) -> str:
    """Require a valid Bearer token associated with the current administrator."""
    username = admin_auth(request).identity(credentials.credentials) if credentials else None
    if not username:
        raise HTTPException(
            401, "Valid administrator credentials required", headers={"WWW-Authenticate": "Bearer"}
        )
    return username


def draft_view(
    request: Request,
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(bearer_auth)],
    view: View = "published",
) -> bool:
    """Require authentication only when the caller explicitly selects a draft."""
    if view == "draft":
        require_admin(request, credentials)
    return view == "draft"


def publication_service(request: Request) -> PublicationService:
    """Return access to application-level publication operations."""
    return cast(PublicationService, request.app.state.publication_service)
