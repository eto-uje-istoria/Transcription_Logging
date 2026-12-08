"""Bound request bodies before large multipart uploads reach file storage."""

from uuid import uuid4

from starlette.datastructures import Headers
from starlette.formparsers import MultiPartException
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send


class BodyTooLarge(MultiPartException):
    """Allow Starlette's multipart parser to close any open temporary files."""


class RequestSizeLimit:
    """Enforce total transport bytes for uploads and bounded JSON bodies."""

    def __init__(self, app: ASGIApp, *, upload_bytes: int):
        """Set the upload budget plus a small envelope allowance for multipart fields."""
        self.app = app
        self.upload_bytes = upload_bytes + 64 * 1024

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """Reject oversized requests, including bodies without Content-Length."""
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        headers = Headers(scope=scope)
        path = scope["path"].rstrip("/")
        upload = scope["method"] == "POST" and path.endswith("/v1/meetings")
        limit = self.upload_bytes if upload else 16 * 1024 * 1024
        length = headers.get("content-length")
        if length and length.isdecimal() and (len(length) > 18 or int(length) > limit):
            identifier = str(uuid4())
            reply = JSONResponse(
                {
                    "error": {
                        "code": "upload_too_large",
                        "message": "Request body exceeds the configured limit",
                        "request_id": identifier,
                    },
                },
                status_code=413,
                headers={"X-Request-ID": identifier, "Cache-Control": "no-store"},
            )
            await reply(scope, receive, send)
            return

        used = 0

        async def limited_receive() -> Message:
            nonlocal used
            message = await receive()
            used += len(message.get("body", b""))
            if used > limit:
                raise BodyTooLarge("Request body exceeds the configured limit")
            return message

        await self.app(scope, limited_receive, send)
