"""VK review menus: presentation in a scoped log is not source authority."""

from __future__ import annotations

from dataclasses import replace

from app.commands import Access
from app.db.vk_storage.ingress import InboxClaim
from app.db.vk_storage.review import LOCAL_CHOICES, ReviewRecords
from app.db.vk_storage.scoped import ChatRef, ScopedStore, UserRef
from app.vk.domain.buttons import ButtonRegistry, ButtonSelection, Choice, ReviewTarget
from app.vk.domain.delivery import MenuReply, ReviewNotice
from app.vk.domain.membership import Directory, Guard
from app.vk.transport.events import CHAT_BASE, ButtonPress, IncomingMessage

_KEEP = Choice("Оставить", "keep")
_WARN = Choice("Предупредить без удаления", "warn")
_WHITELIST = Choice("В белый список", "whitelist")


class Reviews:
    def __init__(
        self, store: ScopedStore, directory: Directory, records: ReviewRecords,
        *, peers: frozenset[int],
    ) -> None:
        self._store = store
        self._directory = directory
        self._records = records
        self._peers = peers
        self.buttons = ButtonRegistry(bot_id=store.bot_id, authorize_review=self.authorize)

    async def notice(
        self, event: IncomingMessage, source: ChatRef, event_id: int,
        *, recover: bool = False,
    ) -> ReviewNotice | None:
        settings = await self._store.get_chat(source)
        if settings is None or settings.org_id is None or source.native_peer_id not in self._peers:
            return None
        destination = (source if settings.log_channel_id is None
                       else await self._store.resolve_log_chat(source))
        if destination is None or destination.native_peer_id not in self._peers:
            return None
        target = ReviewTarget(source, settings.org_id, event_id)
        if recover and await self._directory.access(event, source) < Access.MODERATOR:
            return None

        async def current_author() -> int | None:
            return await self._records.open_author(
                source, destination, target.org_id, event_id,
            )

        author = await current_author()
        if author is None or recover and self.buttons.has_review(target):
            return None

        async def open_review() -> bool:
            return await current_author() == author and (
                not recover or await self._directory.access(event, source) >= Access.MODERATOR
            )

        same_peer = destination == source
        display = event if same_peer else replace(
            event, native_peer_id=destination.native_peer_id, cmid=None,
        )
        choices = (_KEEP, _WARN, _WHITELIST) if 0 < author < CHAT_BASE else (
            _KEEP,
        )
        try:
            menu = self.buttons.prepare(
                display, choices, review=target, shared_review=True, allow_callback=same_peer,
            )
        except ValueError:
            return None  # Bounded menu registry; the durable review is still open.
        return ReviewNotice(destination.native_peer_id, event_id, MenuReply(
            f"Инцидент №{event_id}: требуется решение модератора." + menu.text_suffix,
            menu.bind, menu.keyboard_json, open_review,
        ), recovery=recover)

    async def authorize(
        self, event: IncomingMessage | ButtonPress, selection: ButtonSelection,
    ) -> bool:
        review, action = selection.review, selection.choice.action
        if (
            review is None or action not in LOCAL_CHOICES or event.bot_id != self._store.bot_id
            or event.native_peer_id not in self._peers
            or review.source.native_peer_id not in self._peers
        ):
            return False
        # A text selection in review must explicitly quote this bot's notice.
        if isinstance(event, IncomingMessage) and (
            event.reply is None or event.reply.cmid != selection.menu_cmid
            or event.reply.native_author_id != -event.bot_id
        ):
            return False
        destination = await self._store.resolve_chat(event.native_peer_id)
        if destination is None:
            return False
        target = await self._records.open_author(
            review.source, destination, review.org_id, review.event_id,
        )
        actor = UserRef("vk", event.native_author_id)
        if target is None or target == actor.user_id:
            return False
        if action == "warn":
            return await self._directory.guard_target(
                review.source, UserRef("vk", target), actor=actor,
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
            target = await self._records.open_author(
                review.source, destination, review.org_id, review.event_id,
            )
            if target is None:
                return False
            committed = await self._records.settle(
                claim, review.source, destination, org_id=review.org_id, event_id=review.event_id,
                actor=event.native_author_id, target=target, decision=choice.choice.action,
                menu_cmid=choice.menu_cmid,
            )
            return committed
        finally:
            self.buttons.finish_review(choice, committed=committed)
