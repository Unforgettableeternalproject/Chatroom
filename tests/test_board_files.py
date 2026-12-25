"""板的檔案庫（board files，DATA_VERSION 15，Chatroom 1.3.1）。

一塊板「用過哪些檔」要記得住：素材從階段卸除後仍留在檔案庫，可以再掛到別的
階段。守的是：

- `add_stage_file` upsert、卸除／刪階段不動檔案庫
- 重用放寬一處（來源房已解除掛接、但檔在這塊板的檔案庫裡），別塊板的不算
- 檔案庫是板層級：登記與改名／備註／隱藏不受週期凍結限制，重新掛回階段仍受限
- 每次變動推進 board_seq 並留 event（不發通知），讓只做增量讀的 agent 看得到
- 刪附件列／實體的每一條路徑都與 `board_file` 對得起來（外鍵、孤兒回收、刪房、刪板）
- 遷移 14 → 15 回填
"""

import json
from pathlib import Path

import aiosqlite
import pytest
from httpx import ASGITransport, AsyncClient

from chatroom_server.app import create_app
from chatroom_server.config import Config
from chatroom_server.db import DATA_VERSION, open_db

pytestmark = pytest.mark.asyncio

ROOT = "root-token"


async def _client(tmp_path, name, **kw):
    cfg = Config(db_path=str(tmp_path / f"{name}.db"), api_token=ROOT, **kw)
    app = create_app(cfg)
    return app, AsyncClient(transport=ASGITransport(app=app),
                            base_url="http://test",
                            headers={"Authorization": f"Bearer {ROOT}"})


async def _room(client, name="房", session_key="human-a"):
    return (await client.post("/api/rooms", json={
        "name": name, "session_key": session_key})).json()["id"]


async def _join(client, rid, session_key, name, role="agent"):
    kind = "human" if role == "human" else "claude"
    r = await client.post(f"/api/rooms/{rid}/join", json={
        "kind": kind, "role": role, "session_key": session_key,
        "preferred_name": name})
    assert r.status_code == 200, r.text
    return {"X-Participant-Id": r.json()["participant_id"],
            "X-Session-Key": session_key}


async def _upload(client, rid, hdr, content=b"screenshot", name="a.png"):
    r = await client.post(f"/api/rooms/{rid}/attachments",
                          files={"file": (name, content, "image/png")},
                          headers={"X-Participant-Id": hdr["X-Participant-Id"]})
    assert r.status_code == 200, r.text
    return r.json()["id"]


async def _stage(client, rid, hdr):
    """建第一張卡（順便長出板與「未分類」階段），回 (board_id, checklist_id)。"""
    r = await client.post(f"/api/rooms/{rid}/board/tasks",
                          json={"title": "第一張卡"}, headers=hdr)
    assert r.status_code == 200, r.text
    bid = (await client.get(f"/api/rooms/{rid}/board",
                            headers=hdr)).json()["board_id"]
    body = (await client.get(f"/api/boards/{bid}", headers=hdr)).json()
    return bid, body["checklists"][0]["id"]


async def _setup(client):
    rid = await _room(client)
    hdr = await _join(client, rid, "human-a", "艾斯維爾", role="human")
    bid, cid = await _stage(client, rid, hdr)
    return rid, hdr, bid, cid


async def _second_room(client, bid, name="房B"):
    """再開一間房並掛到同一塊板。回 (room_id, hdr)。"""
    rid = await _room(client, name=name)
    hdr = await _join(client, rid, "human-a", "艾斯維爾", role="human")
    r = await client.post(f"/api/boards/{bid}/rooms/{rid}", headers=hdr)
    assert r.status_code == 200, r.text
    return rid, hdr


async def _stage_add(client, bid, cid, aid, hdr, note=""):
    return await client.post(f"/api/boards/{bid}/checklists/{cid}/files",
                             json={"attachment_id": aid, "note": note},
                             headers=hdr)


async def _lib(client, bid, hdr, **params):
    r = await client.get(f"/api/boards/{bid}/files", params=params,
                         headers=hdr)
    assert r.status_code == 200, r.text
    return r.json()["files"]


async def _seq_and_events(app, bid):
    db = app.state.db
    seq = (await (await db.execute(
        "SELECT board_seq FROM board WHERE id=?", (bid,))).fetchone()
    )["board_seq"]
    rows = await (await db.execute(
        "SELECT board_seq, event_type, item_kind, item_id, payload_json"
        " FROM board_event WHERE board_id=?", (bid,))).fetchall()
    return seq, {r["board_seq"]: r for r in rows}


