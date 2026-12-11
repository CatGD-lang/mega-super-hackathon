"""Middleware ETag: слабый ``W/"<sha1>"`` для GET 200 с телом.

* Считает ``sha1`` тела, ставит заголовок ``ETag`` на успешный ответ.
* Если ``If-None-Match`` совпал (weak-сравнение) — отдаёт ``304 Not Modified``
  без тела.
* Пропускает не-GET, не-200 и потоковые ответы (SSE ``text/event-stream``,
  а также ответы из нескольких chunks) — их тело не буферизуется.
* Заголовок ``ETag`` на 200 выставляется всегда, чтобы клиент мог кэшировать.
"""

from __future__ import annotations

import hashlib

from starlette.datastructures import Headers, MutableHeaders
from starlette.types import ASGIApp, Message, Receive, Scope, Send

__all__ = ["ETagMiddleware"]


def _strip_weak(etag: str) -> str:
    """Убрать префикс слабого валидатора ``W/`` для сравнения."""
    value = etag.strip()
    return value[2:] if value.startswith("W/") else value


def _etag_matches(if_none_match: str, etag: str) -> bool:
    """Совпал ли ``If-None-Match`` с нашим ``etag`` (weak-сравнение)."""
    target = _strip_weak(etag)
    for token in if_none_match.split(","):
        candidate = token.strip()
        if not candidate:
            continue
        if candidate == "*" or _strip_weak(candidate) == target:
            return True
    return False


class ETagMiddleware:
    """Добавлять ``ETag`` и отвечать ``304`` при совпадении ``If-None-Match``."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or scope["method"] != "GET":
            await self.app(scope, receive, send)
            return

        response_start: Message | None = None
        body_messages: list[Message] = []

        async def capture(message: Message) -> None:
            nonlocal response_start
            if message["type"] == "http.response.start":
                response_start = message
                return
            if message["type"] == "http.response.body":
                body_messages.append(message)
                return
            await send(message)

        await self.app(scope, receive, capture)

        if response_start is None:
            return

        headers = Headers(raw=response_start["headers"])
        content_type = headers.get("content-type", "")
        streaming = any(bool(msg.get("more_body")) for msg in body_messages)
        streaming = streaming or len(body_messages) > 1
        eligible = (
            response_start["status"] == 200
            and not streaming
            and not content_type.startswith("text/event-stream")
        )

        if not eligible:
            await send(response_start)
            for message in body_messages:
                await send(message)
            return

        body = b"".join(message.get("body", b"") for message in body_messages)
        etag = f'W/"{hashlib.sha1(body).hexdigest()}"'

        out_headers = MutableHeaders(scope=response_start)
        out_headers["ETag"] = etag

        if_none_match = Headers(scope=scope).get("if-none-match")
        if if_none_match and _etag_matches(if_none_match, etag):
            response_start["status"] = 304
            # У 304 не должно быть тела и описания его длины.
            if "content-length" in out_headers:
                del out_headers["content-length"]
            await send(response_start)
            await send({"type": "http.response.body", "body": b"", "more_body": False})
            return

        await send(response_start)
        for message in body_messages:
            await send(message)
