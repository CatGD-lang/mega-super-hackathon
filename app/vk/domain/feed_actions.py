"""Fenced VK-only consumer for the shared feed queue.

No live capabilities are installed in the process by default. An executor must
independently recheck provider-side target protection and report proof, not an
HTTP success alone. Portal authorization never grants provider capabilities.
"""

from __future__ import annotations

import json
import sqlite3
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path
from uuid import uuid4

from app.db.vk_storage.ingress import _SQLiteStore
from app.services.feed_action_status import ACTIONS
from app.services.feed_policy import RETENTION_SECONDS
from app.vk.transport.errors import VkAuthError, VkError

_LEASE = 45
_QUEUE_TTL = 90
_EFFECTS = frozenset({"deleted", "already_absent", "native", "emulated"})


@dataclass(frozen=True, slots=True)
class FeedAction:
    id: int
    chat_id: int
    message_id: int
    peer_id: int
    org_id: int
    actor_id: int
    actor_platform: str
    action: str
    target_user_id: int | None
    punishment_id: int | None


@dataclass(frozen=True, slots=True)
class ActionResult:
    status: str
    code: str | None = None
    effect: str | None = None

    def __post_init__(self) -> None:
        safe = {"forbidden", "no_rights", "chat_moved", "unsupported", "unconfirmed"}
        if self.status == "succeeded":
            valid = self.effect in _EFFECTS and self.code is None
        else:
            valid = (
                self.status in {"failed", "unknown"} and self.code in safe and self.effect is None
            )
        if not valid:
            raise ValueError("Invalid VK feed action result")


@dataclass(frozen=True, slots=True)
class _Claim:
    id: int
    token: str = field(repr=False)


@dataclass(frozen=True, slots=True)
class ActionPlan:
    check: Callable[[sqlite3.Connection, float], bool]
    apply: Callable[[sqlite3.Connection, float], ActionResult]
    dispatch: Callable[[], Awaitable[ActionResult]] | None = None


def _permitted(row) -> bool:
    if row["role_key"] is None or row["session_valid"] != 1:
        return False
    if (row["actor_platform"], row["actor_telegram_id"]) == (
        row["owner_platform"], row["owner_telegram_id"],
    ):
        return True
    try:
        perms = json.loads(row["perms"] or "[]")
    except (ValueError, RecursionError):
        return False
    return isinstance(perms, list) and "moderate" in perms