def _blobs(db_path: Path) -> list[Path]:
    root = db_path.parent / "attachments"
    return [p for sub in root.iterdir() if sub.is_dir()
            for p in sub.iterdir() if p.is_file()]


# ── upsert 與卸除後仍在庫 ─────────────────────────────────────────────

async def test_stage_add_upserts_and_removal_keeps_the_file(tmp_path):
    app, client = await _client(tmp_path, "upsert")
    async with client, app.router.lifespan_context(app):
        rid, hdr, bid, cid = await _setup(client)
        assert await _lib(client, bid, hdr) == []
        aid = await _upload(client, rid, hdr)

        r = await _stage_add(client, bid, cid, aid, hdr, note="登入頁")
        assert r.status_code == 200, r.text
        fid = r.json()["file"]["id"]

        lib = await _lib(client, bid, hdr)
        assert [f["attachment_id"] for f in lib] == [aid]
        f = lib[0]
        assert f["filename"] == "a.png" and f["mime"] == "image/png"
        assert f["size"] == len(b"screenshot")
        assert f["display_name"] == "" and f["note"] == ""
        assert f["hidden"] is False and f["reusable"] is True
        assert f["added_by"] == "human-a" and f["added_by_name"] == "艾斯維爾"
        assert f["first_added_at"] == f["last_used_at"]
        assert f["stages"] == [{"checklist_id": cid, "title": "未分類",
                                "file_id": fid}]
        assert f["source_room"] == {
            "id": rid, "name": "房", "status": "active", "archived": False,
            "visibility": "public", "attached": True}

        # 卸除：階段沒了，檔案庫還在，stages 變空
        r = await client.delete(
            f"/api/boards/{bid}/checklists/{cid}/files/{fid}", headers=hdr)
        assert r.status_code == 200, r.text
        lib = await _lib(client, bid, hdr)
        assert [x["attachment_id"] for x in lib] == [aid]
        assert lib[0]["stages"] == []

        # 再掛回：last_used_at 更新、first_added_at 不動、仍只有一列
        first = lib[0]["first_added_at"]
        r = await _stage_add(client, bid, cid, aid, hdr)
        assert r.status_code == 200, r.text
        lib = await _lib(client, bid, hdr)
        assert len(lib) == 1
        assert lib[0]["first_added_at"] == first
        assert lib[0]["last_used_at"] > first
        assert len(lib[0]["stages"]) == 1


async def test_deleting_the_stage_keeps_the_file_in_the_library(tmp_path):
    app, client = await _client(tmp_path, "stage_gone")
    async with client, app.router.lifespan_context(app):
        rid, hdr, bid, cid = await _setup(client)
        aid = await _upload(client, rid, hdr)
        await _stage_add(client, bid, cid, aid, hdr)
        r = await client.delete(f"/api/board/checklists/{cid}", headers=hdr)
        assert r.status_code == 200, r.text
        lib = await _lib(client, bid, hdr)
        assert [f["attachment_id"] for f in lib] == [aid]
        assert lib[0]["stages"] == []


# ── POST 登記 ────────────────────────────────────────────────────────

async def test_register_is_idempotent_and_checks_the_room(tmp_path):
    app, client = await _client(tmp_path, "register")
    async with client, app.router.lifespan_context(app):
        rid, hdr, bid, cid = await _setup(client)
        aid = await _upload(client, rid, hdr)
        seq0 = (await _seq_and_events(app, bid))[0]

        r = await client.post(f"/api/boards/{bid}/files",
                              json={"attachment_id": aid}, headers=hdr)
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["created"] is True and body["board_seq"] == seq0 + 1
        assert body["file"]["attachment_id"] == aid
        assert body["file"]["stages"] == []

        # 冪等：不領號、不記事件、回現況
        again = await client.post(f"/api/boards/{bid}/files",
                                  json={"attachment_id": aid}, headers=hdr)
        assert again.status_code == 200, again.text
        assert again.json()["created"] is False
        assert again.json()["board_seq"] is None
        assert again.json()["file"]["attachment_id"] == aid
        assert (await _seq_and_events(app, bid))[0] == seq0 + 1
        assert len(await _lib(client, bid, hdr)) == 1

        # 別間房的附件：房檢查與 add_stage_file 同一個 code
        other = await _room(client, name="別間", session_key="human-b")
        ohdr = await _join(client, other, "human-b", "別人", role="human")
        alien = await _upload(client, other, ohdr, content=b"zz", name="b.png")
        r = await client.post(f"/api/boards/{bid}/files",
                              json={"attachment_id": alien}, headers=hdr)
        assert r.status_code == 400, r.text
        assert r.json()["detail"]["code"] == "stage_file_room_mismatch"

        r = await client.post(f"/api/boards/{bid}/files",
                              json={"attachment_id": "nope"}, headers=hdr)
        assert r.status_code == 404, r.text
        assert r.json()["detail"]["code"] == "attachment_not_found"
        assert len(await _lib(client, bid, hdr)) == 1


