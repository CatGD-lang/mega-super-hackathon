"""One-shot server-side VK menus; wire payloads never carry action or scope."""

from __future__ import annotations

import json
import re
import secrets
import time
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from typing import Literal

from app.db.vk_storage.scoped import ChatRef
from app.services.review import DEFAULT_REVIEW_TTL
from app.vk.transport.events import (
    CHAT_BASE,
    ButtonPress,
    ClientCapabilities,
    Event,
    IncomingMessage,
)

MENU_TTL = 300
_MAX_MENUS = 2048
_HANDLE = re.compile(r"[A-Za-z0-9_-]{22}\Z")
_NUMBER = re.compile(r"(?:[1-9]|10)\Z")
_REVIEW_ACTIONS = frozenset({"keep", "delete", "warn", "mute", "kick", "ban", "whitelist"})
_PORTAL_ACTIONS = frozenset({"create", "code", "code_org", "link_identity"})
_Mode = Literal["callback", "text", "number"]


def _positive(value: object, maximum: int = 2**63 - 1) -> bool:
    return type(value) is int and 0 < value <= maximum


def _actor(value: object) -> bool:
    return _positive(value, CHAT_BASE - 1)


def is_dm(event: Event, bot_id: int) -> bool:
    return (
        isinstance(event, (IncomingMessage, ButtonPress))
        and event.bot_id == bot_id
        and _actor(event.native_author_id)
        and event.native_peer_id == event.native_author_id
    )


@dataclass(frozen=True, slots=True)
class Choice:
    label: str
    action: str
    org_id: int | None = None  # only a portal organization picker uses this


@dataclass(frozen=True, slots=True)
class ReviewTarget:
    source: ChatRef
    org_id: int
    event_id: int


@dataclass(frozen=True, slots=True)
class ButtonSelection:
    choice: Choice
    menu_cmid: int
    review: ReviewTarget | None
    _event: IncomingMessage | ButtonPress = field(repr=False)
    _portal_taken: bool = field(default=False, init=False, repr=False, compare=False)
    _review_authority: object | None = field(default=None, init=False, repr=False, compare=False)
    _review_taken: bool = field(default=False, init=False, repr=False, compare=False)
    _review_menus: tuple[_Menu, ...] = field(default=(), init=False, repr=False, compare=False)

    def take_portal(self, event: Event) -> Choice | None:
        """Transfer a resolved portal choice once, only for the same normalized event."""
        if self.review is not None or event is not self._event or self._portal_taken:
            return None
        object.__setattr__(self, "_portal_taken", True)
        return self.choice


ReviewAuthorizer = Callable[[IncomingMessage | ButtonPress, ButtonSelection], Awaitable[bool]]


@dataclass(slots=True, repr=False)
class _Menu:
    actor_id: int
    peer_id: int
    mode: _Mode
    expires_at: float
    choices: tuple[Choice, ...]
    handles: tuple[str, ...]
    review: ReviewTarget | None
    cmid: int | None = None
    resolving: bool = False


@dataclass(frozen=True, slots=True)
class PreparedMenu:
    """Send the prompt with keyboard_json, then bind the confirmed VK message CMID."""

    mode: _Mode
    keyboard_json: str | None = field(repr=False)
    text_suffix: str
    _bind: Callable[[int], bool] = field(repr=False)

    def bind(self, cmid: int) -> bool:
        return self._bind(cmid)


