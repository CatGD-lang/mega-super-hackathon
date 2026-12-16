"""Safe exception contract; no provider bodies, request parameters or HTTP messages."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal


class VkError(Exception):
    """Base for VK transport errors."""


class VkTransientError(VkError):
    """Temporary failure; client retries may already be exhausted. Respect cooldowns."""


class VkFatalError(VkError):
    """Terminal for this request; do not retry unchanged."""


class VkUnknownOutcome(VkError):
    """Mutation may have taken effect. Reconcile before any retry."""


class VkApiError(VkError):
    """VK rejected the request or returned an uncertain API error (numeric `code`)."""

    def __init__(self, code: int) -> None:
        self.code = code
        super().__init__(f"VK API error {code}")


class VkTransientApiError(VkApiError, VkTransientError):
    """Temporary VK API failure."""


class VkFatalApiError(VkApiError, VkFatalError):
    """Terminal VK API failure (e.g. rights, CAPTCHA, or invalid arguments)."""


class VkAuthError(VkFatalApiError):
    """Token/configuration rejected; this token is blocked until process restart/rotation."""


class VkUnknownApiOutcome(VkApiError, VkUnknownOutcome):
    """Ambiguous API failure on a mutation, with the original numeric code."""


class VkHttpError(VkError):
    def __init__(self, status: int) -> None:
        self.status = status
        super().__init__(f"VK HTTP status {status}")


class VkTransientHttpError(VkHttpError, VkTransientError):
    pass


class VkFatalHttpError(VkHttpError, VkFatalError):
    pass


@dataclass(frozen=True)
class VkItemResult:
    """`target_id` is a peer on send, a CMID or global message ID on delete."""

    target_id: int
    outcome: Literal["applied", "rejected", "unknown"]
    code: int | None = None
    message_id: int | None = None
    conversation_message_id: int | None = None


class VkBatchError(VkError):
    """Inspect `items` individually. Never replay the whole batch after this error."""

    def __init__(self, items: tuple[VkItemResult, ...]) -> None:
        self.items = items
        super().__init__("VK batch not fully confirmed")