# ── PATCH 與 hidden ─────────────────────────────────────────────────

async def test_patch_fields_hidden_default_and_noop(tmp_path):
    app, client = await _client(tmp_path, "patch")
    async with client, app.router.lifespan_context(app):
        rid, hdr, bid, cid = await _setup(client)
        a1 = await _upload(client, rid, hdr, content=b"one", name="one.png")
        a2 = await _upload(client, rid, hdr, content=b"two", name="two.png")
        for a in (a1, a2):
            await client.post(f"/api/boards/{bid}/files",
                              json={"attachment_id": a}, headers=hdr)
        url = f"/api/boards/{bid}/files/{a1}"

        r = await client.patch(url, json={"display_name": "  登入頁  ",
                                          "note": " 第三版 "}, headers=hdr)
        assert r.status_code == 200, r.text
        assert r.json()["changed"] is True
        f = r.json()["file"]
        assert f["display_name"] == "登入頁" and f["note"] == "第三版"
        assert f["filename"] == "one.png"      # 原檔名不動
        assert f["hidden"] is False

        # 隱藏：預設清單不含，include_hidden=1 才含
        r = await client.patch(url, json={"hidden": True}, headers=hdr)
        assert r.status_code == 200 and r.json()["file"]["hidden"] is True
        assert [x["attachment_id"] for x in await _lib(client, bid, hdr)] \
            == [a2]
        both = await _lib(client, bid, hdr, include_hidden=1)
        assert {x["attachment_id"] for x in both} == {a1, a2}

        # 取消隱藏、清掉名稱
        r = await client.patch(url, json={"hidden": False, "display_name": ""},
                               headers=hdr)
        assert r.json()["file"]["hidden"] is False
        assert r.json()["file"]["display_name"] == ""

        # 值沒變：不領號、不記事件
        seq, events = await _seq_and_events(app, bid)
        r = await client.patch(url, json={"note": "第三版"}, headers=hdr)
        assert r.status_code == 200 and r.json()["changed"] is False
        assert r.json()["board_seq"] is None
        assert (await _seq_and_events(app, bid))[0] == seq

        # 不帶欄位／帶 null／太長／不存在
        for bad in ({}, {"note": None}):
            r = await client.patch(url, json=bad, headers=hdr)
            assert r.status_code == 422, r.text
            assert r.json()["detail"]["code"] == "board_file_patch_empty"
        r = await client.patch(url, json={"note": "字" * 501}, headers=hdr)
        assert r.status_code == 422, r.text
        r = await client.patch(url, json={"display_name": "字" * 501},
                               headers=hdr)
        assert r.status_code == 422, r.text
        ok = await client.patch(url, json={"note": "字" * 500}, headers=hdr)
        assert ok.status_code == 200, ok.text
        r = await client.patch(f"/api/boards/{bid}/files/nope",
                               json={"note": "x"}, headers=hdr)
        assert r.status_code == 404, r.text
        assert r.json()["detail"]["code"] == "board_file_not_found"


async def test_writer_rule_viewer_cannot_write_but_can_read(tmp_path):
    app, client = await _client(tmp_path, "perm")
    async with client, app.router.lifespan_context(app):
        rid, hdr, bid, cid = await _setup(client)
        aid = await _upload(client, rid, hdr)
        await client.post(f"/api/boards/{bid}/files",
                          json={"attachment_id": aid}, headers=hdr)
        r = await client.post(f"/api/boards/{bid}/members", headers=hdr,
                              json={"actor_key": "claude-v", "role": "viewer"})
        assert r.status_code == 200, r.text
        viewer = {"X-Session-Key": "claude-v"}

        assert len(await _lib(client, bid, viewer)) == 1
        w = await client.post(f"/api/boards/{bid}/files",
                              json={"attachment_id": aid}, headers=viewer)
        assert w.status_code == 403, w.text
        assert w.json()["detail"]["code"] == "board_read_only"
        w = await client.patch(f"/api/boards/{bid}/files/{aid}",
                               json={"hidden": True}, headers=viewer)
        assert w.status_code == 403, w.text

        stranger = {"X-Session-Key": "claude-nobody"}
        r = await client.get(f"/api/boards/{bid}/files", headers=stranger)
        assert r.status_code == 403, r.text

        # 板已收尾（唯讀）：板層規則照舊擋
        await app.state.db.execute(
            "UPDATE board SET outcome='completed' WHERE id=?", (bid,))
        await app.state.db.commit()
        r = await client.patch(f"/api/boards/{bid}/files/{aid}",
                               json={"hidden": True}, headers=hdr)
        assert r.status_code == 409, r.text
        assert r.json()["detail"]["code"] == "board_archived"


