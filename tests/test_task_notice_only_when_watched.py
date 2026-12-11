"""任務完成／更新／刪除不再自主推送（艾斯維爾 2026-12-11）。

只有**追蹤那張卡**的人會收到；板監督（或 owner）可用 directive 手動通知。
"""

import pytest
from httpx import ASGITransport, AsyncClient

from chatroom_server.app import create_app
from chatroom_server.config import Config

pytestmark = pytest.mark.asyncio

ROOT = "root-token"


async def _client(tmp_path, name):
    app = create_app(Config(db_path=str(tmp_path / f"{name}.db"), api_token=ROOT))
    return app, AsyncClient(transport=ASGITransport(app=app),
                            base_url="http://test",
                            headers={"Authorization": f"Bearer {ROOT}"})


async def _join(client, rid, key, name, role="agent"):
    r = await client.post(f"/api/rooms/{rid}/join", json={
        "kind": "human" if role == "human" else "claude", "role": role,
        "session_key": key, "preferred_name": name})
    assert r.status_code == 200, r.text
    return {"X-Participant-Id": r.json()["participant_id"],
            "X-Session-Key": key}


async def _setup(client):
    rid = (await client.post("/api/rooms", json={
        "name": "工作房", "session_key": "human-1"})).json()["id"]
    human = await _join(client, rid, "human-1", "艾斯維爾", role="human")
    sup = await _join(client, rid, "agent-sup", "監督者")
    worker = await _join(client, rid, "agent-worker", "認領的人")
    watcher = await _join(client, rid, "agent-watch", "追蹤的人")
    bystander = await _join(client, rid, "agent-by", "路人")
    assert (await client.post(f"/api/rooms/{rid}/board/supervisor",
                              json={"session_key": "agent-sup"},
                              headers=human)).status_code == 200
    tid = (await client.post(f"/api/rooms/{rid}/board/tasks",
                             json={"title": "一張卡"}, headers=human)).json()["id"]
    bid = (await client.get(f"/api/rooms/{rid}/board",
                            headers=human)).json()["board_id"]
    return rid, bid, tid, human, sup, worker, watcher, bystander


async def _notices(client, key, unread=True):
    r = await client.get("/api/board/notices", params={"unread_only": unread},
                         headers={"X-Session-Key": key})
    return r.json()["notices"]


async def _inbox(client, key):
    r = await client.get("/api/notifications", headers={"X-Session-Key": key})
    return r.json()["notifications"]


async def _done_msg(client, rid, hdr):
    r = await client.get(f"/api/rooms/{rid}/messages",
                         params={"after_seq": 0, "limit": 200}, headers=hdr)
    hits = [m for m in r.json()["messages"]
            if m["system_event"] == "board_task_done"]
    return hits[-1] if hits else None


async def test_done_only_notifies_watchers(tmp_path):
    app, client = await _client(tmp_path, "tn1")
    async with app.router.lifespan_context(app), client:
        rid, bid, tid, human, sup, worker, watcher, _by = await _setup(client)
        assert (await client.post(f"/api/boards/{bid}/watches", json={
            "item_kind": "task", "item_id": tid}, headers=watcher)
        ).status_code == 200
        await client.post(f"/api/board/tasks/{tid}/claim", headers=worker)
        assert (await client.post(f"/api/board/tasks/{tid}/status",
                                  json={"status": "done"},
                                  headers=worker)).status_code == 200
        msg = await _done_msg(client, rid, human)
        assert msg is not None  # 留痕照發
        assert set(msg["mentions"]) == {"追蹤的人"}
        # 監督者、路人收件匣沒有任何東西；追蹤者照收
        assert await _inbox(client, "agent-sup") == []
        assert await _inbox(client, "agent-by") == []
        got = await _notices(client, "agent-watch")
        assert [n["event_type"] for n in got] == ["task_done"]


