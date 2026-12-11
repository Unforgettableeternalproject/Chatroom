"""v1.3.0：人類按表情通知 agent、問題代答與列表保留、gemini kind。"""

import json
import urllib.parse
from datetime import datetime, timedelta, timezone

import pytest
from httpx import ASGITransport, AsyncClient

from chatroom_server.app import create_app
from chatroom_server.config import Config
from chatroom_server.db import DATA_VERSION, open_db

pytestmark = pytest.mark.asyncio

THUMB, EYES = "\U0001F44D", "\U0001F440"


async def _make(tmp_path, name):
    app = create_app(Config(db_path=str(tmp_path / f"{name}.db"), api_token="",
                            log_dir=str(tmp_path / "logs")))
    return app, AsyncClient(transport=ASGITransport(app=app),
                            base_url="http://test")


def _pid(p):
    return {"X-Participant-Id": p["participant_id"]}


async def _join(client, room_id, key, name, role="human", kind="human"):
    return (await client.post(
        f"/api/rooms/{room_id}/join",
        json={"kind": kind, "session_key": key, "preferred_name": name,
              "role": role})).json()


async def _setup(client):
    room_id = (await client.post(
        "/api/rooms", json={"name": "房", "session_key": "owner"})).json()["id"]
    alice = await _join(client, room_id, "owner", "Alice")
    bob = await _join(client, room_id, "bob-k", "Bob")
    bot = await _join(client, room_id, "bot-k", "Bot", role="agent",
                      kind="claude")
    return room_id, alice, bob, bot


def _rx(mid, emoji):
    return f"/api/messages/{mid}/reactions/{urllib.parse.quote(emoji)}"


async def _notices(client, key, unread_only=True):
    return (await client.get(
        "/api/board/notices",
        params={"session_key": key, "unread_only": unread_only})).json()


async def _timeline_len(client, room_id, viewer):
    r = await client.get(f"/api/rooms/{room_id}/messages", headers=_pid(viewer))
    return len(r.json()["messages"])


# ---------- 表情通知 ----------

async def test_human_reaction_notifies_agent_author_without_timeline_message(
        tmp_path):
    app, client = await _make(tmp_path, "rn1")
    async with client:
        async with app.router.lifespan_context(app):
            room_id, alice, bob, bot = await _setup(client)
            m = (await client.post(
                f"/api/rooms/{room_id}/messages",
                json={"content": "方案 A 已經做完了"},
                headers=_pid(bot))).json()
            before = await _timeline_len(client, room_id, alice)
            r = await client.put(_rx(m["id"], THUMB), headers=_pid(alice))
            assert r.json()["changed"] is True
            assert await _timeline_len(client, room_id, alice) == before

            n = (await _notices(client, "bot-k"))["notices"]
            assert len(n) == 1
            assert n[0]["event_type"] == "reaction"
            assert n[0]["message_id"] == m["id"]
            assert n[0]["emoji"] == THUMB
            assert n[0]["actor_name"] == "Alice"
            assert "方案 A" in n[0]["item_title"]
            assert "Alice" in n[0]["summary"] and THUMB in n[0]["summary"]
            # 統一收件匣也看得到
            inbox = (await client.get(
                "/api/notifications",
                headers={"X-Session-Key": "bot-k"})).json()
            assert inbox["unread_count"] == 1
            assert inbox["notifications"][0]["kind"] == "reaction"


async def test_replace_merges_and_remove_and_same_emoji_do_not_notify(tmp_path):
    app, client = await _make(tmp_path, "rn2")
    async with client:
        async with app.router.lifespan_context(app):
            room_id, alice, bob, bot = await _setup(client)
            m = (await client.post(
                f"/api/rooms/{room_id}/messages", json={"content": "完成"},
                headers=_pid(bot))).json()
            await client.put(_rx(m["id"], THUMB), headers=_pid(alice))
            # 同表情再按：不是 changed，不新增
            await client.put(_rx(m["id"], THUMB), headers=_pid(alice))
            assert len((await _notices(client, "bot-k"))["notices"]) == 1
            # 替換：合併窗內併成同一筆，count 遞增，emoji 換成最新
            await client.put(_rx(m["id"], EYES), headers=_pid(alice))
            n = (await _notices(client, "bot-k"))["notices"]
            assert len(n) == 1 and n[0]["count"] == 2 and n[0]["emoji"] == EYES
            # 取消：不通知
            await client.delete(_rx(m["id"], EYES), headers=_pid(alice))
            n2 = (await _notices(client, "bot-k"))["notices"]
            assert n2[0]["count"] == 2


