import time

import pytest

pytest.importorskip("fastapi")
httpx = pytest.importorskip("httpx")

from app.db.database import connect, init_db  # noqa: E402
from app.db.repositories import Repositories  # noqa: E402
from app.services import portal  # noqa: E402
from app.services.feed_policy import RETENTION_SECONDS  # noqa: E402
from web.app import create_app  # noqa: E402
from web.security import SESSION_COOKIE  # noqa: E402


async def test_feed_scopes_metadata_and_media_and_expires(tmp_path):
    path = tmp_path / "feed.db"
    now = int(time.time())
    db = await connect(path)
    try:
        await init_db(db)
        org_a = (await portal.create_org(db, 101))["id"]
        org_b = (await portal.create_org(db, 202))["id"]
        owner = await portal.create_session(db, 101, active_org_id=org_a)
        foreign = await portal.create_session(db, 202, active_org_id=org_b)
        await db.execute(
            "INSERT INTO portal_members(org_id, telegram_id, role_key, created_at) "
            "VALUES (?, 303, 'admin', ?)",
            (org_a, now),
        )
        reader = await portal.create_session(db, 303, active_org_id=org_a)
        await portal.create_role(db, org_a, 101, "moderator", "Moderator", [portal.PERM_MODERATE])
        invite = await portal.create_invite_code(db, org_a, 101, "moderator")
        await portal.redeem_code(db, invite["code"], 404)
        moderator = await portal.create_session(db, 404, active_org_id=org_a)
        await db.executemany(
            "INSERT INTO chats(chat_id, title, org_id, created_at, updated_at) "
            "VALUES (?, ?, ?, ?, ?)",
            [(-1001, "Own", org_a, now, now), (-1002, "Foreign", org_b, now, now)],
        )
        await db.execute("INSERT INTO message_feed_groups(chat_id) VALUES (-1001), (-1002)")
        await db.executemany(
            """INSERT INTO message_feed(chat_id,message_id,org_id,created_at,text,media,media_type)
               VALUES (-1001,?,?,?,?,?,?)""",
            [(i, org_a, now, f"message {i}", b"file", "text/html") for i in range(2, 103)]
            + [(1, org_a, now - RETENTION_SECONDS, "expired", b"old", "image/png")],
        )
        await db.execute(
            """UPDATE message_feed SET user_id = 505, via_bot_username = 'sounds',
                   reply_to_message_id = 101,
                   reply_to_user_id = 9007199254740993, reply_to_username = 'original'
               WHERE chat_id = -1001 AND message_id = 102"""
        )
        await db.execute(
            "UPDATE message_feed SET text = 'Опрос', is_content_label = (message_id = 101) "
            "WHERE chat_id = -1001 AND message_id IN (100, 101)"
        )
        seen = Repositories.from_connection(db).seen_users
        await seen.touch(-1001, 505, full_name="Автор")
        await seen.touch(-1002, 505, full_name="Чужое имя автора")
        await seen.touch(-1002, 9007199254740993, full_name="Чужое имя ответа")
        await db.commit()
        app = create_app(path, backend="sqlite", serve_site=False)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://testserver"
        ) as client:
            base = "/api/message-feed/chats"
            msgs = f"{base}/-1001/messages"
            assert (await client.get(base)).status_code == 401
            client.cookies.set(SESSION_COOKIE, reader)
            assert (await client.get(msgs)).status_code == 403
            assert not (await client.get("/api/auth/me")).json()["capabilities"]["message_feed"]
            client.cookies.set(SESSION_COOKIE, moderator)
            assert (await client.get(msgs)).status_code == 200
            client.cookies.set(SESSION_COOKIE, foreign)
            assert (await client.get(msgs)).status_code == 404
            assert (await client.get(f"{msgs}/102/media")).status_code == 404
            client.cookies.set(SESSION_COOKIE, owner)
            assert (await client.get(base)).json() == {
                "items": [{"chat_id": "-1001", "title": "Own"}],
            }
            assert (await client.get("/api/auth/me")).json()["capabilities"]["message_feed"]
            page = (await client.get(msgs)).raise_for_status().json()
            assert len(page["items"]) == 100
            assert page["items"][0]["text"] == "message 102"
            assert page["items"][0]["via_bot_username"] == "sounds"
            assert page["items"][1]["via_bot_username"] is None
            assert page["items"][1]["text"] == page["items"][2]["text"] == "Опрос"
            assert page["items"][1]["is_content_label"] is True
            assert page["items"][2]["is_content_label"] is False
            assert page["items"][0]["user_id"] == "505"
            assert page["items"][0]["full_name"] == "Автор"
            assert page["items"][0]["reply_to_message_id"] == 101
            assert page["items"][0]["reply_to_user_id"] == "9007199254740993"
            assert page["items"][0]["reply_to_username"] == "original"
            assert page["items"][0]["reply_to_full_name"] is None
            await seen.touch(-1001, 9007199254740993, full_name="Исходный автор")
            page = (await client.get(msgs)).raise_for_status().json()
            assert page["items"][0]["reply_to_full_name"] == "Исходный автор"
            file = (await client.get(page["items"][0]["media_url"])).raise_for_status()
            assert file.content == b"file"
            assert file.headers["Content-Type"] == "application/octet-stream"
            assert file.headers["Content-Disposition"] == 'attachment; filename="telegram-102.bin"'
            assert "no-store" in file.headers["Cache-Control"]
            assert file.headers["Cross-Origin-Resource-Policy"] == "same-origin"
            await db.execute(
                "UPDATE message_feed SET media_type = 'audio/ogg' "
                "WHERE chat_id = -1001 AND message_id = 102"
            )
            await db.commit()
            page = (await client.get(msgs)).raise_for_status().json()
            assert page["items"][0]["media_kind"] == "audio"
            src = page["items"][0]["media_url"]
            audio = (await client.get(src)).raise_for_status()
            assert audio.headers["Accept-Ranges"] == "bytes"
            assert audio.headers["Content-Type"] == "audio/ogg"
            for bounds, content, span in [
                ("1-2", b"il", "1-2"), ("2-", b"le", "2-3"), ("-1", b"e", "3-3"),
            ]:
                partial = await client.get(src, headers={"Range": f"bytes={bounds}"})
                assert partial.status_code == 206 and partial.content == content
                assert partial.headers["Content-Range"] == f"bytes {span}/4"
            invalid = await client.get(src, headers={"Range": "bytes=4-"})
            assert invalid.status_code == 416
            assert invalid.headers["Content-Range"] == "bytes */4"
            for mime, stored, expected in [
                ("application/pdf", None, "pdf"),
                ("application/octet-stream", "xlsx", "xlsx"),
                ("application/octet-stream", 'pdf"\r\nX-Injected: 1', "bin"),
            ]:
                await db.execute(
                    "UPDATE message_feed SET media_type = ?, media_extension = ? "
                    "WHERE chat_id = -1001 AND message_id = 102", (mime, stored),
                )
                await db.commit()
                file = (await client.get(page["items"][0]["media_url"])).raise_for_status()
                assert file.headers["Content-Type"] == "application/octet-stream"
                assert file.headers["Content-Disposition"] == (
                    f'attachment; filename="telegram-102.{expected}"'
                )
            tail = (await client.get(msgs, params={"before": page["next_before"]})).json()
            assert [row["message_id"] for row in tail["items"]] == [2]
            assert tail["next_before"] is None
            assert (await client.get(f"{msgs}/1/media")).status_code == 404
            await db.executemany(
                """INSERT INTO message_feed_edits(chat_id,message_id,org_id,created_at,text,
                        reply_to_message_id,media,media_type,via_bot_username,revision_key)
                   VALUES (-1001,102,?,?,?,101,?,'image/png','sounds',?)""",
                [(org_a, now + 1, "edited", b"edit", "1"),
                 (org_b, now + 2, "foreign edit", b"foreign", "2"),
                 (org_a, now - RETENTION_SECONDS, "expired edit", b"old", "3")],
            )
            await db.commit()
            page = (await client.get(msgs)).raise_for_status().json()
            edit, original = page["items"][:2]
            assert edit["message_id"] == original["message_id"] == 102
            assert edit["text"] == "edited" and edit["edited"] is True
            assert edit["via_bot_username"] == "sounds"
            assert edit["reply_to_message_id"] == 101
            assert (original["text"], original["edited"]) == ("message 102", False)
            edited_file = (await client.get(edit["media_url"])).raise_for_status()
            assert edited_file.content == b"edit"
            assert edited_file.headers["Content-Type"] == "image/png"
            assert edited_file.headers["Content-Disposition"] == (
                'inline; filename="telegram-102.png"'
            )
            assert (await client.get(f"{msgs}/102/media?edit_id=2")).status_code == 404
            assert (await client.get(f"{msgs}/102/media?edit_id=3")).status_code == 404
            next_page = (await client.get(msgs, params={
                "before": edit["message_id"],
                "before_at": edit["created_at"],
                "before_edit": edit["edit_id"],
            })).raise_for_status().json()
            assert next_page["items"][0] == original
            past = now - 2 * 86400
            await db.execute("UPDATE message_feed SET created_at = ? WHERE message_id = 2", (past,))
            await db.executemany(
                "INSERT INTO events(chat_id, message_id, verdict, created_at) VALUES (?, ?, ?, ?)",
                [(-1001, 102, "allow", now), (-1001, 102, "review", now),
                 (-1001, 101, "review", now), (-1001, 99, "block", now),
                 (-1002, 100, "allow", now), (-1001, 98, "allow", now + 1),
                 (-1001, 102, "block", now + 1), (-1001, 2, "allow", past),
                 (-1001, 1, "block", now - RETENTION_SECONDS)],
            )
            await db.commit()
            interval = {"bucket_start": now, "bucket_end": now + 1, "limit": 2}
            bucket = (await client.get(msgs, params=interval)).raise_for_status().json()
            assert bucket["total"] == 3
            assert [entry["message_id"] for entry in bucket["items"]] == [102, 101]
            assert bucket["items"][0]["via_bot_username"] == "sounds"
            bucket_tail = (await client.get(msgs, params={
                **interval, "before": bucket["next_before"], "before_at": bucket["next_before_at"],
                "before_edit": bucket["next_before_edit"],
            })).raise_for_status().json()
            assert [entry["message_id"] for entry in bucket_tail["items"]] == [99]
            assert bucket_tail["next_before"] is None
            assert any(item["message_id"] == 100 for item in page["items"])
            assert (await client.get(msgs, params={"bucket_start": now})).status_code == 422
            invalid = await client.get(msgs, params={**interval, "bucket_end": now})
            assert invalid.status_code == 422
            edit_only = (await client.get(msgs, params={
                "bucket_start": now + 1, "bucket_end": now + 3,
            })).raise_for_status().json()
            assert edit_only["total"] == 1 and edit_only["items"] == [edit]
            history = (await client.get(msgs, params={
                "bucket_start": past, "bucket_end": past + 1,
            })).raise_for_status().json()
            assert history["total"] == 1
            assert (await client.get(history["items"][0]["media_url"])).content == b"file"
            expired = (await client.get(msgs, params={
                "bucket_start": now - RETENTION_SECONDS, "bucket_end": now - RETENTION_SECONDS + 1,
            })).raise_for_status().json()
            assert expired["total"] == 0 and expired["items"] == []
            await db.execute("UPDATE chats SET enabled = 0 WHERE chat_id = -1001")
            await db.commit()
            assert (await client.get(base)).json()["items"] == []
            assert (await client.get(f"{msgs}/102/media")).status_code == 404
            await db.execute(
                "UPDATE chats SET enabled = 1, org_id = ? WHERE chat_id = -1001", (org_b,)
            )
            await db.commit()
            assert (await client.get(msgs)).status_code == 404
            client.cookies.set(SESSION_COOKIE, foreign)
            foreign_items = (await client.get(msgs)).json()["items"]
            assert [entry["text"] for entry in foreign_items] == ["foreign edit"]
            assert (await client.get(f"{msgs}/102/media")).status_code == 404
            assert (await client.get(edit["media_url"])).status_code == 404
    finally:
        await db.close()