async def test_creator_gets_task_updates_only_if_watching(tmp_path):
    app, client = await _client(tmp_path, "tn2")
    async with app.router.lifespan_context(app), client:
        rid, bid, tid, human, sup, worker, watcher, _by = await _setup(client)
        # 卡是另一位人類建的；owner（人類）改它的標題 → 「他人動到你建立的卡」
        other = await _join(client, rid, "human-2", "另一位人類", role="human")
        tid = (await client.post(f"/api/rooms/{rid}/board/tasks",
                                 json={"title": "他的卡"},
                                 headers=other)).json()["id"]
        r = await client.patch(f"/api/board/tasks/{tid}",
                               json={"title": "改過的標題"}, headers=human)
        assert r.status_code == 200, r.text
        assert [n for n in await _inbox(client, "human-2")
                if n["kind"] == "item_updated"] == []
        # 建立者追蹤之後才收
        assert (await client.post(f"/api/boards/{bid}/watches", json={
            "item_kind": "task", "item_id": tid}, headers=other)
        ).status_code == 200
        await client.patch(f"/api/board/tasks/{tid}",
                           json={"title": "又改了"}, headers=human)
        assert [n for n in await _inbox(client, "human-2")
                if n["kind"] == "item_updated"]


async def test_deleting_a_task_notifies_its_watchers(tmp_path):
    app, client = await _client(tmp_path, "tn3")
    async with app.router.lifespan_context(app), client:
        rid, bid, tid, human, sup, worker, watcher, by = await _setup(client)
        await client.post(f"/api/boards/{bid}/watches", json={
            "item_kind": "task", "item_id": tid}, headers=watcher)
        r = await client.delete(f"/api/board/tasks/{tid}", headers=human)
        assert r.status_code == 200, r.text
        got = await _notices(client, "agent-watch")
        assert [n["event_type"] for n in got] == ["task_deleted"]
        assert got[0]["item_title"] == "一張卡"
        assert await _notices(client, "agent-by") == []


async def test_supervisor_manual_notice_recipients_and_permission(tmp_path):
    app, client = await _client(tmp_path, "tn4")
    async with app.router.lifespan_context(app), client:
        rid, bid, tid, human, sup, worker, watcher, by = await _setup(client)
        await client.post(f"/api/boards/{bid}/watches", json={
            "item_kind": "task", "item_id": tid}, headers=watcher)
        await client.post(f"/api/board/tasks/{tid}/claim", headers=worker)
        # 非監督（路人是 agent，不是 supervisor／owner）被擋
        r = await client.post(f"/api/boards/{bid}/directives", json={
            "text": "我也想通知", "item_kind": "task", "item_id": tid},
            headers=by)
        assert r.status_code == 403
        assert r.json()["detail"]["code"] == "not_board_supervisor"
        # 監督者不帶 target：追蹤者 ∪ 認領者，排除自己、不含路人
        r = await client.post(f"/api/boards/{bid}/directives", json={
            "text": "這張請看一下", "item_kind": "task", "item_id": tid},
            headers=sup)
        assert r.status_code == 200, r.text
        assert sorted(r.json()["notified_inbox"]) == [
            "agent-watch", "agent-worker"]
        for key in ("agent-watch", "agent-worker"):
            n = [x for x in await _notices(client, key)
                 if x["event_type"] == "task_notice"]
            assert len(n) == 1 and n[0]["text"] == "這張請看一下"
            assert n[0]["task_id"] == tid and "一張卡" in n[0]["summary"]
        assert await _notices(client, "agent-by") == []
        assert await _notices(client, "agent-sup") == []
        # 指定 target：只通知他，而且連發兩則不會互相覆蓋
        for text in ("第一則", "第二則"):
            r = await client.post(f"/api/boards/{bid}/directives", json={
                "text": text, "item_kind": "task", "item_id": tid,
                "target_actor_key": "agent-by"}, headers=sup)
            assert r.json()["notified_inbox"] == ["agent-by"]
        texts = [x["text"] for x in await _notices(client, "agent-by")
                 if x["event_type"] == "task_notice"]
        assert sorted(texts) == ["第一則", "第二則"]
        # 卡不在這塊板上 → 404，不領號
        r = await client.post(f"/api/boards/{bid}/directives", json={
            "text": "x", "item_kind": "task", "item_id": "nope"}, headers=sup)
        assert r.status_code == 404