class ButtonRegistry:
    """Per-runner registry: restart invalidates all issued handles.

    The review authorizer must check current authority in ``selection.review.source``,
    current org/routing, TTL and open state of the incident; the effect handler must
    still atomically transition the durable review before applying any effect.
    """

    def __init__(
        self, *, bot_id: int, authorize_review: ReviewAuthorizer | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if not _positive(bot_id):
            raise ValueError("Invalid VK bot ID")
        self._bot_id = bot_id
        self._authorize_review = authorize_review
        self._clock = clock
        self._menus: dict[tuple[int, int, ReviewTarget | None], _Menu] = {}
        self._inflight_reviews: set[ReviewTarget] = set()
        self._resolved_reviews: dict[ReviewTarget, float] = {}
        self._review_authority = object()

    def take_review(self, event: Event, selection: ButtonSelection) -> bool:
        if (selection._event is not event
                or selection._review_authority is not self._review_authority
                or selection._review_taken):
            return False
        object.__setattr__(selection, "_review_taken", True)
        return True

    def finish_review(self, selection: ButtonSelection, *, committed: bool) -> None:
        """Restore a presented choice if the fenced writer did not commit its decision."""
        review = selection.review
        if (review is None or not selection._review_taken
                or selection._review_authority is not self._review_authority):
            return
        object.__setattr__(selection, "_review_authority", None)
        menus = selection._review_menus
        object.__setattr__(selection, "_review_menus", ())
        if not committed and self._resolved_reviews.pop(review, None) is not None:
            now = self._clock()
            for menu in menus:
                if (menu.expires_at > now
                        and len(self._menus) + len(self._resolved_reviews) < _MAX_MENUS):
                    self._menus.setdefault((menu.actor_id, menu.peer_id, review), menu)

    def _prune(self) -> None:
        now = self._clock()
        self._menus = {key: menu for key, menu in self._menus.items() if menu.expires_at > now}
        self._resolved_reviews = {
            target: end for target, end in self._resolved_reviews.items() if end > now
        }

    def has_review(self, review: ReviewTarget) -> bool:
        self._prune()
        return review in self._resolved_reviews or any(
            menu.review == review and menu.cmid is not None for menu in self._menus.values()
        )

    def prepare(
        self, event: Event, choices: Sequence[Choice], *, review: ReviewTarget | None = None,
        actor_id: int | None = None, ttl: float | None = None, allow_callback: bool = True,
        capabilities: ClientCapabilities | None = None, shared_review: bool = False,
    ) -> PreparedMenu:
        """Prepare a prompt in event's peer, addressed to one identified human actor."""
        if shared_review:
            if review is None or actor_id is not None or event.native_peer_id <= CHAT_BASE:
                raise ValueError("Invalid shared review scope")
            actor_id = 0  # shared presentation; actor must pass the fresh source-role check
        else:
            actor_id = event.native_author_id if actor_id is None else actor_id
        peer_id = event.native_peer_id
        if (
            event.bot_id != self._bot_id or not (shared_review or _actor(actor_id))
            or not _positive(peer_id)
            or (peer_id <= CHAT_BASE and peer_id != actor_id)
        ):
            raise ValueError("Invalid VK menu scope")
        if review is None:
            if not is_dm(event, self._bot_id) or actor_id != event.native_author_id:
                raise ValueError("Portal menu requires a private message")
            maximum_ttl = MENU_TTL
        else:
            if (
                self._authorize_review is None
                or review.source.platform != "vk" or review.source.bot_id != self._bot_id
                or review.source.peer_kind != "conversation"
                or review.source.native_peer_id <= CHAT_BASE
                or not _positive(review.org_id) or not _positive(review.event_id)
            ):
                raise ValueError("Invalid review scope")
            maximum_ttl = DEFAULT_REVIEW_TTL
        ttl = maximum_ttl if ttl is None else ttl
        if not 0 < ttl <= maximum_ttl or not 1 <= len(choices) <= 10:
            raise ValueError("Invalid VK menu limits")

        choices = tuple(choices)
        for choice in choices:
            actions = _REVIEW_ACTIONS if review else _PORTAL_ACTIONS
            if (
                choice.action not in actions or not choice.label.strip() or len(choice.label) > 40
                or not choice.label.isprintable()
                or (not _positive(choice.org_id) if choice.action == "code_org"
                    else choice.org_id is not None)
            ):
                raise ValueError("Invalid VK menu option")

        capabilities = event.capabilities if capabilities is None else capabilities
        mode: _Mode = "number"
        if (
            allow_callback and capabilities.inline_keyboard
            and "callback" in capabilities.button_actions
        ):
            mode = "callback"
        elif not shared_review and capabilities.keyboard and "text" in capabilities.button_actions:
            mode = "text"
        handles = tuple(secrets.token_urlsafe(16) for _ in choices) if mode != "number" else ()
        key = (actor_id, peer_id, review)
        self._prune()
        if review in self._resolved_reviews:
            raise ValueError("VK review already selected")
        if key not in self._menus and len(self._menus) + len(self._resolved_reviews) >= _MAX_MENUS:
            raise ValueError("VK menu capacity exceeded")
        menu = _Menu(actor_id, peer_id, mode, self._clock() + ttl, choices, handles, review)
        self._menus[key] = menu

        def bind(cmid: int) -> bool:
            if (
                not _positive(cmid) or self._menus.get(key) is not menu
                or menu.cmid is not None or menu.expires_at <= self._clock()
                or (isinstance(event, IncomingMessage) and event.cmid and cmid <= event.cmid)
            ):
                return False
            menu.cmid = cmid
            return True

        if mode == "number":
            options = "\n".join(f"{i}. {choice.label}" for i, choice in enumerate(choices, 1))
            suffix = f"\n\nОтветьте на это сообщение номером:\n{options}"
            return PreparedMenu(mode, None, suffix, bind)
        buttons = [
            {"action": {"type": mode, "label": choice.label,
                        "payload": json.dumps({"h": handle}, separators=(",", ":"))},
             "color": "secondary"}
            for choice, handle in zip(choices, handles, strict=True)
        ]
        keyboard = json.dumps(
            {"inline": mode == "callback", "buttons": [buttons[i:i + 2]
                                                       for i in range(0, len(buttons), 2)],
             **({"one_time": True} if mode == "text" else {})},
            ensure_ascii=False, separators=(",", ":"),
        )
        return PreparedMenu(mode, keyboard, "", bind)

    async def resolve(self, event: Event) -> ButtonSelection | None:
        """Return an authorized, single-use intent; never ACK, commit or send a result."""
        if (
            not isinstance(event, (ButtonPress, IncomingMessage)) or event.bot_id != self._bot_id
            or not _actor(event.native_author_id) or not _positive(event.cmid)
        ):
            return None
        mode, value = self._input(event)
        if mode is None:
            return None
        self._prune()
        matches = []
        for key, menu in self._menus.items():
            if (
                menu.cmid is not None and not menu.resolving and menu.mode == mode
                and menu.actor_id in (0, event.native_author_id)
                and menu.peer_id == event.native_peer_id
                and (menu.review is None or menu.review not in self._inflight_reviews)
                and (choice := self._match(menu, event, value)) is not None
            ):
                matches.append((key, menu, choice))
        if len(matches) != 1:
            return None
        key, menu, choice = matches[0]
        selected = ButtonSelection(choice, menu.cmid, menu.review, event)
        if menu.review is None:
            del self._menus[key]
            return selected

        menu.resolving = True
        review = menu.review
        self._inflight_reviews.add(review)
        try:
            if self._authorize_review is None:
                return None
            if await self._authorize_review(event, selected) is not True:
                return None
            if self._menus.get(key) is not menu or menu.expires_at <= self._clock():
                return None
            # Collapse all presentation copies of this review within the runner.
            object.__setattr__(selected, "_review_menus",
                               tuple(m for m in self._menus.values() if m.review == review))
            self._menus = {key: m for key, m in self._menus.items() if m.review != review}
            self._resolved_reviews[review] = self._clock() + DEFAULT_REVIEW_TTL
            object.__setattr__(selected, "_review_authority", self._review_authority)
            return selected
        finally:
            self._inflight_reviews.discard(review)
            menu.resolving = False

    @staticmethod
    def _input(event: IncomingMessage | ButtonPress) -> tuple[_Mode | None, str]:
        payload = event.payload_json
        if payload is not None:
            if not isinstance(payload, str) or len(payload) > 255:
                return None, ""
            try:
                pairs = json.loads(payload, object_pairs_hook=list)
            except (ValueError, RecursionError):
                return None, ""
            if (
                not isinstance(pairs, list) or len(pairs) != 1 or not isinstance(pairs[0], tuple)
                or pairs[0][0] != "h" or not isinstance(pairs[0][1], str)
                or not _HANDLE.fullmatch(pairs[0][1])
            ):
                return None, ""
            return ("callback" if isinstance(event, ButtonPress) else "text"), pairs[0][1]
        if (
            isinstance(event, IncomingMessage) and not event.forwards and not event.media_refs
            and _NUMBER.fullmatch(value := event.text.strip())
        ):
            return "number", value
        return None, ""

    @staticmethod
    def _match(menu: _Menu, event: IncomingMessage | ButtonPress, value: str) -> Choice | None:
        if isinstance(event, ButtonPress):
            if event.cmid != menu.cmid:
                return None
        else:
            if event.cmid <= menu.cmid or event.forwards or event.media_refs:
                return None
            quote = event.reply
            if quote is not None and (
                quote.native_peer_id != menu.peer_id or quote.cmid != menu.cmid
                or quote.native_author_id != -event.bot_id
            ):
                return None
            if menu.mode == "number":
                index = int(value) - 1
                if quote is not None and index < len(menu.choices):
                    return menu.choices[index]
                return None
        if value not in menu.handles:
            return None
        choice = menu.choices[menu.handles.index(value)]
        if isinstance(event, IncomingMessage) and event.text != choice.label:
            return None
        return choice
