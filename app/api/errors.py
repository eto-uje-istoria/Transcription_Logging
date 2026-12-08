"""HTTP error envelopes without provider, validation-input or filesystem details."""

import logging
from collections.abc import Mapping
from time import perf_counter
from uuid import uuid4

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from starlette.exceptions import HTTPException
from starlette.responses import JSONResponse, Response

from app.api.limits import BodyTooLarge
from app.core.exceptions import (
    AudioProcessingError,
    ConflictError,
    NotFoundError,
    QueueFullError,
    UploadTooLarge,
)

logger = logging.getLogger(__name__)

_HTTP_CODES = {
    400: "bad_request",
    401: "unauthorized",
    403: "forbidden",
    404: "not_found",
    409: "conflict",
    413: "upload_too_large",
    415: "unsupported_audio",
    422: "validation_error",
    429: "rate_limited",
    503: "unavailable",
}


def install_error_handlers(api: FastAPI) -> None:
    """Attach request IDs and return a uniform error contract."""

    @api.middleware("http")
    async def request_id(request: Request, call_next) -> Response:
        request.state.request_id = str(uuid4())
        started = perf_counter()
        try:
            response = await call_next(request)
        except BodyTooLarge:
            response = error_response(
                request, 413, "upload_too_large", "Request body exceeds the configured limit"
            )
        except Exception:
            logger.exception("HTTP request failed", extra={"request_id": request.state.request_id})
            response = error_response(request, 500, "internal_error", "Internal service error")
        response.headers["X-Request-ID"] = request.state.request_id
        if request.url.path.startswith("/v1/"):
            response.headers["Cache-Control"] = "no-store"
        logger.info(
            "HTTP response",
            extra={
                "request_id": request.state.request_id,
                "method": request.method,
                "route": getattr(request.scope.get("route"), "path", "unmatched"),
                "status_code": response.status_code,
                "duration_seconds": perf_counter() - started,
            },
        )
        return response

    @api.exception_handler(HTTPException)
    async def http_error(request: Request, exc: HTTPException) -> JSONResponse:
        if isinstance(exc.__cause__, BodyTooLarge) or isinstance(exc.__context__, BodyTooLarge):
            return error_response(
                request, 413, "upload_too_large", "Request body exceeds the configured limit"
            )
        return error_response(
            request,
            exc.status_code,
            _HTTP_CODES.get(exc.status_code, "http_error"),
            str(exc.detail) if exc.status_code < 500 else "Service unavailable",
            headers=exc.headers,
        )

    @api.exception_handler(RequestValidationError)
    async def validation(request: Request, exc: RequestValidationError) -> JSONResponse:
        details = [
            {"field": ".".join(str(item) for item in error["loc"]), "type": error["type"]}
            for error in exc.errors()
        ]
        return error_response(
            request, 422, "validation_error", "Request validation failed", details=details
        )

    async def application_error(request: Request, exc: Exception) -> JSONResponse:
        status = error_status[type(exc)]
        return error_response(request, status, _HTTP_CODES[status], str(exc))

    error_status: dict[type[Exception], int] = {
        AudioProcessingError: 415,
        ConflictError: 409,
        NotFoundError: 404,
        QueueFullError: 429,
        UploadTooLarge: 413,
    }
    for kind in error_status:
        api.add_exception_handler(kind, application_error)


def error_response(
    request: Request,
    status: int,
    code: str,
    message: str,
    *,
    headers: Mapping[str, str] | None = None,
    details: list[dict[str, str]] | None = None,
) -> JSONResponse:
    """Render a public error without sending raw exceptions to callers."""
    error: dict[str, object] = {
        "code": code,
        "message": message,
        "request_id": request.state.request_id,
    }
    if details is not None:
        error["details"] = details
    return JSONResponse(
        {"error": error},
        status_code=status,
        headers={"Cache-Control": "no-store", **(headers or {})},
    )
