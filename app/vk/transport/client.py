"""VK API methods only; the Bots Long Poll HTTP stream is a separate transport."""

from __future__ import annotations

import asyncio
import json
import math
import random
from collections.abc import Mapping, Sequence
from time import monotonic
from typing import TypeAlias

import aiohttp

from .errors import (
    VkApiError,
    VkAuthError,
    VkBatchError,
    VkError,
    VkFatalApiError,
    VkFatalError,
    VkFatalHttpError,
    VkItemResult,
    VkTransientApiError,
    VkTransientError,
    VkTransientHttpError,
    VkUnknownApiOutcome,
    VkUnknownOutcome,
)
from .limiter import VkPriority, limiter_for_token

API_VERSION = "5.199"
_API_URL = "https://api.vk.ru/method/"
_MAX_RESPONSE_BYTES = 4 * 1024 * 1024
_READ_METHODS = frozenset({
    "groups.getLongPollServer", "groups.getLongPollSettings",
    "messages.getConversationMembers", "messages.getConversationsById",
    "messages.getByConversationMessageId", "messages.getHistory",
    "messages.isMessagesFromGroupAllowed", "users.get", "utils.resolveScreenName",
})
_PRIORITIES = {
    "messages.sendMessageEventAnswer": VkPriority.ACK,
    "messages.delete": VkPriority.SANCTION,
    "messages.removeChatUser": VkPriority.SANCTION,
    "messages.pin": VkPriority.SANCTION,
    "messages.unpin": VkPriority.SANCTION,
    "users.get": VkPriority.BACKGROUND,
    "utils.resolveScreenName": VkPriority.BACKGROUND,
    "docs.getMessagesUploadServer": VkPriority.BACKGROUND,
    "docs.save": VkPriority.BACKGROUND,
}
_API_METHODS = _READ_METHODS | _PRIORITIES.keys() | {"messages.send", "messages.edit"}
_ACK_METHODS = {
    "messages.edit", "messages.removeChatUser", "messages.sendMessageEventAnswer", "messages.unpin",
}

JsonValue: TypeAlias = "None | bool | int | float | str | list[JsonValue] | dict[str, JsonValue]"
_Scalar: TypeAlias = str | int | float | bool
VkParam: TypeAlias = _Scalar | Sequence[_Scalar] | Mapping[str, JsonValue] | None


