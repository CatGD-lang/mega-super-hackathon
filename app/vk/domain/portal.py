"""VK portal replies and narrow SQLite mutations, scoped to one VK community."""

from __future__ import annotations

import asyncio
import secrets
import sqlite3
import time
from collections.abc import Callable
from contextlib import closing
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Final, TypeVar

from app.db.vk_storage.ingress import InboxClaim, SQLiteInbox
from app.db.vk_storage.scoped import ChatRef
from app.services import portal_identity
from app.services.branding import DEFAULT_NAME
from app.services.portal import CONNECT_CODE_TTL, MAX_ORGS_PER_OWNER
from app.texts import ru
from app.utils.settings import DEFAULT_SITE_URL
from app.vk.domain.buttons import ButtonSelection, Choice, _actor, _positive, is_dm
from app.vk.domain.delivery import REPLY_TTL, ReplyQueue
from app.vk.transport.events import CHAT_BASE, Event, IncomingMessage

_START_CHOICES: Final = (
    Choice("Создать организацию", "create"),
    Choice("Получить код подключения", "code"),
    Choice(portal_identity.BUTTON_TEXT, "link_identity"),
)
_T = TypeVar("_T")


@dataclass(frozen=True, slots=True)
class PortalReply:
    """Only send to peer_id. Never log text or copy a failed DM into a conversation."""

    peer_id: int
    text: str = field(repr=False)
    choices: tuple[Choice, ...] = ()
    sensitive: bool = False  # connect codes must not be queued in a persisted send body
    _claim: InboxClaim | None = field(default=None, repr=False, compare=False)

    def take_delivery(self, claim: InboxClaim) -> bool:
        if self._claim is not claim:
            return False
        object.__setattr__(self, "_claim", None)
        return True


@dataclass(frozen=True, slots=True)
class VerifiedAdder:
    """A trusted reconciler's assertion; never construct from a service hint alone."""

    chat: ChatRef
    user_id: int


