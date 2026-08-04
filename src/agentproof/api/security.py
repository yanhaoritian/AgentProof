from __future__ import annotations

from fastapi import Request, status
from fastapi.exceptions import RequestValidationError
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send


SECURE_ERROR_HEADERS = {
    "Cache-Control": "no-store",
    "Pragma": "no-cache",
    "Referrer-Policy": "no-referrer",
    "X-Content-Type-Options": "nosniff",
}


async def redacted_validation_error_handler(
    _request: Request,
    _exc: RequestValidationError,
) -> JSONResponse:
    """Return no user-controlled validation input, including Secret-like values."""

    return JSONResponse(
        status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
        content={"detail": "request validation failed"},
        headers=SECURE_ERROR_HEADERS,
    )


class ShareCapabilityAccessLogMiddleware:
    """Hide report capability tokens before an ASGI server writes its access log.

    Uvicorn writes the access line while handling ``http.response.start`` and
    reads the mutable ASGI scope at that point. Routing still sees the original
    path; only the scope observed during the outer send call is redacted.
    """

    _PREFIX = "/share/reports/"
    _REDACTED_PATH = "/share/reports/[REDACTED]"

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or not scope.get("path", "").startswith(self._PREFIX):
            await self.app(scope, receive, send)
            return

        async def redacting_send(message: Message) -> None:
            if message["type"] != "http.response.start":
                await send(message)
                return
            original_path = scope.get("path")
            original_raw_path = scope.get("raw_path")
            original_query = scope.get("query_string")
            scope["path"] = self._REDACTED_PATH
            scope["raw_path"] = self._REDACTED_PATH.encode("ascii")
            scope["query_string"] = b""
            try:
                await send(message)
            finally:
                scope["path"] = original_path
                if original_raw_path is None:
                    scope.pop("raw_path", None)
                else:
                    scope["raw_path"] = original_raw_path
                if original_query is None:
                    scope.pop("query_string", None)
                else:
                    scope["query_string"] = original_query

        await self.app(scope, receive, redacting_send)


__all__ = [
    "SECURE_ERROR_HEADERS",
    "ShareCapabilityAccessLogMiddleware",
    "redacted_validation_error_handler",
]