async def test_reaction_on_human_message_or_by_agent_does_not_notify(tmp_path):
    app, client = await _make(tmp_path, "rn3")
    async with client:
        async with app.router.lifespan_context(app):
            room_id, alice, bob, bot = await _setup(client)
            hm = (await client.post(
                f"/api/rooms/{room_id}/messages", json={"content": "嗨"},
                headers=_pid(alice))).json()
            # agent 按人類訊息、人類按人類訊息：沒有 agent 作者可通知
            await client.put(_rx(hm["id"], EYES), headers=_pid(bot))
            await client.put(_rx(hm["id"], THUMB), headers=_pid(bob))
            assert (await _notices(client, "bot-k"))["notices"] == []
            assert (await _notices(client, "owner"))["notices"] == []


# ---------- 代答 ----------

async def _ask(client, room_id, bot, target, **extra):
    r = await client.post(
        f"/api/rooms/{room_id}/questions",
        json={"prompt": "要用哪個方案？",
              "target_participant_id": target["participant_id"], **extra},
        headers=_pid(bot))
    assert r.status_code == 200, r.text
    return r.json()["id"]


async def test_other_human_can_answer_as_proxy_and_agent_cannot(tmp_path):
    app, client = await _make(tmp_path, "pa1")
    async with client:
        async with app.router.lifespan_context(app):
            room_id, alice, bob, bot = await _setup(client)
            bot2 = await _join(client, room_id, "bot2-k", "Bot2",
                               role="agent", kind="codex")
            qid = await _ask(client, room_id, bot, alice)
            r = await client.post(
                f"/api/questions/{qid}/answer",
                json={"kind": "free_text", "answer": "我替他答"},
                headers=_pid(bot2))
            assert r.status_code == 403
            r = await client.post(
                f"/api/questions/{qid}/answer",
                json={"kind": "free_text", "answer": "選 A"},
                headers=_pid(bob))
            assert r.status_code == 200, r.text
            assert r.json()["is_proxy"] is True
            qs = (await client.get(f"/api/rooms/{room_id}/questions",
                                   headers=_pid(bot))).json()["questions"]
            q = next(x for x in qs if x["id"] == qid)
            assert q["status"] == "answered"
            assert q["answered_by"] == bob["participant_id"]
            assert q["answered_by_name"] == "Bob"
            assert q["is_proxy"] is True
            assert q["target_name"] == "Alice" and q["asker_name"] == "Bot"
            msgs = (await client.get(f"/api/rooms/{room_id}/messages",
                                     headers=_pid(bot))).json()["messages"]
            receipt = [m for m in msgs if m.get("system_event")
                       == "question_answered"][-1]["content"]
            assert "代答" in receipt and "Bob" in receipt and "Alice" in receipt


async def test_target_answer_is_not_proxy(tmp_path):
    app, client = await _make(tmp_path, "pa2")
    async with client:
        async with app.router.lifespan_context(app):
            room_id, alice, bob, bot = await _setup(client)
            qid = await _ask(client, room_id, bot, alice)
            r = await client.post(
                f"/api/questions/{qid}/answer",
                json={"kind": "free_text", "answer": "好"}, headers=_pid(alice))
            assert r.json()["is_proxy"] is False
            q = (await client.get(f"/api/questions/{qid}")).json()["question"]
            assert q["answered_by"] == alice["participant_id"]
            assert q["answered_by_name"] == "Alice" and q["is_proxy"] is False


