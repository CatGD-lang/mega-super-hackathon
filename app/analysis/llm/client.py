"""HTTP-клиент OpenAI-совместимого агрегатора на `httpx.AsyncClient`.

Запрос идёт в `POST {base_url}/chat/completions`. Один ретрай на 5xx и
таймаут; если таймаут повторился, `httpx.TimeoutException` пробрасывается
наверх как есть (роутер превратит его в `degraded`). JSON-режим
(`response_format={"type":"json_object"}`) включается по умолчанию, а при
ответе 400 запрос повторяется без него — часть агрегаторов его не понимает.

`transport` инъектируется в тестах (`httpx.MockTransport`), живая сеть не
нужна.
"""

from __future__ import annotations

from typing import Any

import httpx

COMPLETIONS_PATH = "/chat/completions"
_RETRY_STATUS = 500


class OpenAIChatClient:
    """Минимальный клиент: один метод `complete` и `aclose`."""

    def __init__(
        self,
        base_url: str,
        api_key: str = "",
        *,
        transport: httpx.AsyncBaseTransport | None = None,
        client: httpx.AsyncClient | None = None,
        default_timeout: float = 8.0,
    ) -> None:
        self.base_url = (base_url or "").rstrip("/")
        self.api_key = api_key or ""
        self._owns_client = client is None
        self._client = client or httpx.AsyncClient(transport=transport, timeout=default_timeout)

    def _url(self) -> str:
        return f"{self.base_url}{COMPLETIONS_PATH}"

    def _headers(self) -> dict[str, str]:
        headers = {"Content-Type": "application/json"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        return headers

    @staticmethod
    def _payload(
        messages: list[dict[str, str]],
        model: str,
        max_tokens: int,
        *,
        json_mode: bool,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "model": model,
            "messages": messages,
            "max_tokens": max_tokens,
        }
        if json_mode:
            payload["response_format"] = {"type": "json_object"}
        return payload

    async def _send(self, payload: dict[str, Any], timeout: float) -> httpx.Response:
        """POST с одним ретраем на 5xx; таймаут ретраится и затем пробрасывается."""
        last_timeout: httpx.TimeoutException | None = None
        for attempt in range(2):
            try:
                response = await self._client.post(
                    self._url(),
                    json=payload,
                    headers=self._headers(),
                    timeout=timeout,
                )
            except httpx.TimeoutException as exc:
                last_timeout = exc
                if attempt == 0:
                    continue
                raise
            if response.status_code >= _RETRY_STATUS and attempt == 0:
                continue
            return response
        # Теоретически недостижимо: цикл всегда возвращает или бросает.
        assert last_timeout is not None
        raise last_timeout

    async def complete(
        self,
        messages: list[dict[str, str]],
        *,
        model: str,
        max_tokens: int,
        timeout: float,
    ) -> str:
        """Вернуть `choices[0].message.content`; JSON-режим с fallback на 400."""
        payload = self._payload(messages, model, max_tokens, json_mode=True)
        response = await self._send(payload, timeout)
        if response.status_code == 400:
            payload = self._payload(messages, model, max_tokens, json_mode=False)
            response = await self._send(payload, timeout)
        response.raise_for_status()
        return self._extract(response)

    @staticmethod
    def _extract(response: httpx.Response) -> str:
        try:
            data = response.json()
            content = data["choices"][0]["message"]["content"]
        except (ValueError, KeyError, IndexError, TypeError) as exc:
            raise ValueError("llm: неожиданный формат ответа агрегатора") from exc
        if not isinstance(content, str):
            raise ValueError("llm: content ответа не строка")
        return content

    async def aclose(self) -> None:
        """Закрыть внутренний `AsyncClient`."""
        await self._client.aclose()