# ── 重用放寬 ─────────────────────────────────────────────────────────

async def test_reuse_relaxation_only_for_this_boards_library(tmp_path):
    app, client = await _client(tmp_path, "reuse")
    async with client, app.router.lifespan_context(app):
        rid, hdr, bid, cid = await _setup(client)
        room_b, hdr_b = await _second_room(client, bid)
        in_b = await _upload(client, room_b, hdr_b, content=b"from-b",
                             name="b.png")
        r = await client.post(f"/api/boards/{bid}/files",
                              json={"attachment_id": in_b}, headers=hdr)
        assert r.status_code == 200, r.text
        hidden_one = await _upload(client, room_b, hdr_b, content=b"hid",
                                   name="h.png")
        await client.post(f"/api/boards/{bid}/files",
                          json={"attachment_id": hidden_one}, headers=hdr)
        await client.patch(f"/api/boards/{bid}/files/{hidden_one}",
                           json={"hidden": True}, headers=hdr)
        never = await _upload(client, room_b, hdr_b, content=b"never",
                              name="n.png")           # 沒進檔案庫

        # 別塊板（自己的房、自己的檔案庫）
        other_room = await _room(client, name="別塊板的房", session_key="human-x")
        xhdr = await _join(client, other_room, "human-x", "X", role="human")
        xbid, _xcid = await _stage(client, other_room, xhdr)
        theirs = await _upload(client, other_room, xhdr, content=b"theirs",
                               name="t.png")
        r = await client.post(f"/api/boards/{xbid}/files",
                              json={"attachment_id": theirs}, headers=xhdr)
        assert r.status_code == 200, r.text

        # B 房解除掛接：此後只有檔案庫那條路放行
        r = await client.delete(f"/api/boards/{bid}/rooms/{room_b}",
                                headers=hdr)
        assert r.status_code == 200, r.text

        ok = await _stage_add(client, bid, cid, in_b, hdr)
        assert ok.status_code == 200, ok.text
        ok = await _stage_add(client, bid, cid, hidden_one, hdr)
        assert ok.status_code == 200, "隱藏的檔案庫列也算"

        for aid in (never, theirs):
            bad = await _stage_add(client, bid, cid, aid, hdr)
            assert bad.status_code == 400, bad.text
            assert bad.json()["detail"]["code"] == "stage_file_room_mismatch"
        # 登記走同一條房檢查
        bad = await client.post(f"/api/boards/{bid}/files",
                                json={"attachment_id": never}, headers=hdr)
        assert bad.status_code == 400, bad.text

        lib = {f["attachment_id"]: f for f in
               await _lib(client, bid, hdr, include_hidden=1)}
        assert lib[in_b]["source_room"]["attached"] is False
        assert lib[in_b]["source_room"]["name"] == "房B"
        assert lib[in_b]["reusable"] is True

        # 解除掛接後板成員仍打得開檔案庫裡的檔（只有 session key）
        d = await client.get(f"/api/attachments/{in_b}",
                             headers={"X-Session-Key": "human-a"})
        assert d.status_code == 200, d.text
        assert d.content == b"from-b"
        stranger = await client.get(f"/api/attachments/{in_b}",
                                    headers={"X-Session-Key": "claude-zz"})
        assert stranger.status_code in (401, 403), stranger.text


async def test_archived_source_room_is_flagged(tmp_path):
    app, client = await _client(tmp_path, "archived_src")
    async with client, app.router.lifespan_context(app):
        rid, hdr, bid, cid = await _setup(client)
        room_b, hdr_b = await _second_room(client, bid, name="會封存的房")
        aid = await _upload(client, room_b, hdr_b, content=b"arch")
        await client.post(f"/api/boards/{bid}/files",
                          json={"attachment_id": aid}, headers=hdr)
        r = await client.post(f"/api/rooms/{room_b}/archive", headers=hdr_b)
        assert r.status_code == 200, r.text
        f = (await _lib(client, bid, hdr))[0]
        assert f["source_room"]["archived"] is True
        assert f["source_room"]["status"] == "archived"


# ── 週期凍結 ─────────────────────────────────────────────────────────