async def test_list_all_drops_old_resolved_but_keeps_pending(tmp_path):
    app, client = await _make(tmp_path, "pa3")
    async with client:
        async with app.router.lifespan_context(app):
            room_id, alice, bob, bot = await _setup(client)
            q_old = await _ask(client, room_id, bot, alice)
            q_new = await _ask(client, room_id, bot, alice)
            q_pend = await _ask(client, room_id, bot, alice)
            q_exp = await _ask(client, room_id, bot, alice)
            for q in (q_old, q_new):
                await client.post(f"/api/questions/{q}/answer",
                                  json={"kind": "free_text", "answer": "ok"},
                                  headers=_pid(alice))
            db = app.state.db
            old = (datetime.now(timezone.utc) - timedelta(hours=25)).isoformat()
            await db.execute("UPDATE question SET resolved_at=? WHERE id=?",
                             (old, q_old))
            # 即時判定的逾時：沒有 resolved_at，以 expires_at 為準
            await db.execute(
                "UPDATE question SET expires_at=? WHERE id=?", (old, q_exp))
            await db.commit()
            for params in ({}, {"status": "all"}):
                qs = (await client.get(f"/api/rooms/{room_id}/questions",
                                       params=params,
                                       headers=_pid(bot))).json()["questions"]
                ids = {x["id"] for x in qs}
                assert ids == {q_new, q_pend}, params
            # 24 小時內的逾時仍列出，且有可比較的 resolved_at
            recent = (datetime.now(timezone.utc)
                      - timedelta(minutes=5)).isoformat()
            await db.execute(
                "UPDATE question SET expires_at=? WHERE id=?", (recent, q_exp))
            await db.commit()
            qs = (await client.get(f"/api/rooms/{room_id}/questions",
                                   headers=_pid(bot))).json()["questions"]
            e = next(x for x in qs if x["id"] == q_exp)
            assert e["status"] == "expired" and e["resolved_at"] == recent


async def test_migration_14_backfills_answered_by_and_is_idempotent(tmp_path):
    path = str(tmp_path / "mig.db")
    # 以現成 app 建立資料，再把版次退回 13 模擬舊庫
    app = create_app(Config(db_path=path, api_token="",
                            log_dir=str(tmp_path / "logs")))
    async with AsyncClient(transport=ASGITransport(app=app),
                           base_url="http://test") as client:
        async with app.router.lifespan_context(app):
            room_id, alice, bob, bot = await _setup(client)
            qid = await _ask(client, room_id, bot, alice)
            await client.post(f"/api/questions/{qid}/answer",
                              json={"kind": "free_text", "answer": "好"},
                              headers=_pid(alice))
            # 真的舊庫：沒有 answered_by 這個欄位（正式 DB 升級時的樣子）
            await app.state.db.execute(
                "ALTER TABLE question DROP COLUMN answered_by")
            await app.state.db.execute("PRAGMA user_version=13")
            await app.state.db.commit()
    db = await open_db(path)
    row = await (await db.execute(
        "SELECT answered_by, target_id FROM question")).fetchone()
    assert row["answered_by"] == row["target_id"]
    assert (await (await db.execute("PRAGMA user_version")).fetchone())[0] \
        == DATA_VERSION == 14
    await db.close()
    db = await open_db(path)  # 再開一次不出錯
    await db.close()


# ---------- gemini kind ----------

async def test_gemini_kind_can_join(tmp_path):
    app, client = await _make(tmp_path, "gm")
    async with client:
        async with app.router.lifespan_context(app):
            room_id = (await client.post(
                "/api/rooms",
                json={"name": "房", "session_key": "owner"})).json()["id"]
            r = await client.post(
                f"/api/rooms/{room_id}/join",
                json={"kind": "gemini", "session_key": "gemini-abc",
                      "preferred_name": "G", "role": "agent"})
            assert r.status_code == 200, r.text


async def test_reaction_survives_a_failing_notice_write(tmp_path):
    """通知寫入失敗不能讓表情 API 500，表情本身要照常儲存。"""
    app, client = await _make(tmp_path, "rn_fail")
    async with client:
        async with app.router.lifespan_context(app):
            room_id, alice, bob, bot = await _setup(client)
            m = (await client.post(
                f"/api/rooms/{room_id}/messages", json={"content": "完成"},
                headers=_pid(bot))).json()
            await app.state.db.execute("DROP TABLE notification")
            await app.state.db.commit()
            r = await client.put(_rx(m["id"], THUMB), headers=_pid(alice))
            assert r.status_code == 200, r.text
            assert r.json()["changed"] is True
            msgs = (await client.get(
                f"/api/rooms/{room_id}/messages",
                params={"include_reactions": "true"},
                headers=_pid(alice))).json()["messages"]
            mine = next(x for x in msgs if x["id"] == m["id"])
            assert any(x["emoji"] == THUMB for x in mine["reactions"])