class FeedActionConsumer(_SQLiteStore):
    def __init__(
        self, path: str | Path, *, bot_id: int, peers: frozenset[int],
        executors: dict[str, Callable[[FeedAction], Awaitable[ActionResult]]] | None = None,
        prepare: Callable[[FeedAction], Awaitable[ActionPlan | ActionResult]] | None = None,
        enabled: Callable[[], bool] | None = None,
        clock: Callable[[], float] = time.time,
    ) -> None:
        super().__init__(path, clock=clock, busy_timeout_ms=5000)
        if type(bot_id) is not int or bot_id <= 0 or set(executors or ()) - ACTIONS:
            raise ValueError("Invalid VK feed action configuration")
        self._bot_id = bot_id
        self._peers = peers
        self._executors = dict(executors or {})
        self._prepare = prepare
        self._enabled = enabled

    async def _claim(self, *, allow_new: bool = True) -> _Claim | None:
        token = uuid4().hex

        if not allow_new:
            expired = await self._run(lambda conn, now: conn.execute(
                "SELECT 1 FROM feed_actions WHERE platform='vk' AND bot_id=? "
                "AND status='running' AND lease_expires_at<=? LIMIT 1", (self._bot_id, now),
            ).fetchone(), write=False)
            if expired is None:
                return None

        def claim(conn, now):
            now = int(now)
            conn.execute(
                """UPDATE feed_actions SET status='unknown', error_code='unconfirmed',
                       updated_at=?, finished_at=?, claim_token=NULL, lease_expires_at=NULL
                   WHERE id IN (SELECT id FROM feed_actions WHERE platform='vk' AND bot_id=?
                     AND status='running' AND lease_expires_at<=? LIMIT 128)""",
                (now, now, self._bot_id, now),
            )
            if not allow_new:
                return None
            row = conn.execute(
                """UPDATE feed_actions SET status='running', claim_token=?, claimed_at=?,
                       updated_at=?, started_at=?, lease_expires_at=?, attempts=attempts+1
                   WHERE id=(SELECT id FROM feed_actions WHERE platform='vk' AND bot_id=?
                     AND status='queued' ORDER BY created_at,id LIMIT 1) RETURNING id""",
                (token, now, now, now, now + _LEASE, self._bot_id),
            ).fetchone()
            return _Claim(row[0], token) if row is not None else None

        return await self._run(claim)

    def _read_claim(self, conn, now, claim: _Claim) -> FeedAction | ActionResult:
        row = conn.execute(
            """SELECT a.*, c.native_peer_id, m.user_id AS author, m.created_at AS sent_at,
                          o.owner_platform, o.owner_telegram_id, member.role_key, role.perms,
                          EXISTS (SELECT 1 FROM portal_sessions s WHERE s.token=a.session_digest
                            AND s.platform=a.actor_platform AND s.telegram_id=a.actor_telegram_id
                            AND s.active_org_id=a.org_id AND s.expires_at>?) AS session_valid,
                          EXISTS (SELECT 1 FROM punishments p
                            WHERE p.platform='vk' AND p.org_id=a.org_id
                            AND p.id=a.punishment_id AND p.chat_id=a.chat_id AND p.user_id=m.user_id
                             AND p.kind=substr(a.action,3) AND p.effect='emulated'
                             AND p.revoked_at IS NULL
                            AND (p.until IS NULL OR p.until>?)) AS active_punishment
                   FROM feed_actions a
                   JOIN chats c ON c.platform=a.platform AND c.bot_id=a.bot_id
                     AND c.chat_id=a.chat_id
                     AND c.org_id=a.org_id AND c.peer_kind='conversation' AND c.enabled=1
                   JOIN message_feed_groups g ON g.platform=c.platform AND g.chat_id=c.chat_id
                   JOIN message_feed m ON m.platform=a.platform AND m.chat_id=a.chat_id
                     AND m.org_id=a.org_id AND m.message_id=a.message_id
                   JOIN portal_orgs o ON o.id=a.org_id
                   LEFT JOIN portal_members member ON member.org_id=a.org_id
                     AND member.platform=a.actor_platform AND member.telegram_id=a.actor_telegram_id
                   LEFT JOIN portal_roles role ON role.org_id=member.org_id
                     AND role.key=member.role_key
                   WHERE a.platform='vk' AND a.bot_id=? AND a.id=? AND a.status='running'
                     AND a.claim_token=? AND a.lease_expires_at>?""",
            (now, now, self._bot_id, claim.id, claim.token, now),
        ).fetchone()
        if row is None or row["native_peer_id"] not in self._peers:
            return ActionResult("failed", "chat_moved")
        if (
            not _permitted(row) or row["created_at"] + _QUEUE_TTL <= now
            or not now - RETENTION_SECONDS < row["sent_at"] <= now + 60
            or row["target_user_id"] != row["author"] or row["author"] is None
            or row["author"] <= 0 or row["action"].startswith("un")
            and row["action"] != "unpin" and row["active_punishment"] != 1
        ):
            return ActionResult("failed", "forbidden")
        return FeedAction(
            row["id"], row["chat_id"], row["message_id"], row["native_peer_id"], row["org_id"],
            row["actor_telegram_id"], row["actor_platform"], row["action"], row["author"],
            row["punishment_id"],
        )

    async def _validate(self, claim: _Claim) -> FeedAction | ActionResult:
        return await self._run(lambda conn, now: self._read_claim(conn, now, claim), write=False)

    async def _finish(self, claim: _Claim, result: ActionResult) -> bool:
        return await self._run(lambda conn, now: self._write_result(conn, now, claim, result))

    def _write_result(self, conn, now, claim: _Claim, result: ActionResult) -> bool:
        return bool(conn.execute(
            """UPDATE feed_actions SET status=?, error_code=?, effect=?, finished_at=?,
                   updated_at=?, claim_token=NULL, lease_expires_at=NULL
               WHERE platform='vk' AND bot_id=? AND id=? AND status='running'
                 AND claim_token=? AND lease_expires_at>?""",
            (result.status, result.code, result.effect, int(now), int(now),
             self._bot_id, claim.id, claim.token, now),
        ).rowcount)

    async def _run_plan(self, claim: _Claim, action: FeedAction, plan: ActionPlan) -> None:
        def recheck(conn, now):
            current = self._read_claim(conn, now, claim)
            if isinstance(current, ActionResult):
                return current
            if (current != action or self._enabled is None or not self._enabled()
                    or not plan.check(conn, now)):
                return ActionResult("failed", "forbidden")
            return None

        def finish(conn, now, *, after_dispatch=False):
            result = recheck(conn, now)
            if result is None:
                result = plan.apply(conn, now)
            elif after_dispatch:
                result = ActionResult("unknown", "unconfirmed")
            if not self._write_result(conn, now, claim, result):
                raise RuntimeError("VK feed action lost its transactional fence")

        if plan.dispatch is None:
            await self._run(lambda conn, now: finish(conn, now)
                            if self._owned(conn, now, claim) else None)
            return
        rejected = await self._run(recheck, write=False)
        if rejected is not None:
            await self._finish(claim, rejected)
            return
        result = await plan.dispatch()
        if result.status == "succeeded":
            await self._run(lambda conn, now: finish(conn, now, after_dispatch=True)
                            if self._owned(conn, now, claim) else None)
        else:
            await self._finish(claim, result)

    def _owned(self, conn, now, claim: _Claim) -> bool:
        return conn.execute(
            "SELECT 1 FROM feed_actions WHERE platform='vk' AND bot_id=? AND id=? "
            "AND status='running' AND claim_token=? AND lease_expires_at>?",
            (self._bot_id, claim.id, claim.token, now),
        ).fetchone() is not None

    async def run_once(self) -> bool:
        approved = bool(self._executors) or (
            self._prepare is not None and self._enabled is not None and self._enabled()
        )
        claim = await self._claim(allow_new=approved)
        if claim is None:
            return False
        action = await self._validate(claim)
        if isinstance(action, ActionResult):
            result = action
        elif self._prepare is not None:
            try:
                plan = await self._prepare(action)
                if isinstance(plan, ActionPlan):
                    await self._run_plan(claim, action, plan)
                    return True
                result = plan
            except VkAuthError:
                await self._finish(claim, ActionResult("failed", "no_rights"))
                raise
            except VkError:
                result = ActionResult("unknown", "unconfirmed")
        elif (execute := self._executors.get(action.action)) is None:
            result = ActionResult("failed", "unsupported")
        else:
            try:
                result = await execute(action)
            except VkAuthError:
                await self._finish(claim, ActionResult("failed", "no_rights"))
                raise
            except VkError:
                result = ActionResult("unknown", "unconfirmed")
            if await self._validate(claim) != action and result.status == "succeeded":
                result = ActionResult("unknown", "unconfirmed")
        await self._finish(claim, result)
        return True