def _wire(value: VkParam) -> str:
    if isinstance(value, bool):
        return str(int(value))
    if isinstance(value, (str, int, float)):
        return str(value)
    if isinstance(value, Mapping):
        return json.dumps(dict(value), ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    if isinstance(value, Sequence) and not isinstance(value, (bytes, bytearray)):
        if all(isinstance(item, (str, int, float, bool)) for item in value):
            return ",".join(_wire(item) for item in value)
    raise TypeError("Invalid VK form value")


def _form(params: Mapping[str, VkParam]) -> dict[str, str]:
    if any(key.lower() == "access_token" for key in params):
        raise VkFatalError("VK access token must not be a method parameter")
    try:
        return {key: _wire(value) for key, value in params.items() if value is not None} | {
            "v": API_VERSION,
        }
    except (TypeError, ValueError, RecursionError):
        pass
    raise VkFatalError("Invalid VK form value")


def _id_list(value: str) -> tuple[int, ...]:
    try:
        ids = tuple(int(part) for part in value.split(","))
        if 0 not in ids and len(set(ids)) == len(ids):
            return ids
    except ValueError:
        pass
    raise VkFatalError("Invalid or duplicate VK target IDs")


def _single_id(value: str) -> int:
    ids = _id_list(value)
    if len(ids) != 1:
        raise VkFatalError("Expected a single VK ID")
    return ids[0]


def _targets(method: str, form: Mapping[str, str]) -> tuple[str | None, tuple[int, ...]]:
    if method == "messages.send":
        random_id = _single_id(form.get("random_id", "0"))
        if not -2**31 <= random_id < 2**31:
            raise VkFatalError("VK send requires a nonzero signed int32 random_id")
        if "peer_ids" in form and "peer_id" not in form:
            return "peer_id", _id_list(form["peer_ids"])
        if "peer_id" in form and "peer_ids" not in form:
            return None, (_single_id(form["peer_id"]),)
        raise VkFatalError("VK send requires exactly one peer_id or peer_ids parameter")
    if method == "messages.delete":
        if "cmids" in form and "message_ids" not in form:
            _single_id(form.get("peer_id", "0"))
            return "conversation_message_id", _id_list(form["cmids"])
        if "message_ids" in form and "cmids" not in form:
            return "message_id", _id_list(form["message_ids"])
        raise VkFatalError("VK delete requires either cmids or message_ids")
    return None, ()


def _int(value: object, minimum: int = 0) -> int | None:
    return value if type(value) is int and value >= minimum else None


def _check_items(
    method: str,
    response: JsonValue,
    target_field: str,
    targets: tuple[int, ...],
    peer_id: str | None,
) -> None:
    indexed: dict[int, VkItemResult] = {}
    unexpected = False
    if not isinstance(response, list):
        raise VkUnknownOutcome("Invalid VK batch response")
    is_send = method == "messages.send"
    expected = set(targets)
    for row in response:
        if not isinstance(row, dict):
            unexpected = True
            continue
        target = row.get(target_field)
        if type(target) is not int or target not in expected:
            unexpected = True
            continue
        if target in indexed or (
            not is_send and peer_id is not None and "peer_id" in row
            and (type(row["peer_id"]) is not int or row["peer_id"] != int(peer_id))
        ):
            indexed[target] = VkItemResult(target, "unknown")
            continue
        if "error" in row:
            error = row["error"]
            code = _int(error.get("code"), 1) if isinstance(error, dict) else None
            outcome = "unknown" if code in {None, 1, 10} else "rejected"
            indexed[target] = VkItemResult(target, outcome, code)
            continue
        mid = _int(row.get("message_id"))
        cmid = _int(row.get("conversation_message_id"))
        confirmed = cmid is not None and cmid > 0 if is_send else _int(row.get("response")) == 1
        indexed[target] = (
            VkItemResult(target, "applied", message_id=mid, conversation_message_id=cmid)
            if confirmed else VkItemResult(target, "unknown")
        )
    items = tuple(indexed.get(target, VkItemResult(target, "unknown")) for target in targets)
    if unexpected or any(item.outcome != "applied" for item in items):
        raise VkBatchError(items)


class VkClient:
    """Use a caller-owned aiohttp session on the single VK process event loop."""

    def __init__(
        self,
        session: aiohttp.ClientSession,
        token: str,
        *,
        timeout: float = 10.0,
        max_attempts: int = 3,
    ) -> None:
        if not token or not token.isascii() or any(not 33 <= ord(c) <= 126 for c in token):
            raise VkFatalError("Invalid VK token configuration")
        if not math.isfinite(timeout) or timeout <= 0 or not 1 <= max_attempts <= 5:
            raise ValueError("Invalid VK request budgets")
        self._session = session
        self._token = token
        self._limiter = limiter_for_token(token)
        self._timeout = timeout
        self._max_attempts = max_attempts

    @property
    def auth_code(self) -> int | None:
        return self._limiter.auth_code

    def _api_error(self, code: int, method: str, backoff: float) -> VkApiError:
        if code in {5, 27}:
            self._limiter.auth_code = self._limiter.auth_code or code
            return VkAuthError(code)
        if code == 6:
            self._limiter.pause(backoff)
        elif code == 9:
            self._limiter.pause(15 + backoff)
        elif code == 29:
            self._limiter.defer_method(method, 60 + backoff)
        elif code == 984:
            self._limiter.defer_method(method, 15 + backoff)
        if code in {6, 9, 29, 984}:
            return VkTransientApiError(code)
        if code in {1, 10}:
            return (
                VkTransientApiError(code) if method in _READ_METHODS else VkUnknownApiOutcome(code)
            )
        return VkFatalApiError(code)

    async def call(self, method: str, params: Mapping[str, VkParam]) -> JsonValue:
        """Return the unwrapped VK response; inputs are frozen before retrying.

        `VkTransientError` means temporary failure; `VkFatalError` means do not retry
        unchanged (`VkAuthError`: stop VK until rotation/restart). `VkUnknownOutcome`
        requires reconciliation, and `VkBatchError.items` must be handled individually.
        A send is retried only after explicit rejection: the transport cannot prove
        that an ambiguous send is still among the last 100 messages of the dialog.
        Callers own intent `random_id` allocation, persistence and reconciliation.
        """
        if self.auth_code is not None:
            raise VkAuthError(self.auth_code)
        if method not in _API_METHODS:
            raise VkFatalError("Unsupported VK API method")
        form = _form(params)
        target_field, targets = _targets(method, form)
        deadline = monotonic() + self._timeout
        priority = _PRIORITIES.get(method, VkPriority.NORMAL)
        for attempt in range(self._max_attempts):
            await self._acquire(method, priority, deadline)
            backoff = min(2.0, 0.2 * 2**attempt) * random.uniform(0.75, 1.25)
            try:
                response = await self._request(method, form, deadline, backoff)
            except VkTransientError as error:
                if (
                    attempt + 1 == self._max_attempts
                    or deadline - monotonic() <= backoff
                    or isinstance(error, VkApiError) and error.code in {9, 29, 984}
                ):
                    raise
                await asyncio.sleep(backoff)
                continue
            if target_field is not None:
                try:
                    _check_items(method, response, target_field, targets, form.get("peer_id"))
                except VkBatchError as error:
                    for code in {item.code for item in error.items if item.code is not None}:
                        self._api_error(code, method, backoff)
                    raise
            elif method == "messages.send" and _int(response, 1) is None:
                raise VkUnknownOutcome("Invalid VK send response")
            elif method in _ACK_METHODS and _int(response) != 1:
                raise VkUnknownOutcome("VK did not confirm the mutation")
            elif method == "messages.pin" and not (isinstance(response, dict) and response):
                raise VkUnknownOutcome("Invalid VK pin response")
            return response
        raise AssertionError("Invalid VK attempt budget")

    async def _acquire(self, method: str, priority: VkPriority, deadline: float) -> None:
        def check() -> None:
            if self.auth_code is not None:
                raise VkAuthError(self.auth_code)
            if self._limiter.method_deferred(method):
                raise VkTransientError("VK method is cooling down")

        check()
        try:
            await asyncio.wait_for(self._limiter.acquire(priority), deadline - monotonic())
        except asyncio.TimeoutError:
            pass
        else:
            check()
            if monotonic() < deadline:
                return
        raise VkTransientError("VK dispatch deadline expired")

    async def _request(
        self, method: str, form: dict[str, str], deadline: float, backoff: float
    ) -> JsonValue:
        remaining = deadline - monotonic()
        if remaining <= 0:
            raise VkTransientError("VK dispatch deadline expired")
        try:
            async with self._session.post(
                _API_URL + method,
                data=form,
                headers={"Authorization": f"Bearer {self._token}"},
                timeout=aiohttp.ClientTimeout(total=min(remaining, 4.0)),
                allow_redirects=False,
                raise_for_status=False,
                ssl=True,
            ) as reply:
                status = reply.status
                if status == 429:
                    retry_after = reply.headers.get("Retry-After", "")
                    delay = backoff
                    if len(retry_after) <= 9 and retry_after.isascii() and retry_after.isdigit():
                        delay = max(delay, int(retry_after))
                    self._limiter.pause(delay)
                    raise VkTransientHttpError(status)
                if status == 408 or 500 <= status <= 599:
                    if method in _READ_METHODS:
                        raise VkTransientHttpError(status)
                    raise VkUnknownOutcome(f"VK mutation received HTTP status {status}")
                if status != 200:
                    raise VkFatalHttpError(status)
                body = bytearray()
                async for chunk in reply.content.iter_chunked(64 * 1024):
                    body.extend(chunk)
                    if len(body) > _MAX_RESPONSE_BYTES:
                        break
                else:
                    payload = json.loads(body)
                    if isinstance(payload, dict):
                        if "error" in payload and "response" not in payload:
                            error = payload["error"]
                            code = _int(error.get("error_code"), 1) if isinstance(
                                error, dict
                            ) else None
                            if code is not None:
                                raise self._api_error(code, method, backoff)
                        elif "response" in payload and "error" not in payload:
                            return payload["response"]
        except aiohttp.ClientSSLError:
            failure = VkFatalError("VK HTTPS verification failed")
        except (aiohttp.ClientError, asyncio.TimeoutError):
            failure = (
                VkTransientError("VK network failure") if method in _READ_METHODS
                else VkUnknownOutcome("VK mutation result lost in transit")
            )
        except (ValueError, RecursionError):
            failure = self._invalid_response(method)
        else:
            failure = self._invalid_response(method)
        raise failure

    @staticmethod
    def _invalid_response(method: str) -> VkError:
        if method in _READ_METHODS:
            return VkFatalError("Invalid VK API response")
        return VkUnknownOutcome("Invalid VK mutation response")
