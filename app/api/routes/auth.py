"""HTTP login and token verification for the administrator."""

from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Request, Response

from app.api.dependencies import admin_auth, require_admin
from app.api.schemas import AdminIdentity, LoginRequest, TokenResponse

router = APIRouter(prefix="/v1/auth", tags=["auth"])


@router.post("/login")
def login(payload: LoginRequest, request: Request, response: Response) -> TokenResponse:
    """Issue a short-lived Bearer token after rate-limited credential verification."""
    client = request.client.host if request.client else "unknown"
    if not request.app.state.login_limiter.allow(client):
        raise HTTPException(429, "Too many login attempts", headers={"Retry-After": "60"})
    token = admin_auth(request).login(payload.username, payload.password.get_secret_value())
    if token is None:
        raise HTTPException(
            401, "Invalid username or password", headers={"WWW-Authenticate": "Bearer"}
        )
    response.headers["Cache-Control"] = "no-store"
    return TokenResponse(
        access_token=token, expires_in=request.app.state.settings.jwt_ttl_minutes * 60
    )


@router.get("/me")
def me(username: Annotated[str, Depends(require_admin)], response: Response) -> AdminIdentity:
    """Return the authenticated administrator's identity."""
    response.headers["Cache-Control"] = "no-store"
    return AdminIdentity(username=username)
