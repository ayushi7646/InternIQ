import json
import re
import time
import uuid

from starlette.types import ASGIApp, Message, Receive, Scope, Send

from core.logging import get_logger, request_id_var

log = get_logger("http")
_VALID_RID = re.compile(r"^[A-Za-z0-9._-]{1,64}$")


class RequestContextMiddleware:
    """Pure ASGI middleware (not BaseHTTPMiddleware, which breaks streaming responses):
    assigns a request id, rejects oversized bodies by Content-Length, logs one access line."""

    def __init__(self, app: ASGIApp, max_request_bytes: int) -> None:
        self.app = app
        self.max_request_bytes = max_request_bytes

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        headers = {k.decode().lower(): v.decode() for k, v in scope["headers"]}
        incoming = headers.get("x-request-id", "")
        rid = incoming if _VALID_RID.match(incoming) else uuid.uuid4().hex
        token = request_id_var.set(rid)
        start = time.perf_counter()
        status = 500

        async def send_wrapper(message: Message) -> None:
            nonlocal status
            if message["type"] == "http.response.start":
                status = message["status"]
                message.setdefault("headers", []).append((b"x-request-id", rid.encode()))
            await send(message)

        try:
            length = headers.get("content-length")
            if length and length.isdigit() and int(length) > self.max_request_bytes:
                status = 413
                body = json.dumps({"error": {"code": "payload_too_large", "message": "Request body too large",
                                             "request_id": rid}}).encode()
                await send({"type": "http.response.start", "status": 413,
                            "headers": [(b"content-type", b"application/json"), (b"x-request-id", rid.encode())]})
                await send({"type": "http.response.body", "body": body})
                return
            await self.app(scope, receive, send_wrapper)
        finally:
            log.info("http_request", method=scope["method"], path=scope["path"], status=status,
                     duration_ms=round((time.perf_counter() - start) * 1000, 1))
            request_id_var.reset(token)
