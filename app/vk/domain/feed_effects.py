"""Per-chat approved effects for the portal queue, without impersonating a VK user."""

from __future__ import annotations

from collections.abc import Callable

from app.db.vk_storage.moderation import _chat, write_mute
from app.db.vk_storage.scoped import ChatRef, MessageRef, ScopeError, UserRef
from app.vk.domain.effects import (
    EffectCapabilities,
    EffectStatus,
    active_ban,
    join_stream_intact,
    mutation_error_code,
    mutation_error_status,
    mutation_status,
    verifies_message,
    verifies_pin,
)
from app.vk.domain.feed_actions import ACTIONS, ActionPlan, ActionResult, FeedAction
from app.vk.domain.feed_grants import FeedGrantObserver
from app.vk.domain.membership import Directory, Guard, MethodClient, is_human
from app.vk.transport.errors import VkAuthError, VkError
from app.vk.transport.events import CHAT_BASE

_RELEASE = frozenset({"unmute", "unban"})
_TARGET = frozenset({"mute", "ban", "kick", "delete"})
_UNSUPPORTED = ActionResult("failed", "unsupported")
_NO_RIGHTS = ActionResult("failed", "no_rights")
_UNCONFIRMED = ActionResult("unknown", "unconfirmed")


class FeedEffects:
    def __init__(
        self, client: MethodClient, directory: Directory, *, bot_id: int,
        capabilities: Callable[[ChatRef], EffectCapabilities] | None = None,
        live_grants: FeedGrantObserver | None = None,
    ) -> None:
        self._client = client
        self._directory = directory
        self._bot_id = bot_id
        self._capabilities = capabilities
        self._live_grants = live_grants

    def _supported(self, chat: ChatRef, org_id: int, action: str) -> bool:
        if self._capabilities is None or action == "unpin" or action not in ACTIONS:
            return False  # VK has no conditional unpin of this exact CMID.
        caps = self._capabilities(chat)
        if caps.feed_org_id != org_id or action not in caps.feed_actions:
            return False
        return {
            "mute": caps.delete_for_all and caps.full_message_stream,
            "ban": caps.kick and caps.full_message_stream and caps.verified_join_stream,
            "kick": caps.kick, "delete": caps.delete_for_all, "pin": caps.pin,
            "unmute": True, "unban": True,
        }[action] is True

    async def prepare(self, task: FeedAction) -> ActionPlan | ActionResult:
        action, uid = task.action, task.target_user_id
        if not is_human(uid) or task.actor_platform == "vk" and task.actor_id == uid:
            return ActionResult("failed", "forbidden")
        try:
            chat = ChatRef("vk", task.chat_id, self._bot_id, task.peer_id, "conversation")
            message = MessageRef(chat, task.message_id)
        except ScopeError:
            return ActionResult("failed", "forbidden")
        explicit = self._supported(chat, task.org_id, action)
        if not explicit and (self._live_grants is None or not await self._live_grants.allows(
            chat, task.org_id, action,
        )):
            return _UNSUPPORTED
        target = UserRef("vk", uid)
        original = None
        if action not in _RELEASE:
            try:
                obj = await self._client.call("messages.getByConversationMessageId", {
                    "peer_id": task.peer_id, "conversation_message_ids": [task.message_id],
                })
            except VkAuthError:
                raise
            except VkError:
                return _NO_RIGHTS  # No mutation attempted.
            if not verifies_message(obj, message, target):
                return _NO_RIGHTS
            original = obj["items"][0]
            if action in _TARGET:
                if await self._directory.guard_target(
                    chat, target, kick=action in {"kick", "ban"}, for_connection=not explicit,
                ) is not Guard.ALLOWED:
                    return _NO_RIGHTS
            elif not await self._directory.verify_bot_admin(chat, for_connection=not explicit):
                return _NO_RIGHTS
            if not explicit and action in {"delete", "mute", "pin"}:
                delete, pin = await self._directory.panel_acl(chat)
                if not (pin if action == "pin" else delete):
                    return _NO_RIGHTS

        def check(conn, now):
            if _chat(conn, chat) is None or not (
                self._supported(chat, task.org_id, action)
                if explicit else self._live_grants is not None and self._live_grants.allows_in_transaction(
                    conn, now, chat, task.org_id, action,
                )
            ):
                return False
            if action in _TARGET and conn.execute(
                "SELECT 1 FROM immunities WHERE platform='vk' AND chat_id=? AND user_id=? "
                'AND "until">?', (task.chat_id, uid, int(now)),
            ).fetchone() is not None:
                return False
            if action in _TARGET and conn.execute(
                "SELECT 1 FROM events WHERE platform='vk' AND bot_id=? AND chat_id=? AND org_id=? "
                "AND message_id=? AND action='review_no_punish' LIMIT 1",
                (self._bot_id, chat.chat_id, task.org_id, task.message_id),
            ).fetchone() is not None:
                return False
            if action in {"ban", "mute"} and not join_stream_intact(conn, self._bot_id):
                return False
            if action in {"ban", "kick"} and active_ban(conn, now, chat, task.org_id, uid):
                return False
            return True

        async def dispatch():
            deleted = message if action == "delete" else None
            try:
                if action == "pin":
                    data = await self._client.call("messages.pin", {
                        "peer_id": task.peer_id, "cmid": task.message_id,
                    })
                    confirmed = verifies_pin(data, message, target, original=original)
                elif action == "delete":
                    data = await self._client.call("messages.delete", {
                        "peer_id": task.peer_id, "cmids": [task.message_id], "delete_for_all": 1,
                    })
                    confirmed = mutation_status(data, message) is EffectStatus.APPLIED
                else:
                    data = await self._client.call("messages.removeChatUser", {
                        "chat_id": task.peer_id - CHAT_BASE, "member_id": uid,
                    })
                    confirmed = mutation_status(data, None) is EffectStatus.APPLIED
            except VkAuthError:
                raise
            except VkError as exc:
                status = mutation_error_status(exc, mutation_error_code(exc, deleted))
                return _UNCONFIRMED if status is EffectStatus.UNKNOWN else _NO_RIGHTS
            if not confirmed:
                return _UNCONFIRMED
            return ActionResult("succeeded", effect="deleted" if action == "delete" else "native")

        def apply(conn, now):
            stamp = int(now)
            if action in _RELEASE:
                changed = conn.execute(
                    "UPDATE punishments SET revoked_at=? WHERE platform='vk' AND id=? "
                    "AND org_id=? AND chat_id=? AND user_id=? AND kind=? AND effect='emulated' "
                    'AND revoked_at IS NULL AND ("until" IS NULL OR "until">?)',
                    (stamp, task.punishment_id, task.org_id, chat.chat_id, uid, action[2:], stamp),
                ).rowcount
                if changed != 1:
                    return ActionResult("failed", "forbidden")
            event_id = conn.execute(
                """INSERT INTO events(platform,bot_id,chat_id,org_id,user_id,message_id,
                   verdict,score,findings_json,action,rule_id,created_at)
                   VALUES ('vk',?,?,?,?,?,'allow',0,'[]',?,'manual',?) RETURNING id""",
                (self._bot_id, task.chat_id, task.org_id, uid, task.message_id,
                 f"feed:{action}", stamp),
            ).fetchone()[0]
            actor_id = task.actor_id if task.actor_platform == "vk" else None
            if action == "mute":
                write_mute(conn, now, chat, task.org_id, target=uid, actor=actor_id,
                           event_id=event_id, duration=3600)
            elif action == "ban":
                conn.execute(
                    """INSERT INTO punishments(platform,chat_id,org_id,user_id,kind,source,
                       moderator_id,reason,event_id,created_at,effect)
                       VALUES ('vk',?,?,?,'ban','manual',?,'manual',?,?,'emulated')""",
                    (task.chat_id, task.org_id, uid, actor_id, event_id, stamp),
                )
            effect = ("emulated" if action in _RELEASE or action in {"mute", "ban"}
                      else "deleted" if action == "delete" else "native")
            return ActionResult("succeeded", effect=effect)

        external = action in {"ban", "kick", "pin", "delete"}
        return ActionPlan(check, apply, dispatch if external else None)