async def test_cycle_freeze_blocks_stage_add_but_not_the_library(tmp_path):
    app, client = await _client(tmp_path, "freeze")
    async with client, app.router.lifespan_context(app):
        rid, hdr, bid, cid = await _setup(client)
        aid = await _upload(client, rid, hdr)
        await client.post(f"/api/boards/{bid}/files",
                          json={"attachment_id": aid}, headers=hdr)
        await app.state.db.execute(
            "UPDATE board_objective SET status='review' WHERE id="
            "(SELECT objective_id FROM board_checklist WHERE id=?)", (cid,))
        await app.state.db.commit()

        blocked = await _stage_add(client, bid, cid, aid, hdr)
        assert blocked.status_code == 409, blocked.text
        assert blocked.json()["detail"]["code"] == "objective_closed"

        a2 = await _upload(client, rid, hdr, content=b"later", name="l.png")
        r = await client.post(f"/api/boards/{bid}/files",
                              json={"attachment_id": a2}, headers=hdr)
        assert r.status_code == 200, r.text
        r = await client.patch(f"/api/boards/{bid}/files/{a2}",
                               json={"note": "凍結中也能改", "hidden": True},
                               headers=hdr)
        assert r.status_code == 200, r.text


# ── 事件、board_seq、通知 ────────────────────────────────────────────

async def test_library_changes_leave_one_event_per_seq_and_no_notice(tmp_path):
    app, client = await _client(tmp_path, "events")
    async with client, app.router.lifespan_context(app):
        rid, hdr, bid, cid = await _setup(client)
        aid = await _upload(client, rid, hdr)
        db = app.state.db
        n0 = (await (await db.execute(
            "SELECT COUNT(*) AS n FROM notification")).fetchone())["n"]
        seq0 = (await _seq_and_events(app, bid))[0]

        await client.post(f"/api/boards/{bid}/files",
                          json={"attachment_id": aid}, headers=hdr)
        await client.patch(f"/api/boards/{bid}/files/{aid}",
                           json={"display_name": "新名", "note": "n"},
                           headers=hdr)
        await client.patch(f"/api/boards/{bid}/files/{aid}",
                           json={"hidden": True}, headers=hdr)

        seq, events = await _seq_and_events(app, bid)
        assert seq == seq0 + 3
        missing = [n for n in range(1, seq + 1) if n not in events]
        assert not missing, f"領了號卻沒有 event：{missing}"
        added, upd1, upd2 = (events[seq0 + 1], events[seq0 + 2],
                             events[seq0 + 3])
        assert added["event_type"] == "board_file_added"
        assert added["item_kind"] == "board_file" and added["item_id"] == aid
        assert json.loads(added["payload_json"]) == {"attachment_id": aid}
        assert upd1["event_type"] == "board_file_updated"
        p1 = json.loads(upd1["payload_json"])
        assert p1["attachment_id"] == aid
        assert sorted(p1["fields"]) == ["display_name", "note"]
        p2 = json.loads(upd2["payload_json"])
        assert p2["fields"] == ["hidden"] and p2["hidden"] is True

        # add_stage_file 的 upsert 不另發事件：一個號、一筆 stage_file_added
        await _stage_add(client, bid, cid, aid, hdr)
        seq2, events2 = await _seq_and_events(app, bid)
        assert seq2 == seq + 1
        assert events2[seq2]["event_type"] == "stage_file_added"

        n1 = (await (await db.execute(
            "SELECT COUNT(*) AS n FROM notification")).fetchone())["n"]
        assert n1 == n0, "檔案庫的變動不該發通知"

        # 只做增量讀的 agent：水位前進了
        inc = await client.get(f"/api/boards/{bid}",
                               params={"after_board_seq": seq0}, headers=hdr)
        assert inc.json()["board_seq"] == seq2


# ── 清理路徑：孤兒回收、刪房、刪板、外鍵 ─────────────────────────────

async def test_foreign_keys_are_enforced_on_board_file(tmp_path):
    """(c) 測試環境與正式連線同一條 `open_db`：`PRAGMA foreign_keys=ON`。"""
    app, client = await _client(tmp_path, "fk")
    async with client, app.router.lifespan_context(app):
        rid, hdr, bid, cid = await _setup(client)
        aid = await _upload(client, rid, hdr)
        await client.post(f"/api/boards/{bid}/files",
                          json={"attachment_id": aid}, headers=hdr)
        db = app.state.db
        assert (await (await db.execute(
            "PRAGMA foreign_keys")).fetchone())[0] == 1
        with pytest.raises(aiosqlite.IntegrityError):
            await db.execute("DELETE FROM attachment WHERE id=?", (aid,))
        with pytest.raises(aiosqlite.IntegrityError):
            await db.execute(
                "INSERT INTO board_file (board_id, attachment_id,"
                " first_added_at, last_used_at) VALUES ('nope',?,'t','t')",
                (aid,))
        await db.rollback()


