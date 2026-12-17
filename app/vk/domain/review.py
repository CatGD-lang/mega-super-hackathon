"""VK review menus: presentation in a scoped log is not source authority."""

from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import replace
from html import escape

from app.commands import Access
from app.db.contract.models import Chat
from app.db.vk_storage.ingress import InboxClaim
from app.db.vk_storage.moderation import _chat, active_warning_count
from app.db.vk_storage.review import (
    NATIVE_CHOICES,
    REVIEW_CHOICES,
    ReviewEffect,
    ReviewRecords,
    ReviewSubject,
)
from app.db.vk_storage.scoped import ChatRef, MessageRef, ScopedStore, UserRef
from app.services.cooldown import Cooldown
from app.services.strikes import StrikePolicy, render_template
from app.texts import ru
from app.texts.labels import reason_label
from app.vk.domain.buttons import ButtonRegistry, ButtonSelection, Choice, ReviewTarget
from app.vk.domain.delivery import MenuReply, ReviewNotice
from app.vk.domain.effects import SanctionExecutor, SanctionIntent
from app.vk.domain.membership import Directory, Guard, is_human
from app.vk.domain.presentation import template
from app.vk.domain.strike_effects import apply_limit, limit_reply
from app.vk.transport.events import CHAT_BASE, ButtonPress, IncomingMessage

_KEEP = Choice("Оставить", "keep")
_WARN = Choice("Предупредить без удаления", "warn")
_WHITELIST = Choice("В белый список", "whitelist")
_MUTE = Choice("Локальный мут", "mute")
_NATIVE = (Choice("Удалить", "delete"), Choice("Исключить", "kick"))
_BAN = Choice("Исключить и записать локальный бан", "ban")
_HELP = (
    "Если вам сейчас тяжело, можно обратиться к близкому человеку или в местную службу "
    "психологической поддержки. Не обязательно справляться в одиночку."
)


