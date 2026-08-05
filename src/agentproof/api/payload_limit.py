"""ASGI request-body limit enforced before JSON or form parsing."""

from __future__ import annotations

from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from agentproof.api.security import SECURE_ERROR_HEADERS


class RequestBodyTooLarge(RuntimeError):
    """The streamed body crossed the configured byte boundary."""


class RequestBodyLimitMiddleware:
    """Reject declared and chunked oversized requests without echoing content.

    Pydantic length constraints run only after Starlette has materialized a
    request body. This middleware bounds memory before parsing and also counts
    actual chunks so a false or absent ``Content-Length`` cannot bypass it.
    """

    def __init__(self, app: ASGIApp, *, max_bytes: int) -> None:
        if max_bytes < 1:
            raise ValueError("max_bytes must be positive")
        self.app = app
        self.max_bytes = max_bytes

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        content_lengths = [
            value
            for name, value in scope.get("headers", [])
            if name.lower() == b"content-length"
        ]
        if len(content_lengths) > 1:
            await self._reject(scope, receive, send, status_code=400)
            return
        if content_lengths:
            try:
                declared = int(content_lengths[0].decode("ascii"))
                if declared < 0:
                    raise ValueError
            except (UnicodeDecodeError, ValueError):
                await self._reject(scope, receive, send, status_code=400)
                return
            if declared > self.max_bytes:
                await self._reject(scope, receive, send, status_code=413)
                return

        received = 0
        response_started = False

        async def limited_receive() -> Message:
            nonlocal received
            message = await receive()
            if message["type"] == "http.request":
                received += len(message.get("body", b""))
                if received > self.max_bytes:
                    raise RequestBodyTooLarge
            return message

        async def observed_send(message: Message) -> None:
            nonlocal response_started
            if message["type"] == "http.response.start":
                response_started = True
            await send(message)

        try:
            await self.app(scope, limited_receive, observed_send)
        except RequestBodyTooLarge:
            if response_started:
                raise
            await self._reject(scope, receive, send, status_code=413)

    @staticmethod
    async def _reject(
        scope: Scope,
        receive: Receive,
        send: Send,
        *,
        status_code: int,
    ) -> None:
        detail = "request body too large" if status_code == 413 else "invalid request body"
        response = JSONResponse(
            status_code=status_code,
            content={"detail": detail},
            headers=SECURE_ERROR_HEADERS,
        )
        await response(scope, receive, send)


__all__ = ["RequestBodyLimitMiddleware", "RequestBodyTooLarge"]