async def test_sweeper_keeps_a_blob_that_only_the_library_references(tmp_path):
    """(a) 沒掛任何階段、也不在任何訊息裡的檔案庫附件，過了寬限期照樣在。

    對照組：附件列被刪的實體會被同一輪 sweeper 清掉，證明寬限已過、
    sweeper 真的有在跑。
    """
    app, client = await _client(tmp_path, "sweep", orphan_blob_grace=0.0)
    async with client, app.router.lifespan_context(app):
        rid, hdr, bid, cid = await _setup(client)
        keep = await _upload(client, rid, hdr, content=b"only-library")
        r = await client.post(f"/api/boards/{bid}/files",
                              json={"attachment_id": keep}, headers=hdr)
        assert r.status_code == 200, r.text
        # 對照：另一個沒人引用的實體（直接放一個沒有 row 的檔）
        sub = tmp_path / "attachments" / "ab"
        sub.mkdir(parents=True, exist_ok=True)
        stray = sub / ("ab" + "0" * 62)
        stray.write_bytes(b"stray")

        no_stage = await (await app.state.db.execute(
            "SELECT COUNT(*) AS n FROM board_checklist_file")).fetchone()
        assert no_stage["n"] == 0
        no_msg = await (await app.state.db.execute(
            "SELECT message_id FROM attachment WHERE id=?",
            (keep,))).fetchone()
        assert no_msg["message_id"] is None

        await app.state.sweep_once()

        assert not stray.exists(), "對照組沒被清掉，這條測試沒有鑑別力"
        row = await (await app.state.db.execute(
            "SELECT sha256 FROM attachment WHERE id=?", (keep,))).fetchone()
        assert row is not None, "附件列不見了"
        names = [p.name for p in _blobs(tmp_path / "sweep.db")]
        assert row["sha256"] in names, "只存在於檔案庫的附件實體被清掉了"
        assert len(await _lib(client, bid, hdr)) == 1


async def _purge_world(client):
    """板 + 房 A + 房 B。B 裡有三個檔：仍掛階段的、已卸除的、同雜湊在 A 也有。
    回 dict。"""
    rid, hdr, bid, cid = await _setup(client)
    room_b, hdr_b = await _second_room(client, bid, name="要被刪的房")
    staged = await _upload(client, room_b, hdr_b, content=b"staged",
                           name="s.png")
    removed = await _upload(client, room_b, hdr_b, content=b"removed",
                            name="r.png")
    shared_b = await _upload(client, room_b, hdr_b, content=b"shared",
                             name="same.png")
    shared_a = await _upload(client, rid, hdr, content=b"shared",
                             name="same.png")
    for aid in (staged, removed, shared_b, shared_a):
        r = await client.post(f"/api/boards/{bid}/files",
                              json={"attachment_id": aid}, headers=hdr)
        assert r.status_code == 200, r.text
    r = await _stage_add(client, bid, cid, staged, hdr)
    assert r.status_code == 200, r.text
    r = await _stage_add(client, bid, cid, removed, hdr)
    fid = r.json()["file"]["id"]
    await client.delete(f"/api/boards/{bid}/checklists/{cid}/files/{fid}",
                        headers=hdr)
    return {"rid": rid, "hdr": hdr, "bid": bid, "cid": cid, "room_b": room_b,
            "hdr_b": hdr_b, "staged": staged, "removed": removed,
            "shared_b": shared_b, "shared_a": shared_a}


async def _assert_purged(app, w, db_path):
    db = app.state.db
    left = {r["attachment_id"] for r in await (await db.execute(
        "SELECT attachment_id FROM board_file WHERE board_id=?",
        (w["bid"],))).fetchall()}
    assert left == {w["shared_a"]}, f"檔案庫應該只剩 A 房的那份：{left}"
    assert (await (await db.execute(
        "SELECT COUNT(*) AS n FROM board_checklist_file")).fetchone()
    )["n"] == 0
    assert (await (await db.execute(
        "SELECT COUNT(*) AS n FROM room WHERE id=?",
        (w["room_b"],))).fetchone())["n"] == 0
    sha = (await (await db.execute(
        "SELECT sha256 FROM attachment WHERE id=?",
        (w["shared_a"],))).fetchone())["sha256"]
    seq, events = await _seq_and_events(app, w["bid"])
    ev = [e for e in events.values() if e["event_type"] == "board_file_removed"]
    assert len(ev) == 1
    p = json.loads(ev[0]["payload_json"])
    assert p["reason"] == "room_purged"
    assert set(p["attachment_ids"]) == {w["staged"], w["removed"],
                                        w["shared_b"]}
    missing = [n for n in range(1, seq + 1) if n not in events]
    assert not missing, f"刪房領了號卻沒有 event：{missing}"
    return sha