class Reviews:
    def __init__(
        self, store: ScopedStore, directory: Directory, records: ReviewRecords,
        *, peers: frozenset[int], linked_peers: bool = False, executor: SanctionExecutor | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._store = store
        self._directory = directory
        self._records = records
        self._peers = peers
        self._linked_peers = linked_peers
        self._executor = executor
        self._notices = Cooldown(30, clock=clock)
        self.buttons = ButtonRegistry(bot_id=store.bot_id, authorize_review=self.authorize)

    async def _allows(self, chat: ChatRef) -> bool:
        return chat.native_peer_id in self._peers or (
            self._linked_peers and await self._store.resolve_feed_chat(chat.native_peer_id) == chat
        )

    def _intent(
        self, review: ReviewTarget, subject: ReviewSubject, action: str,
        actor: int, *, ban_until: int | None = None,
    ) -> SanctionIntent | None:
        if self._executor is None or not is_human(subject.author) or not is_human(actor):
            return None
        original = None
        if action == "delete":
            if type(subject.cmid) is not int or not 0 < subject.cmid < 2**63:
                return None
            original = MessageRef(review.source, subject.cmid)
        intent = SanctionIntent(
            f"review:{review.event_id}", review.source, review.org_id,
            UserRef("vk", subject.author), actor=UserRef("vk", actor), message=original,
            audit=(review.event_id, f"review_{action}"), ban_until=ban_until,
        )
        return intent if self._executor.supports(intent) else None

    async def notice(
        self, event: IncomingMessage, source: ChatRef, event_id: int,
        *, recover: bool = False, automatic: bool = False,
    ) -> ReviewNotice | None:
        settings = await self._store.get_chat(source)
        if settings is None or settings.org_id is None or not await self._allows(source):
            return None
        destination = (source if settings.log_channel_id is None
                       else await self._store.resolve_log_chat(source))
        if destination is None or not await self._allows(destination):
            return None
        target = ReviewTarget(source, settings.org_id, event_id)
        if recover and await self._directory.access(event, source) < Access.MODERATOR:
            return None

        async def current_subject() -> ReviewSubject | None:
            return await self._records.open_subject(
                source, destination, target.org_id, event_id,
            )

        subject = await current_subject()
        if subject is None or recover and self.buttons.has_review(target):
            return None
        if automatic and not self._notices.allow((source, target.org_id, subject.author, "review")):
            return None

        async def open_review() -> bool:
            return await current_subject() == subject and (
                not recover or await self._directory.access(event, source) >= Access.MODERATOR
            )

        same_peer = destination == source
        display = event if same_peer else replace(
            event, native_peer_id=destination.native_peer_id, cmid=None,
        )
        choices = (_KEEP,)
        if 0 < subject.author < CHAT_BASE:
            choices += (_WARN, _WHITELIST)
            if self._executor is not None:
                choices += tuple(choice for choice in _NATIVE if self._executor.supports_action(
                    source, deletes=choice.action == "delete", org_id=target.org_id,
                ) and (choice.action != "delete" or subject.cmid is not None))
                if self._executor.supports_mute(source, target.org_id):
                    choices += (_MUTE,)
                if self._executor.supports_ban(source, target.org_id):
                    choices += (_BAN,)
        try:
            menu = self.buttons.prepare(
                display, choices, review=target, shared_review=True, allow_callback=same_peer,
            )
        except ValueError:
            return None  # Bounded menu registry; the durable review is still open.
        # The shared layout only receives stored metadata, never the private excerpt
        # or the reporter's reason or identity.
        text = template(render_template(
            ru.REVIEW_NOTIFY, author=f"VK ID {subject.author}", chat_id=source.native_peer_id,
            message_id=subject.cmid if subject.cmid is not None else "неизвестно",
            score=subject.score, rules=escape(reason_label(subject.rule_id)),
        ))
        text += f"\n\nЗапись № {event_id} · /case {event_id}"
        return ReviewNotice(destination.native_peer_id, event_id, MenuReply(
            text + menu.text_suffix, menu.bind, menu.keyboard_json, open_review,
        ), recovery=recover)

    async def help_notice(
        self, event: IncomingMessage, source: ChatRef, event_id: int,
    ) -> ReviewNotice | None:
        if (not is_human(event.native_author_id) or event.native_peer_id != source.native_peer_id
                or event.bot_id != source.bot_id or not await self._allows(source)):
            return None
        settings = await self._store.get_chat(source)
        if settings is None or settings.org_id is None:
            return None

        async def allowed() -> bool:
            return await self._records.allows_help(
                source, settings.org_id, event_id, event.native_author_id,
            )

        if not await allowed() or not self._notices.allow((
            source, settings.org_id, event.native_author_id, "help",
        )):
            return None
        # No quote, author name, diagnosis, case data or moderation choices in the reply.
        return ReviewNotice(source.native_peer_id, event_id, MenuReply(
            _HELP, lambda _: True, authorize=allowed,
        ))

    async def authorize(
        self, event: IncomingMessage | ButtonPress, selection: ButtonSelection,
    ) -> bool:
        review, action = selection.review, selection.choice.action
        if (
            review is None or action not in REVIEW_CHOICES
            or event.bot_id != self._store.bot_id
            or not CHAT_BASE < event.native_peer_id < 2**63
            or not await self._allows(review.source)
        ):
            return False
        # A text selection in review must explicitly quote this bot's notice.
        if isinstance(event, IncomingMessage) and (
            event.reply is None or event.reply.cmid != selection.menu_cmid
            or event.reply.native_author_id != -event.bot_id
        ):
            return False
        destination = await self._store.resolve_chat(event.native_peer_id)
        if destination is None or not await self._allows(destination):
            return False
        subject = await self._records.open_subject(
            review.source, destination, review.org_id, review.event_id,
        )
        actor = UserRef("vk", event.native_author_id)
        if subject is None or subject.author == actor.user_id:
            return False
        if action == "ban" and (self._executor is None
                                 or not self._executor.supports_ban(review.source, review.org_id)):
            return False
        if (action in NATIVE_CHOICES and action != "ban"
                and self._intent(review, subject, action, actor.user_id) is None):
            return False
        if action == "mute" and (self._executor is None
                                 or not self._executor.supports_mute(review.source, review.org_id)):
            return False
        if action in {"warn", "mute"} or action in NATIVE_CHOICES:
            return await self._directory.guard_target(
                review.source, UserRef("vk", subject.author), actor=actor,
                kick=action in {"kick", "ban"},
            ) is Guard.ALLOWED
        return await self._directory.conversation_access(review.source, actor) >= Access.MODERATOR

    async def apply(self, claim: InboxClaim, destination: ChatRef, choice: ButtonSelection) -> bool:
        event, review = claim.event, choice.review
        if (
            review is None or not isinstance(event, (IncomingMessage, ButtonPress))
            or not self.buttons.take_review(event, choice)
        ):
            return False
        committed = False
        try:
            subject = await self._records.open_subject(
                review.source, destination, review.org_id, review.event_id,
            )
            if subject is None:
                return False
            action = choice.choice.action
            effect = None
            if action == "mute" and (self._executor is None or not self._executor.supports_mute(
                review.source, review.org_id,
            )):
                return False
            if action in NATIVE_CHOICES:
                if action == "ban" and (self._executor is None or not self._executor.supports_ban(
                    review.source, review.org_id,
                )):
                    return False
                if action != "ban" and self._intent(
                    review, subject, action, event.native_author_id,
                ) is None:
                    return False

                def persist(conn, now, deadline):
                    until = ((int(now) + subject.ban_duration if subject.ban_duration else 0)
                             if action == "ban" else None)
                    intent = self._intent(review, subject, action, event.native_author_id,
                                          ban_until=until)
                    if intent is None:
                        raise ValueError("VK review capability changed before writing intent")
                    intent.persist(conn, now, deadline=deadline)

                effect = ReviewEffect(subject, persist)

            def escalate(conn, now, warning_id, deadline):
                policy = StrikePolicy.from_chat(Chat.from_row(_chat(conn, review.source)))
                count = active_warning_count(
                    conn, now, review.source, review.org_id, subject.author,
                )
                return limit_reply(apply_limit(
                    conn, now, review.source, review.org_id, decision=policy.escalate(count - 1),
                    warning_id=warning_id, target=UserRef("vk", subject.author),
                    actor=UserRef("vk", event.native_author_id), mode=None,
                    source_id=claim.delivery_key, deadline=deadline, executor=self._executor,
                    mute_authorized=True,
                ))

            committed = await self._records.settle(
                claim, review.source, destination, org_id=review.org_id, event_id=review.event_id,
                actor=event.native_author_id, target=subject.author, decision=action,
                menu_cmid=choice.menu_cmid, effect=effect,
                after_warning=escalate if action == "warn" else None,
            )
            return committed
        finally:
            self.buttons.finish_review(choice, committed=committed)
