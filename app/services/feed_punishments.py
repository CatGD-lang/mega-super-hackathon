"""Read the current recorded mute and ban per participant in an authorized chat."""

from collections.abc import Collection

import aiosqlite

RELEASE_KINDS = {"unmute": "mute", "unban": "ban"}


async def active_punishments(
    conn: aiosqlite.Connection, chat_id: int, users: Collection[int], *, now: int
) -> dict[int, dict[str, dict[str, str | int | None]]]:
    if not users:
        return {}
    marks = ",".join("?" for _ in users)
    async with conn.execute(
        f"""SELECT user_id, kind, id, until FROM punishments
            WHERE id IN (
                SELECT max(id) FROM punishments
                WHERE platform = 'telegram' AND chat_id = ?
                  AND user_id IN ({marks}) AND kind IN ('mute', 'ban')
                GROUP BY user_id, kind
            ) AND revoked_at IS NULL AND (until IS NULL OR until > ?)""",
        (chat_id, *users, now),
    ) as cursor:
        result = {}
        for row in await cursor.fetchall():
            result.setdefault(row["user_id"], {})[row["kind"]] = {
                "id": str(row["id"]), "until": row["until"],
            }
        return result