async def test_manual_room_delete_removes_library_rows_only_for_that_room(
        tmp_path):
    """(b) 手動永久刪房。"""
    app, client = await _client(tmp_path, "purge_manual",
                                orphan_blob_grace=0.0)
    async with client, app.router.lifespan_context(app):
        w = await _purge_world(client)
        r = await client.post(f"/api/rooms/{w['room_b']}/archive",
                              headers=w["hdr_b"])
        assert r.status_code == 200, r.text
        r = await client.delete(f"/api/rooms/{w['room_b']}",
                                headers=w["hdr_b"])
        assert r.status_code == 200, r.text
        assert r.json()["deleted"]["board_file"] == 3
        sha = await _assert_purged(app, w, tmp_path / "purge_manual.db")

        # 同雜湊實體仍被 A 房那一列引用：sweeper 之後也還在
        await app.state.sweep_once()
        assert sha in [p.name for p in _blobs(tmp_path / "purge_manual.db")]
        d = await client.get(f"/api/attachments/{w['shared_a']}",
                             headers=w["hdr"])
        assert d.status_code == 200 and d.content == b"shared"
        # B 房獨有的實體隨後被回收
        left = {p.name for p in _blobs(tmp_path / "purge_manual.db")}
        assert left == {sha}


async def test_auto_purge_removes_library_rows_only_for_that_room(tmp_path):
    """(b) 封存逾期自動清理（sweeper 走的是同一條 `_purge_room`）。"""
    app, client = await _client(tmp_path, "purge_auto",
                                purge_archived_days=1.0, purge_first_delay=0.0,
                                orphan_blob_grace=0.0)
    async with client, app.router.lifespan_context(app):
        w = await _purge_world(client)
        r = await client.post(f"/api/rooms/{w['room_b']}/archive",
                              headers=w["hdr_b"])
        assert r.status_code == 200, r.text
        await app.state.db.execute(
            "UPDATE room SET archived_at='2000-01-01T00:00:00+00:00'"
            " WHERE id=?", (w["room_b"],))
        await app.state.db.commit()

        await app.state.sweep_once()

        sha = await _assert_purged(app, w, tmp_path / "purge_auto.db")
        assert {p.name for p in _blobs(tmp_path / "purge_auto.db")} == {sha}
        lib = await _lib(client, w["bid"], w["hdr"])
        assert [f["attachment_id"] for f in lib] == [w["shared_a"]]


async def test_deleting_a_board_takes_its_library_and_stage_files(tmp_path):
    """刪板：`board_file`、階段素材掛接都跟著清，不撞外鍵、不留孤兒列。"""
    app, client = await _client(tmp_path, "board_delete")
    async with client, app.router.lifespan_context(app):
        rid, hdr, bid, cid = await _setup(client)
        a1 = await _upload(client, rid, hdr, content=b"on-stage")
        a2 = await _upload(client, rid, hdr, content=b"library-only",
                           name="l.png")
        await _stage_add(client, bid, cid, a1, hdr)
        await client.post(f"/api/boards/{bid}/files",
                          json={"attachment_id": a2}, headers=hdr)
        await app.state.db.execute(
            "UPDATE board SET outcome='completed' WHERE id=?", (bid,))
        await app.state.db.commit()

        r = await client.delete(f"/api/boards/{bid}", headers=hdr)
        assert r.status_code == 200, r.text
        db = app.state.db
        for table in ("board_file", "board_checklist_file"):
            n = (await (await db.execute(
                f"SELECT COUNT(*) AS n FROM {table}")).fetchone())["n"]
            assert n == 0, f"{table} 還有殘留"
        # 附件本體留著（可能還掛在訊息上）
        assert (await (await db.execute(
            "SELECT COUNT(*) AS n FROM attachment")).fetchone())["n"] == 2


# ── 唯讀權杖 ─────────────────────────────────────────────────────────