class PortalStore:
    """VK portal writes require authenticated DM choices or verified chat authority.

    Organization ownership is a VK principal (independent of community); chat
    linking is separately scoped to the community that observed the addition.
    The web module is responsible for consuming the address-bound code atomically.
    """

    def __init__(
        self, path: str | Path, *, bot_id: int, site_url: str = DEFAULT_SITE_URL,
        clock: Callable[[], float] = time.time,
    ) -> None:
        if not _positive(bot_id):
            raise ValueError("Invalid VK bot ID")
        self._path = path
        self._bot_id = bot_id
        self._site_url = site_url
        self._clock = clock

    async def _run(self, work: Callable[[sqlite3.Connection], _T], *, write: bool = False) -> _T:
        # sqlite3 avoids aiosqlite's debug logging of bound SQL values (the connect code).
        # Each transaction has its own connection and finishes even if the caller is cancelled.
        def transact() -> _T:
            with closing(sqlite3.connect(self._path, timeout=5)) as conn:
                conn.row_factory = sqlite3.Row
                conn.execute("PRAGMA foreign_keys = ON")
                with conn:
                    conn.execute("BEGIN IMMEDIATE" if write else "BEGIN")
                    return work(conn)

        return await asyncio.to_thread(transact)

    def _chat_in_event(self, event: Event, chat: ChatRef) -> bool:
        return (
            chat.platform == "vk" and chat.bot_id == event.bot_id == self._bot_id
            and chat.native_peer_id == event.native_peer_id
            and (event.chat_id is None or chat.chat_id == event.chat_id)
        )

    def _chat_row(self, conn: sqlite3.Connection, chat: ChatRef) -> sqlite3.Row | None:
        return conn.execute(
            "SELECT org_id, added_by FROM chats WHERE platform = 'vk' AND bot_id = ? "
            "AND chat_id = ? AND native_peer_id = ? AND peer_kind = ? AND enabled = 1",
            (self._bot_id, chat.chat_id, chat.native_peer_id, chat.peer_kind),
        ).fetchone()

    async def start(
        self, event: IncomingMessage, chat: ChatRef, *, project_name: str = DEFAULT_NAME,
    ) -> PortalReply | None:
        if not isinstance(event, IncomingMessage) or not self._chat_in_event(event, chat):
            return None
        if chat.peer_kind == "dm" and not is_dm(event, self._bot_id):
            return None
        if chat.peer_kind == "conversation" and event.native_peer_id <= CHAT_BASE:
            return None
        if not await self._run(lambda conn: self._chat_row(conn, chat) is not None):
            return None
        if chat.peer_kind == "conversation":
            return PortalReply(event.native_peer_id, ru.START_PLAIN.format(project_name=project_name))
        return PortalReply(
            event.native_peer_id,
            f"{project_name} — панель модерации\n\nВаш VK ID: {event.native_author_id}\n"
            f"Панель: {self._site_url}",
            _START_CHOICES,
        )

    async def apply(
        self, event: Event, chat: ChatRef, selection: ButtonSelection, *,
        claim: InboxClaim | None = None,
    ) -> PortalReply | None:
        """Revalidate scope and owner; return content only after the transaction commits."""
        if (
            chat.peer_kind != "dm" or not self._chat_in_event(event, chat)
            or not is_dm(event, self._bot_id)
            or claim is not None and (
                claim.event is not event or claim.group_id != chat.bot_id
                or claim.peer_id != chat.native_peer_id
            )
        ):
            return None
        actor_id = event.native_author_id
        choice = selection.take_portal(event)
        if choice is None:
            return None

        def apply_choice(conn: sqlite3.Connection) -> PortalReply | None:
            if self._chat_row(conn, chat) is None:
                return None
            now = self._clock()
            if claim is not None and (
                now >= claim.received_at + REPLY_TTL
                or not SQLiteInbox.owns_in_transaction(conn, now, claim)
            ):
                return None
            reply = choose(conn, int(now))
            if claim is None or reply is None or reply.choices:
                return reply
            if reply.sensitive:
                completed = SQLiteInbox.finish_in_transaction(conn, now, claim)
            else:
                completed = ReplyQueue.complete_in_transaction(conn, now, claim, (reply.text,))
            if not completed:
                raise RuntimeError("VK portal lost its inbox claim inside the write transaction")
            return replace(reply, _claim=claim) if reply.sensitive else None

        def choose(conn: sqlite3.Connection, now: int) -> PortalReply | None:
            if choice.action == "link_identity":
                # This code proves the VK sender, not ownership or membership of an org.
                if claim is None:
                    return None
                code = portal_identity.issue_in_transaction(conn, "vk", actor_id, now)
                if code is None:
                    return PortalReply(actor_id, "Подождите несколько секунд и повторите.")
                return PortalReply(
                    actor_id, portal_identity.dm_text(code, actor_id), sensitive=True,
                )
            orgs = conn.execute(
                "SELECT id, name FROM portal_orgs WHERE owner_platform = 'vk' "
                "AND owner_telegram_id = ? ORDER BY created_at, id LIMIT ?",
                (actor_id, MAX_ORGS_PER_OWNER),
            ).fetchall()
            if choice.action == "create":
                return self._create_org(conn, actor_id, len(orgs), now)
            if choice.action == "code":
                if not orgs:
                    return PortalReply(actor_id, "Сначала создайте свою организацию.")
                if len(orgs) > 1:
                    picker = tuple(
                        Choice(self._org_label(org["name"], org["id"]), "code_org", org["id"])
                        for org in orgs
                    )
                    return PortalReply(actor_id, "Для какой организации нужен код?", picker)
                return self._connect_code(conn, actor_id, orgs[0], now)
            if choice.action == "code_org" and _positive(choice.org_id):
                for org in orgs:
                    if org["id"] == choice.org_id:
                        return self._connect_code(conn, actor_id, org, now)
                return PortalReply(actor_id, "Организация недоступна.")
            return None

        return await self._run(apply_choice, write=True)

    @staticmethod
    def _org_label(name: str, org_id: int) -> str:
        suffix = f" · {org_id}"
        plain = " ".join("".join(c if c.isprintable() else " " for c in name).split())
        return ((plain or "Организация")[:40 - len(suffix)] + suffix)

    def _create_org(
        self, conn: sqlite3.Connection, actor_id: int, count: int, now: int,
    ) -> PortalReply:
        if count >= MAX_ORGS_PER_OWNER:
            return PortalReply(actor_id, f"Лимит: {MAX_ORGS_PER_OWNER} организаций на владельца.")
        name = f"Организация {count + 1}"
        org_id = conn.execute(
            "INSERT INTO portal_orgs(owner_platform, owner_telegram_id, name, created_at) "
            "VALUES ('vk', ?, ?, ?)",
            (actor_id, name, now),
        ).lastrowid
        conn.execute(
            "INSERT INTO portal_members(org_id, platform, telegram_id, role_key, created_at) "
            "VALUES (?, 'vk', ?, 'owner', ?)",
            (org_id, actor_id, now),
        )
        # A non-NULL VK added_by here is a fact written by link_chat, not a wire hint.
        conn.execute(
            "UPDATE chats SET org_id = ? WHERE platform = 'vk' AND bot_id = ? "
            "AND peer_kind = 'conversation' AND added_by = ? AND org_id IS NULL",
            (org_id, self._bot_id, actor_id),
        )
        return PortalReply(actor_id, f"Организация создана: {name} (№{org_id}).\n{self._site_url}")

    def _connect_code(
        self, conn: sqlite3.Connection, actor_id: int, org: sqlite3.Row, now: int,
    ) -> PortalReply:
        for _ in range(5):
            code = secrets.token_hex(4).upper()
            cur = conn.execute(
                "INSERT INTO portal_codes(code, org_id, platform, kind, role_key, telegram_id, "
                "created_at, expires_at) VALUES (?, ?, 'vk', 'connect', 'owner', ?, ?, ?) "
                "ON CONFLICT(code) DO NOTHING",
                (code, org["id"], actor_id, now, now + CONNECT_CODE_TTL),
            )
            if cur.rowcount != 1:
                continue
            return PortalReply(
                actor_id,
                f"Код подключения к организации №{org['id']}: {code}\n"
                f"Срок действия: {CONNECT_CODE_TTL // 60} мин.\n"
                f"В форме выберите VK и укажите VK ID {actor_id}.\n{self._site_url}",
                sensitive=True,
            )
        return PortalReply(actor_id, "Не удалось выдать код. Попробуйте ещё раз через /start.")

    async def connect_conversation(
        self, claim: InboxClaim, chat: ChatRef, org_id: int, *, title: str | None,
    ) -> tuple[str, ...]:
        """Called by the VK-only command after fresh provider admin and membership checks."""
        event = claim.event
        if (
            not isinstance(event, IncomingMessage) or not _actor(event.native_author_id)
            or chat.peer_kind != "conversation" or event.native_peer_id <= CHAT_BASE
            or not self._chat_in_event(event, chat) or claim.group_id != chat.bot_id
            or claim.peer_id != chat.native_peer_id or not _positive(org_id)
        ):
            return ()

        def bind(conn: sqlite3.Connection) -> tuple[str, ...]:
            now = self._clock()
            if (now >= claim.received_at + REPLY_TTL
                    or not SQLiteInbox.owns_in_transaction(conn, now, claim)):
                return ()
            chat_row = self._chat_row(conn, chat)
            if chat_row is None:
                return ()
            # The VK sender must own the destination through their registered account,
            # either as the primary VK ID or through an explicitly linked login alias.
            owner = conn.execute(
                """SELECT 1 FROM portal_orgs o
                   JOIN portal_members m ON m.org_id = o.id AND m.platform = o.owner_platform
                       AND m.telegram_id = o.owner_telegram_id AND m.role_key = 'owner'
                   JOIN portal_accounts a ON a.platform = m.platform
                       AND a.telegram_id = m.telegram_id
                   WHERE o.id = ? AND ((a.platform = 'vk' AND a.telegram_id = ?) OR EXISTS (
                       SELECT 1 FROM portal_identity_links l
                       WHERE l.platform = 'vk' AND l.user_id = ?
                         AND l.account_platform = a.platform AND l.account_id = a.telegram_id
                   ))""",
                (org_id, event.native_author_id, event.native_author_id),
            ).fetchone()
            if owner is None:
                return ("Права в беседе VK подтверждены, но этот VK-профиль не найден среди "
                        "способов входа владельца выбранной организации. Проверьте VK ID "
                        "в кабинете и номер в команде. Если кабинета ещё нет, напишите "
                        "/start сообществу в личные сообщения.",)
            if chat_row["org_id"] not in (None, org_id):
                return ("Беседа уже подключена к другой организации. Перенос недоступен.",)
            conn.execute(
                "UPDATE chats SET org_id = ?, title = COALESCE(?, title), updated_at = ? "
                "WHERE platform = 'vk' AND chat_id = ?",
                (org_id, title, int(now), chat.chat_id),
            )
            conn.execute(
                "INSERT INTO message_feed_groups(platform, chat_id) VALUES ('vk', ?) "
                "ON CONFLICT(platform, chat_id) DO NOTHING", (chat.chat_id,),
            )
            reply = ("Беседа подключена. Обновите сайт: она появится в чатах организации. "
                     "В ленту попадут новые сообщения, которые получает бот.",)
            if not ReplyQueue.complete_in_transaction(conn, now, claim, reply):
                raise RuntimeError("VK chat connection lost its inbox claim")
            return ()

        return await self._run(bind, write=True)

    async def link_chat(self, chat: ChatRef, adder: VerifiedAdder) -> int | None:
        """Record only the first verified human adder, preferring their latest VK org."""
        if (
            not isinstance(adder, VerifiedAdder) or adder.chat != chat or not _actor(adder.user_id)
            or chat.platform != "vk" or chat.bot_id != self._bot_id
            or chat.peer_kind != "conversation" or chat.native_peer_id <= CHAT_BASE
        ):
            return None
        def link(conn: sqlite3.Connection) -> int | None:
            row = self._chat_row(conn, chat)
            if row is None:
                return None
            if row["added_by"] is not None or row["org_id"] is not None:
                return row["org_id"] if row["added_by"] == adder.user_id else None
            latest = conn.execute(
                "SELECT id FROM portal_orgs WHERE owner_platform = 'vk' AND owner_telegram_id = ? "
                "ORDER BY created_at DESC, id DESC LIMIT 1",
                (adder.user_id,),
            ).fetchone()
            org_id = latest[0] if latest is not None else None
            conn.execute(
                "UPDATE chats SET added_by = ?, org_id = ? WHERE platform = 'vk' AND bot_id = ? "
                "AND chat_id = ? AND native_peer_id = ? AND peer_kind = 'conversation' "
                "AND added_by IS NULL AND org_id IS NULL",
                (adder.user_id, org_id, self._bot_id, chat.chat_id, chat.native_peer_id),
            )
            return org_id

        return await self._run(link, write=True)
