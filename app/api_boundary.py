"""쿠키를 사용하는 JSON API의 출처, 입력 크기, 응답과 로그를 검사한다."""

import logging

from fastapi import HTTPException
from starlette.datastructures import Headers, MutableHeaders
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.response import fail

logger = logging.getLogger(__name__)

MAX_REQUEST_BYTES = 4 * 1024 * 1024
TOO_LARGE = "요청 본문은 4 MiB 이하로 보내 주세요."
WRITE_METHODS = {"POST", "PUT", "PATCH", "DELETE"}


class ApiBoundary:
    def __init__(self, app: ASGIApp, origins: list[str]):
        self.app = app
        self.origins = frozenset(origins)

    def _origin_allowed(self, scope: Scope, headers: Headers) -> bool:
        origins = headers.getlist("origin")
        # 명시적인 교차 사이트 요청이 아닌 CLI와 서버 간 호출에는 Origin이 없을 수 있다.
        if not origins:
            return headers.get("sec-fetch-site") != "cross-site"
        if len(origins) != 1:
            return False
        origin = origins[0]
        if origin and origin != "null" and origin in self.origins:
            return True
        # Swagger가 현재 서버 주소로 보내는 같은 출처 요청도 유지한다.
        return (
            headers.get("sec-fetch-site") == "same-origin"
            and origin == f"{scope['scheme']}://{headers.get('host', '')}"
        )

    async def __call__(self, scope: Scope, receive: Receive, send: Send):
        if scope["type"] != "http" or not scope["path"].startswith("/api/"):
            return await self.app(scope, receive, send)

        started = False

        async def protected_send(message: Message):
            nonlocal started
            if message["type"] == "http.response.start":
                started = True
                headers = MutableHeaders(scope=message)
                headers["Cache-Control"] = "private, no-store"
                headers["X-Content-Type-Options"] = "nosniff"
                headers["X-Frame-Options"] = "DENY"
                headers["Referrer-Policy"] = "no-referrer"
            await send(message)

        if scope["method"] in WRITE_METHODS:
            headers = Headers(scope=scope)
            if not self._origin_allowed(scope, headers):
                return await fail("허용되지 않은 출처의 요청입니다.", 403)(scope, receive, protected_send)
            length = headers.get("content-length")
            if length is not None:
                if not length.isdecimal() or len(length) > 20 or len(headers.getlist("content-length")) != 1:
                    return await fail("본문 크기 정보가 올바르지 않습니다.")(scope, receive, protected_send)
                if int(length) > MAX_REQUEST_BYTES:
                    return await fail(TOO_LARGE, 413)(scope, receive, protected_send)

        received = 0

        async def bounded_receive() -> Message:
            nonlocal received
            message = await receive()
            if message["type"] == "http.request":
                received += len(message.get("body", b""))
                if received > MAX_REQUEST_BYTES:
                    raise HTTPException(status_code=413, detail=TOO_LARGE)
            return message

        try:
            await self.app(scope, bounded_receive, protected_send)
        except Exception as error:
            # 경로 템플릿과 오류 종류만 기록한다. OAuth 쿼리, 요청 본문, 예외 원문은 제외한다.
            route = getattr(scope.get("route"), "path", "/api")
            logger.error("API 처리 실패 (route=%s, type=%s)", route, type(error).__name__)
            if not started:
                await fail("요청 처리 중 오류가 발생했습니다.", 500)(scope, receive, protected_send)
