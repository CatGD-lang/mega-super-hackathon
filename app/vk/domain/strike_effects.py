"""Keep the warning and its optional capability-gated escalation independent."""

import sqlite3

from app.db.vk_storage.moderation import MUTE_APPLIED, reset_warnings, write_mute
from app.db.vk_storage.scoped import ChatRef, UserRef
from app.services.strikes import Punishment, StrikeDecision

from .effects import (
    EffectStatus,
    SanctionExecutor,
    SanctionIntent,
    active_ban,
    join_stream_intact,
)

ESCALATIONS = frozenset({Punishment.MUTE, Punishment.KICK, Punishment.BAN})


def apply_limit(
    conn: sqlite3.Connection, now: float, chat: ChatRef, org_id: int | None, *,
    decision: StrikeDecision, warning_id: int, target: UserRef, actor: UserRef | None,
    mode: str | None, source_id: str, deadline: float, executor: SanctionExecutor | None,
    mute_authorized: bool,
) -> EffectStatus | None:
    kind = decision.punishment
    if kind not in ESCALATIONS:
        return None
    if (org_id is None or executor is None or now >= deadline or conn.execute(
        '''SELECT 1 FROM immunities WHERE platform = 'vk' AND chat_id = ? AND user_id = ?
           AND "until" > ?''', (chat.chat_id, target.user_id, int(now)),
    ).fetchone() is not None):
        return EffectStatus.UNSUPPORTED
    mute, ban = kind is Punishment.MUTE, kind is Punishment.BAN
    if mute:
        if not (mute_authorized and executor.supports_mute(chat, org_id)
                and join_stream_intact(conn, chat.bot_id)):
            return EffectStatus.UNSUPPORTED
    elif not (executor.supports_ban(chat, org_id) if ban else executor.supports_action(
        chat, deletes=False, automatic=actor is None, org_id=org_id,
    )):
        return EffectStatus.UNSUPPORTED
    elif (ban and not join_stream_intact(conn, chat.bot_id)
          or active_ban(conn, now, chat, org_id, target.user_id)):
        return EffectStatus.DENIED

    # Keep the warning's event independent of both deletion of the original and the limit effect.
    event_id = conn.execute(
        """INSERT INTO events(platform, bot_id, chat_id, org_id, user_id, verdict, score,
                              findings_json, action, rule_id, created_at)
           VALUES ('vk', ?, ?, ?, ?, 'allow', 0, '[]', ?, 'warn_limit', ?) RETURNING id""",
        (chat.bot_id, chat.chat_id, org_id, target.user_id,
         f"warn_limit:{kind.value}" + ("" if mute else "_pending"), int(now)),
    ).fetchone()[0]
    if mute:
        write_mute(conn, now, chat, org_id, target=target.user_id,
                   actor=actor.user_id if actor else None, event_id=event_id,
                   duration=decision.duration, source="manual" if actor else "auto",
                   reason="warn_limit")
        if decision.reset_warnings:
            reset_warnings(conn, now, chat, org_id, target.user_id, warning_id)
        return EffectStatus.APPLIED

    until = (int(now) + decision.duration if decision.duration else 0) if ban else None
    SanctionIntent(
        source_id, chat, org_id, target, actor=actor, automatic_mode=mode,
        audit=(event_id, f"warn_{kind.value}"), ban_until=until, warning_id=warning_id,
    ).persist(conn, now, deadline=deadline)
    return EffectStatus.QUEUED


def limit_reply(status: EffectStatus | None) -> str:
    if status is EffectStatus.APPLIED:
        return f" {MUTE_APPLIED}"
    if status is EffectStatus.QUEUED:
        return " Мера на лимите поставлена в очередь; результат ещё не подтверждён."
    if status is not None:
        return " Мера на лимите недоступна в этой беседе VK; применён только варн."
    return ""