async def test_readonly_token_is_refused_on_every_board_file_route(tmp_path):
    app, client = await _client(tmp_path, "ro")
    async with client, app.router.lifespan_context(app):
        rid, hdr, bid, cid = await _setup(client)
        aid = await _upload(client, rid, hdr)
        t = await client.post("/api/tokens",
                              json={"label": "唯讀", "audience": "readonly"})
        assert t.status_code == 200, t.text
        ro = {"Authorization": f"Bearer {t.json()['token']}"}
        calls = [
            client.get(f"/api/boards/{bid}/files", headers=ro),
            client.post(f"/api/boards/{bid}/files",
                        json={"attachment_id": aid}, headers=ro),
            client.patch(f"/api/boards/{bid}/files/{aid}",
                         json={"hidden": True}, headers=ro),
        ]
        for coro in calls:
            r = await coro
            assert r.status_code == 403, r.text
            assert r.json()["detail"]["code"] == "readonly_token_forbidden"


# ── 遷移 14 → 15 ─────────────────────────────────────────────────────

async def test_migration_15_backfills_from_stage_files_and_events(tmp_path):
    path = str(tmp_path / "mig15.db")
    app, client = await _client(tmp_path, "mig15")
    async with client, app.router.lifespan_context(app):
        rid, hdr, bid, cid = await _setup(client)
        on_stage = await _upload(client, rid, hdr, content=b"on-stage",
                                 name="s.png")
        removed = await _upload(client, rid, hdr, content=b"removed",
                                name="r.png")
        gone = await _upload(client, rid, hdr, content=b"gone", name="g.png")
        for aid in (on_stage, removed, gone):
            r = await _stage_add(client, bid, cid, aid, hdr)
            assert r.status_code == 200, r.text
        for aid in (removed, gone):
            fid = (await (await app.state.db.execute(
                "SELECT id FROM board_checklist_file WHERE attachment_id=?",
                (aid,))).fetchone())["id"]
            await client.delete(
                f"/api/boards/{bid}/checklists/{cid}/files/{fid}",
                headers=hdr)
        db = app.state.db
        # 最早事件的 actor 要抓得到：把 on_stage 的最早事件改成別人
        await db.execute(
            "UPDATE board_event SET actor_key='claude-first',"
            " actor_name='先手', created_at='2000-01-01T00:00:00+00:00'"
            " WHERE event_type='stage_file_added' AND payload_json LIKE ?",
            (f'%"{on_stage}"%',))
        # 一筆壞掉的 payload、一筆沒有 attachment_id 的事件、一筆指向不存在附件
        top = (await (await db.execute(
            "SELECT board_seq FROM board WHERE id=?", (bid,))).fetchone()
        )["board_seq"]
        for i, payload in enumerate(("{not json", json.dumps({"x": 1}),
                                     json.dumps({"attachment_id": "ghost"}),
                                     json.dumps({"attachment_id": 7}))):
            await db.execute(
                "INSERT INTO board_event (board_id, board_seq, event_type,"
                " actor_key, created_at, payload_json)"
                " VALUES (?,?,?,?,?,?)",
                (bid, top + 1 + i, "stage_file_added", "x",
                 "2026-01-01T00:00:00+00:00", payload))
        # 把「gone」的附件列刪掉（來源房被刪）：要先摘掉它的事件以外的引用
        await db.execute("DELETE FROM board_file")
        await db.execute("DELETE FROM attachment WHERE id=?", (gone,))
        await db.execute("PRAGMA user_version=14")
        await db.commit()

    db = await open_db(path)
    try:
        rows = {r["attachment_id"]: r for r in await (await db.execute(
            "SELECT * FROM board_file")).fetchall()}
        assert set(rows) == {on_stage, removed}, \
            "只回填還在的附件（gone 已刪、ghost／壞 payload 跳過）"
        first = rows[on_stage]
        assert first["added_by"] == "claude-first"
        assert first["added_by_name"] == "先手"
        assert first["first_added_at"] == "2000-01-01T00:00:00+00:00"
        assert first["last_used_at"] > first["first_added_at"]
        assert first["hidden"] == 0 and first["display_name"] == "" \
            and first["note"] == ""
        assert rows[removed]["added_by"] == "human-a"
        assert (await (await db.execute(
            "PRAGMA user_version")).fetchone())[0] == DATA_VERSION

        # 冪等：使用者之後改的東西，重跑不會被蓋回去
        await db.execute("UPDATE board_file SET note='改過', hidden=1")
        await db.execute("PRAGMA user_version=14")
        await db.commit()
    finally:
        await db.close()
    db = await open_db(path)
    try:
        rows = await (await db.execute(
            "SELECT note, hidden FROM board_file")).fetchall()
        assert len(rows) == 2
        assert all(r["note"] == "改過" and r["hidden"] == 1 for r in rows)
        assert (await (await db.execute(
            "PRAGMA user_version")).fetchone())[0] == DATA_VERSION
    finally:
        await db.close()
