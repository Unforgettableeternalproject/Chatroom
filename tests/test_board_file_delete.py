"""檔案庫刪檔與已完成週期的附件自動清理（1.3.1 後續，艾斯維爾 2026-12-22）。

守的幾條不變式，每一條都對應一個**安靜的錯誤**：

- agent 刪得掉人類放進檔案庫的檔（遠端沒有人看著時它就不見了）
- 刪了庫項目卻留下階段掛接（階段顯示一份點不開的素材），或反過來
- 本體沒刪（磁碟一直長），或刪了本體卻留著別的板指著它的庫項目／掛接
- 聊天訊息裡的那份消失得無聲無息（應顯示「已刪除」）
- 自動清理刪到還掛在進行中週期的檔、或只在庫裡沒掛任何階段的檔
- 自動清理不冪等、或清理失敗讓「完成週期」失敗
- 新板沒預設開／舊板被升級開起來
- 每個被領走的 board_seq 沒有對應的 event
"""

import asyncio
import json
import os
import sqlite3
import time

import pytest
from test_board_files import (_client, _join, _lib, _room, _seq_and_events,
                              _setup, _stage_add, _upload, _blobs)

from chatroom_server.db import DATA_VERSION, open_db


def _intercept(app, prefix, hook):
    """第一次執行以 `prefix` 開頭的 SQL 前先跑 `hook()`（固定時序的競態）。"""
    db = app.state.db
    orig = db.execute
    state = {"on": True}

    def ex(sql, *a):
        if state["on"] and sql.lstrip().startswith(prefix):
            state["on"] = False

            async def run():
                await hook()
                return await orig(sql, *a)
            return run()
        return orig(sql, *a)
    db.execute = ex
    return lambda: setattr(db, "execute", orig)

pytestmark = pytest.mark.asyncio


async def _no_gaps(app, bid):
    seq, events = await _seq_and_events(app, bid)
    db = app.state.db
    lo = (await (await db.execute(
        "SELECT migrated_from_seq AS m FROM board WHERE id=?",
        (bid,))).fetchone())["m"]
    missing = [n for n in range(lo + 1, seq + 1) if n not in events]
    assert not missing, f"board_seq 沒有 event：{missing}"
    return events


async def _done_cycle(client, app, rid, hdr, bid, title, at, files=()):
    """建一個週期＋一個階段，掛上 `files`，直接把週期標成已完成（完成時間
    `at`）。回 (objective_id, checklist_id)。"""
    oid = (await client.post(f"/api/rooms/{rid}/board/objectives",
                             json={"title": title}, headers=hdr)).json()["id"]
    cid = (await client.post(f"/api/board/objectives/{oid}/checklists",
                             json={"title": f"{title}階段"},
                             headers=hdr)).json()["id"]
    for aid in files:
        r = await _stage_add(client, bid, cid, aid, hdr)
        assert r.status_code == 200, r.text
    if at:
        await app.state.db.execute(
            "UPDATE board_objective SET status='done', completed_at=?"
            " WHERE id=?", (at, oid))
        await app.state.db.commit()
    return oid, cid


async def _alive(client, aid, hdr):
    return (await client.get(f"/api/attachments/{aid}/meta", headers=hdr)
            ).status_code


# ── 手動刪除 ─────────────────────────────────────────────────────────

async def test_delete_is_human_only_and_needs_the_library_entry(tmp_path):
    app, client = await _client(tmp_path, "perm")
    async with client, app.router.lifespan_context(app):
        rid, hdr, bid, cid = await _setup(client)
        agent = await _join(client, rid, "agent-a", "工人")
        aid = await _upload(client, rid, hdr)
        await _stage_add(client, bid, cid, aid, hdr)
        r = await client.delete(f"/api/boards/{bid}/files/{aid}",
                                headers=agent)
        assert r.status_code == 403
        assert r.json()["detail"]["code"] == "human_only"
        assert len(await _lib(client, bid, hdr)) == 1
        # 不在這塊板的庫裡（上傳了但沒登記）
        other = await _upload(client, rid, hdr, content=b"other", name="b.png")
        r = await client.delete(f"/api/boards/{bid}/files/{other}",
                                headers=hdr)
        assert r.status_code == 404
        assert r.json()["detail"]["code"] == "board_file_not_found"


async def test_delete_removes_links_library_body_and_marks_the_message(
        tmp_path):
    app, client = await _client(tmp_path, "delete", orphan_blob_grace=0)
    async with client, app.router.lifespan_context(app):
        rid, hdr, bid, cid = await _setup(client)
        aid = await _upload(client, rid, hdr, content=b"unique-body")
        m = await client.post(f"/api/rooms/{rid}/messages",
                              json={"content": "圖", "attachment_ids": [aid]},
                              headers=hdr)
        assert m.status_code == 200, m.text
        await _stage_add(client, bid, cid, aid, hdr)
        # 凍結的週期：掛在已完成週期的階段上也要摘
        oid2, cid2 = await _done_cycle(client, app, rid, hdr, bid, "舊週期",
                                       "2026-01-01T00:00:00+00:00",
                                       files=[aid])
        lib = await _lib(client, bid, hdr)
        assert lib[0]["link_count"] == 2 and len(lib[0]["stages"]) == 2
        assert len(_blobs(tmp_path / "delete.db")) == 1
        seq0, _ev = await _seq_and_events(app, bid)

        r = await client.delete(f"/api/boards/{bid}/files/{aid}", headers=hdr)
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["removed_links"] == 2 and body["attachment_id"] == aid
        assert body["board_seq"] > seq0
        assert await _lib(client, bid, hdr) == []
        left = await (await app.state.db.execute(
            "SELECT COUNT(*) AS n FROM board_checklist_file")).fetchone()
        assert left["n"] == 0
        # 本體沒了：下載 410、meta 410、實體檔收掉
        assert (await client.get(f"/api/attachments/{aid}",
                                 headers=hdr)).status_code == 410
        assert await _alive(client, aid, hdr) == 410
        # 實體只由 sweeper 依寬限期回收（刪除端不直接 unlink）
        assert len(_blobs(tmp_path / "delete.db")) == 1
        await app.state.sweep_once()
        assert _blobs(tmp_path / "delete.db") == []
        # 訊息那邊：附件還在列表裡，但標了 deleted
        msgs = (await client.get(f"/api/rooms/{rid}/messages",
                                 headers=hdr)).json()["messages"]
        att = next(a for x in msgs for a in x["attachments"])
        assert att["id"] == aid and att["deleted"] is True
        # 已刪的附件不能再掛、不能再登記
        r = await _stage_add(client, bid, cid, aid, hdr)
        assert r.status_code == 404
        # 重複刪除：庫裡已經沒有
        r = await client.delete(f"/api/boards/{bid}/files/{aid}", headers=hdr)
        assert r.status_code == 404
        # 每個被領走的號都有 event，被摘的掛接與庫項目各一筆
        events = await _no_gaps(app, bid)
        kinds = [e["event_type"] for n, e in events.items() if n > seq0]
        assert kinds.count("stage_file_removed") == 2
        assert kinds.count("board_file_removed") == 1


async def test_delete_also_clears_other_boards_that_use_the_same_attachment(
        tmp_path):
    app, client = await _client(tmp_path, "otherboard")
    async with client, app.router.lifespan_context(app):
        rid, hdr, bid, cid = await _setup(client)
        aid = await _upload(client, rid, hdr, content=b"shared")
        await _stage_add(client, bid, cid, aid, hdr)
        key = {"X-Session-Key": "human-a"}
        bid2 = (await client.post("/api/boards", json={"name": "另一塊板"},
                                  headers=key)).json()["id"]
        # 別塊板的檔案庫也放了同一個附件（直接寫列：板與房一對一，沒有正規
        # 途徑讓兩塊板同時合法引用同一個房的附件）
        await app.state.db.execute(
            "INSERT INTO board_file (board_id, attachment_id, first_added_at,"
            " last_used_at) VALUES (?,?,'t','t')", (bid2, aid))
        await app.state.db.commit()
        lib = await _lib(client, bid, hdr)
        assert lib[0]["also_used_by_boards"] == 1
        r = await client.delete(f"/api/boards/{bid}/files/{aid}", headers=hdr)
        assert r.status_code == 200, r.text
        left = await (await app.state.db.execute(
            "SELECT COUNT(*) AS n FROM board_file WHERE board_id=?",
            (bid2,))).fetchone()
        assert left["n"] == 0
        await _no_gaps(app, bid)
        await _no_gaps(app, bid2)


async def test_blob_is_kept_while_another_live_attachment_shares_the_hash(
        tmp_path):
    """內容定址：同一份內容的另一筆（別間房上傳的）附件還活著時，實體不能刪。"""
    app, client = await _client(tmp_path, "samehash")
    async with client, app.router.lifespan_context(app):
        rid, hdr, bid, cid = await _setup(client)
        a1 = await _upload(client, rid, hdr, content=b"same")
        a2 = await _upload(client, rid, hdr, content=b"same", name="c.png")
        await _stage_add(client, bid, cid, a1, hdr)
        r = await client.delete(f"/api/boards/{bid}/files/{a1}", headers=hdr)
        assert r.status_code == 200, r.text
        assert len(_blobs(tmp_path / "samehash.db")) == 1
        assert (await client.get(f"/api/attachments/{a2}",
                                 headers=hdr)).status_code == 200


# ── 自動清理 ─────────────────────────────────────────────────────────

async def test_new_board_defaults_on_old_board_off_and_settings_validate(
        tmp_path):
    app, client = await _client(tmp_path, "settings")
    async with client, app.router.lifespan_context(app):
        rid, hdr, bid, cid = await _setup(client)
        board = (await client.get(f"/api/boards/{bid}", headers=hdr)).json()
        assert board["file_cleanup_enabled"] is True
        assert board["file_cleanup_keep_cycles"] == 2
        key = {"X-Session-Key": "human-a"}
        r = await client.patch(f"/api/boards/{bid}",
                               json={"file_cleanup_keep_cycles": 0},
                               headers=hdr)
        assert r.status_code == 400
        assert r.json()["detail"]["code"] == "invalid_file_cleanup_keep_cycles"
        r = await client.patch(f"/api/boards/{bid}",
                               json={"file_cleanup_keep_cycles": 21},
                               headers=hdr)
        assert r.status_code == 400
        r = await client.patch(
            f"/api/boards/{bid}",
            json={"file_cleanup_enabled": False,
                  "file_cleanup_keep_cycles": 5}, headers=hdr)
        assert r.status_code == 200, r.text
        assert r.json()["file_cleanup_enabled"] is False
        assert r.json()["file_cleanup_keep_cycles"] == 5
        board = (await client.get(f"/api/boards/{bid}", headers=hdr)).json()
        assert board["file_cleanup_enabled"] is False
        # 房軸的板讀取也帶
        snap = (await client.get(f"/api/rooms/{rid}/board",
                                 headers=hdr)).json()
        assert snap["file_cleanup_enabled"] is False
        # 顯式建的板也預設開
        bid2 = (await client.post("/api/boards", json={"name": "新板"},
                                  headers=key)).json()["id"]
        row = await (await app.state.db.execute(
            "SELECT file_cleanup_enabled AS e, file_cleanup_keep_cycles AS k"
            " FROM board WHERE id=?", (bid2,))).fetchone()
        assert (row["e"], row["k"]) == (1, 2)


async def test_old_db_gains_the_columns_disabled_and_data_version_is_15(
        tmp_path):
    assert DATA_VERSION == 15
    path = str(tmp_path / "old.db")
    db = await open_db(path)
    await db.execute(
        "INSERT INTO board (id, name, owner_actor_key, created_at, updated_at)"
        " VALUES ('b1','舊板','k','t','t')")
    await db.execute("ALTER TABLE board DROP COLUMN file_cleanup_enabled")
    await db.execute("ALTER TABLE board DROP COLUMN file_cleanup_keep_cycles")
    await db.execute("ALTER TABLE attachment DROP COLUMN deleted_at")
    await db.commit()
    await db.close()
    db = await open_db(path)
    row = await (await db.execute(
        "SELECT file_cleanup_enabled AS e, file_cleanup_keep_cycles AS k"
        " FROM board WHERE id='b1'")).fetchone()
    assert (row["e"], row["k"]) == (0, 2)
    cols = {r["name"] for r in await (await db.execute(
        "PRAGMA table_info(attachment)")).fetchall()}
    assert "deleted_at" in cols
    ver = await (await db.execute("PRAGMA user_version")).fetchone()
    assert ver[0] == 15
    await db.close()


async def test_cleanup_removes_only_files_whose_every_link_is_expired(
        tmp_path):
    app, client = await _client(tmp_path, "cleanup")
    async with client, app.router.lifespan_context(app):
        rid, hdr, bid, cid = await _setup(client)
        old_only = await _upload(client, rid, hdr, content=b"old-only",
                                 name="o.png")
        shared = await _upload(client, rid, hdr, content=b"shared", name="s.png")
        lib_only = await _upload(client, rid, hdr, content=b"lib", name="l.png")
        recent = await _upload(client, rid, hdr, content=b"recent",
                               name="r.png")
        # 登記進庫、不掛任何階段
        r = await client.post(f"/api/boards/{bid}/files",
                              json={"attachment_id": lib_only}, headers=hdr)
        assert r.status_code == 200, r.text
        await _done_cycle(client, app, rid, hdr, bid, "C1",
                          "2026-01-01T00:00:00+00:00",
                          files=[old_only, shared])
        await _done_cycle(client, app, rid, hdr, bid, "C2",
                          "2026-02-01T00:00:00+00:00")
        await _done_cycle(client, app, rid, hdr, bid, "C3",
                          "2026-03-01T00:00:00+00:00", files=[recent])
        # 進行中的週期也掛著 shared：不能清
        await _done_cycle(client, app, rid, hdr, bid, "進行中", None,
                          files=[shared])
        await _no_gaps(app, bid)
        seq0, _e = await _seq_and_events(app, bid)

        n = await app.state.cleanup_board_files(bid)
        assert n == 1
        assert await _alive(client, old_only, hdr) == 410
        assert await _alive(client, shared, hdr) == 200
        assert await _alive(client, lib_only, hdr) == 200
        assert await _alive(client, recent, hdr) == 200
        # 冪等
        assert await app.state.cleanup_board_files(bid) == 0
        events = await _no_gaps(app, bid)
        auto = [e for n_, e in events.items() if n_ > seq0]
        assert {e["event_type"] for e in auto} == {
            "stage_file_auto_cleaned", "board_file_auto_cleaned"}
        import json as _j
        assert all(_j.loads(e["payload_json"])["reason"] == "auto_cleanup"
                   for e in auto)
        # 只在庫裡的檔還在庫裡
        ids = {f["attachment_id"] for f in await _lib(client, bid, hdr)}
        assert lib_only in ids and old_only not in ids


async def test_cleanup_respects_enabled_and_keep_cycles(tmp_path):
    app, client = await _client(tmp_path, "keepn")
    async with client, app.router.lifespan_context(app):
        rid, hdr, bid, cid = await _setup(client)
        a1 = await _upload(client, rid, hdr, content=b"a1", name="1.png")
        await _done_cycle(client, app, rid, hdr, bid, "C1",
                          "2026-01-01T00:00:00+00:00", files=[a1])
        await _done_cycle(client, app, rid, hdr, bid, "C2",
                          "2026-02-01T00:00:00+00:00")
        # 只有 1 個後續週期、keep=2：還沒到期
        assert await app.state.cleanup_board_files(bid) == 0
        await _done_cycle(client, app, rid, hdr, bid, "C3",
                          "2026-03-01T00:00:00+00:00")
        # 關掉就不清
        await client.patch(f"/api/boards/{bid}",
                           json={"file_cleanup_enabled": False}, headers=hdr)
        assert await app.state.cleanup_board_files(bid) == 0
        assert await _alive(client, a1, hdr) == 200
        # 改成開：立刻檢查一次
        r = await client.patch(f"/api/boards/{bid}",
                               json={"file_cleanup_enabled": True},
                               headers=hdr)
        assert r.status_code == 200, r.text
        assert await _alive(client, a1, hdr) == 410


async def test_sweeper_runs_cleanup_for_enabled_boards(tmp_path):
    app, client = await _client(tmp_path, "sweepclean")
    async with client, app.router.lifespan_context(app):
        rid, hdr, bid, cid = await _setup(client)
        a1 = await _upload(client, rid, hdr, content=b"a1", name="1.png")
        for i, at in enumerate(("2026-01-01", "2026-02-01", "2026-03-01")):
            await _done_cycle(client, app, rid, hdr, bid, f"C{i}",
                              f"{at}T00:00:00+00:00",
                              files=[a1] if i == 0 else [])
        await app.state.sweep_once()
        assert await _alive(client, a1, hdr) == 410


async def test_completing_a_cycle_triggers_cleanup_and_never_fails_on_it(
        tmp_path, monkeypatch):
    app, client = await _client(tmp_path, "oncomplete")
    async with client, app.router.lifespan_context(app):
        rid, hdr, bid, cid = await _setup(client)
        a1 = await _upload(client, rid, hdr, content=b"a1", name="1.png")
        await _done_cycle(client, app, rid, hdr, bid, "C1",
                          "2026-01-01T00:00:00+00:00", files=[a1])
        await _done_cycle(client, app, rid, hdr, bid, "C2",
                          "2026-02-01T00:00:00+00:00")
        oid3, _c3 = await _done_cycle(client, app, rid, hdr, bid, "C3", None)
        await app.state.db.execute(
            "UPDATE board_objective SET status='verified' WHERE id=?",
            (oid3,))
        await app.state.db.commit()
        r = await client.post(f"/api/board/objectives/{oid3}/complete",
                              headers=hdr)
        assert r.status_code == 200, r.text
        assert await _alive(client, a1, hdr) == 410

        # 清理本身壞掉：完成照樣成功
        oid4, _c4 = await _done_cycle(client, app, rid, hdr, bid, "C4", None)
        await app.state.db.execute(
            "UPDATE board_objective SET status='verified' WHERE id=?",
            (oid4,))
        await app.state.db.commit()

        async def boom(*a, **k):
            raise RuntimeError("清理壞了")
        app.state.cleanup_board_files = boom
        r = await client.post(f"/api/board/objectives/{oid4}/complete",
                              headers=hdr)
        assert r.status_code == 200, r.text


# ── 審查補修 ─────────────────────────────────────────────────────────

async def test_upload_dedupe_survives_a_delete_in_the_window(tmp_path):
    """上傳去重命中既有實體後、INSERT 之前，舊附件被刪：新附件必須可下載。"""
    app, client = await _client(tmp_path, "uprace", orphan_blob_grace=0)
    async with client, app.router.lifespan_context(app):
        rid, hdr, bid, cid = await _setup(client)
        old = await _upload(client, rid, hdr, content=b"same")
        await _stage_add(client, bid, cid, old, hdr)

        async def hook():
            d = await client.delete(f"/api/boards/{bid}/files/{old}",
                                    headers=hdr)
            assert d.status_code == 200, d.text
        undo = _intercept(app, "INSERT INTO attachment", hook)
        new = await _upload(client, rid, hdr, content=b"same", name="n.png")
        undo()
        r = await client.get(f"/api/attachments/{new}", headers=hdr)
        assert r.status_code == 200, r.text
        await app.state.sweep_once()
        assert (await client.get(f"/api/attachments/{new}",
                                 headers=hdr)).status_code == 200


async def test_a_failed_commit_never_loses_the_blob(tmp_path):
    app, client = await _client(tmp_path, "commitfail")
    async with client, app.router.lifespan_context(app):
        rid, hdr, bid, cid = await _setup(client)
        aid = await _upload(client, rid, hdr, content=b"zzz")
        await _stage_add(client, bid, cid, aid, hdr)
        db = app.state.db
        orig = db.commit
        state = {"on": True}

        async def bad():
            if state["on"]:
                state["on"] = False
                raise sqlite3.OperationalError("disk I/O error")
            return await orig()
        db.commit = bad
        try:
            await client.delete(f"/api/boards/{bid}/files/{aid}", headers=hdr)
        except Exception:  # noqa: BLE001
            pass
        db.commit = orig
        assert len(_blobs(tmp_path / "commitfail.db")) == 1


async def test_concurrent_deletes_only_one_wins(tmp_path):
    app, client = await _client(tmp_path, "triple")
    async with client, app.router.lifespan_context(app):
        rid, hdr, bid, cid = await _setup(client)
        aid = await _upload(client, rid, hdr, content=b"q")
        await _stage_add(client, bid, cid, aid, hdr)
        rs = await asyncio.gather(*[
            client.delete(f"/api/boards/{bid}/files/{aid}", headers=hdr)
            for _ in range(3)])
        assert sorted(r.status_code for r in rs) == [200, 404, 404]
        assert all(r.json()["detail"]["code"] == "board_file_not_found"
                   for r in rs if r.status_code == 404)
        rows = await (await app.state.db.execute(
            "SELECT event_type, COUNT(*) AS n FROM board_event"
            " WHERE event_type LIKE '%removed' GROUP BY 1")).fetchall()
        assert {r["event_type"]: r["n"] for r in rows} == {
            "stage_file_removed": 1, "board_file_removed": 1}
        await _no_gaps(app, bid)


async def test_link_and_register_never_point_at_a_tombstone(tmp_path):
    app, client = await _client(tmp_path, "tombrace")
    async with client, app.router.lifespan_context(app):
        rid, hdr, bid, cid = await _setup(client)
        a1 = await _upload(client, rid, hdr, content=b"q1")
        await client.post(f"/api/boards/{bid}/files",
                          json={"attachment_id": a1}, headers=hdr)

        async def kill1():
            await client.delete(f"/api/boards/{bid}/files/{a1}", headers=hdr)
        undo = _intercept(app, "INSERT INTO board_checklist_file", kill1)
        r = await _stage_add(client, bid, cid, a1, hdr)
        undo()
        assert r.status_code == 404, r.text
        # 登記進庫那條
        a2 = await _upload(client, rid, hdr, content=b"q2", name="2.png")
        stage2 = await _stage_add(client, bid, cid, a2, hdr)
        assert stage2.status_code == 200

        a3 = await _upload(client, rid, hdr, content=b"q3", name="3.png")

        async def kill3():
            await app.state.db.execute(
                "UPDATE attachment SET deleted_at='t' WHERE id=?", (a3,))
        undo = _intercept(app, "INSERT INTO board_file", kill3)
        r = await client.post(f"/api/boards/{bid}/files",
                              json={"attachment_id": a3}, headers=hdr)
        undo()
        assert r.status_code == 404, r.text
        for tbl in ("board_checklist_file", "board_file"):
            n = (await (await app.state.db.execute(
                f"SELECT COUNT(*) AS n FROM {tbl} WHERE attachment_id IN"
                " (SELECT id FROM attachment WHERE deleted_at<>'')"
            )).fetchone())["n"]
            assert n == 0, tbl


async def test_cleanup_revalidates_before_each_attachment(tmp_path):
    app, client = await _client(tmp_path, "toctou")
    async with client, app.router.lifespan_context(app):
        rid, hdr, bid, cid = await _setup(client)
        a = await _upload(client, rid, hdr, content=b"A")
        b = await _upload(client, rid, hdr, content=b"B")
        await client.patch(f"/api/boards/{bid}",
                           json={"file_cleanup_enabled": False}, headers=hdr)
        await _done_cycle(client, app, rid, hdr, bid, "c1",
                          "2026-01-01T00:00:00+00:00", files=[a, b])
        await _done_cycle(client, app, rid, hdr, bid, "c2",
                          "2026-01-02T00:00:00+00:00")
        await _done_cycle(client, app, rid, hdr, bid, "c3",
                          "2026-01-03T00:00:00+00:00")
        _o, live = await _done_cycle(client, app, rid, hdr, bid, "live", None)
        await app.state.db.execute(
            "UPDATE board SET file_cleanup_enabled=1 WHERE id=?", (bid,))
        await app.state.db.commit()
        db = app.state.db
        orig = db.commit
        state = {"on": True}

        async def c():
            await orig()
            if state["on"]:
                state["on"] = False
                gone = (await (await db.execute(
                    "SELECT id FROM attachment WHERE deleted_at<>''"
                )).fetchone())["id"]
                state["other"] = b if gone == a else a
                r = await _stage_add(client, bid, live, state["other"], hdr)
                assert r.status_code == 200, r.text
        db.commit = c
        n = await app.state.cleanup_board_files(bid)
        db.commit = orig
        assert n == 1
        assert await _alive(client, state["other"], hdr) == 200


async def test_agent_cannot_change_cleanup_settings_even_as_owner(tmp_path):
    app, client = await _client(tmp_path, "agentowner")
    async with client, app.router.lifespan_context(app):
        rid = await _room(client, session_key="agent-a")
        ag = await _join(client, rid, "agent-a", "工人")
        await client.post(f"/api/rooms/{rid}/board/tasks",
                          json={"title": "t"}, headers=ag)
        bid = (await client.get(f"/api/rooms/{rid}/board",
                                headers=ag)).json()["board_id"]
        for body in ({"file_cleanup_enabled": True},
                     {"file_cleanup_keep_cycles": 1}):
            r = await client.patch(f"/api/boards/{bid}", json=body,
                                   headers=ag)
            assert r.status_code == 403, r.text
            assert r.json()["detail"]["code"] == "human_only"
        # 其他欄位照舊
        r = await client.patch(f"/api/boards/{bid}",
                               json={"description": "改描述"}, headers=ag)
        assert r.status_code == 200, r.text
        row = await (await app.state.db.execute(
            "SELECT file_cleanup_enabled AS e, file_cleanup_keep_cycles AS k"
            " FROM board WHERE id=?", (bid,))).fetchone()
        assert (row["e"], row["k"]) == (1, 2)


async def test_cleanup_skips_locked_boards_and_null_completion_times(tmp_path):
    app, client = await _client(tmp_path, "skips")
    async with client, app.router.lifespan_context(app):
        rid, hdr, bid, cid = await _setup(client)
        ids = [await _upload(client, rid, hdr, content=bytes([65 + i]))
               for i in range(3)]
        await client.patch(f"/api/boards/{bid}",
                           json={"file_cleanup_enabled": False}, headers=hdr)
        os_ = []
        for i, at in enumerate(("2026-01-01", "2026-01-02", "2026-01-03")):
            os_.append((await _done_cycle(
                client, app, rid, hdr, bid, f"c{i}", f"{at}T00:00:00+00:00",
                files=[ids[i]]))[0])
        db = app.state.db
        await db.execute("UPDATE board SET file_cleanup_enabled=1,"
                         " outcome='completed' WHERE id=?", (bid,))
        await db.commit()
        assert await app.state.cleanup_board_files(bid) == 0
        await db.execute("UPDATE board SET outcome='' WHERE id=?", (bid,))
        # 完成時間為空的週期：不清它，也不計入「之後完成了幾個」
        await db.execute("UPDATE board_objective SET completed_at=NULL"
                         " WHERE id=?", (os_[2],))
        await db.commit()
        assert await app.state.cleanup_board_files(bid) == 0
        assert await _alive(client, ids[0], hdr) == 200
        await db.execute("UPDATE board_objective SET completed_at='' WHERE id=?",
                         (os_[2],))
        await db.commit()
        assert await app.state.cleanup_board_files(bid) == 0


async def test_cleanup_skips_files_other_boards_or_live_stages_use(tmp_path):
    app, client = await _client(tmp_path, "otheruse")
    async with client, app.router.lifespan_context(app):
        rid, hdr, bid, cid = await _setup(client)
        key = {"X-Session-Key": "human-a"}
        in_lib = await _upload(client, rid, hdr, content=b"L", name="l.png")
        in_stage = await _upload(client, rid, hdr, content=b"S", name="s.png")
        moved = await _upload(client, rid, hdr, content=b"M", name="m.png")
        await client.patch(f"/api/boards/{bid}",
                           json={"file_cleanup_enabled": False}, headers=hdr)
        await _done_cycle(client, app, rid, hdr, bid, "c1",
                          "2026-01-01T00:00:00+00:00",
                          files=[in_lib, in_stage])
        _o2, c2 = await _done_cycle(client, app, rid, hdr, bid, "c2",
                                    "2026-01-02T00:00:00+00:00", files=[moved])
        await _done_cycle(client, app, rid, hdr, bid, "c3",
                          "2026-01-03T00:00:00+00:00")
        _live, live_cid = await _done_cycle(client, app, rid, hdr, bid,
                                            "live", None)
        bid2 = (await client.post("/api/boards", json={"name": "別板"},
                                  headers=key)).json()["id"]
        oid2 = (await client.post(f"/api/boards/{bid2}/objectives",
                                  json={"title": "別板週期"},
                                  headers=key)).json()["id"]
        cid2 = (await client.post(f"/api/board/objectives/{oid2}/checklists",
                                  json={"title": "別板階段"},
                                  headers=key)).json()["id"]
        db = app.state.db
        await db.execute(
            "INSERT INTO board_file (board_id, attachment_id, first_added_at,"
            " last_used_at) VALUES (?,?,'t','t')", (bid2, in_lib))
        await db.execute(
            "INSERT INTO board_checklist_file (id, checklist_id, attachment_id,"
            " added_by, added_by_name, note, created_at)"
            " VALUES ('x1',?,?,'k','n','','t')", (cid2, in_stage))
        # 階段搬到進行中的週期：歸屬以當下為準
        await db.execute(
            "UPDATE board_checklist SET objective_id=? WHERE id=?",
            (_live, c2))
        await db.execute("UPDATE board SET file_cleanup_enabled=1 WHERE id=?",
                         (bid,))
        await db.commit()
        assert await app.state.cleanup_board_files(bid) == 0
        for a in (in_lib, in_stage, moved):
            assert await _alive(client, a, hdr) == 200


async def test_reopened_then_completed_cycle_counts_from_its_new_time(tmp_path):
    app, client = await _client(tmp_path, "reopen")
    async with client, app.router.lifespan_context(app):
        rid, hdr, bid, cid = await _setup(client)
        a1 = await _upload(client, rid, hdr, content=b"a1", name="1.png")
        await client.patch(f"/api/boards/{bid}",
                           json={"file_cleanup_enabled": False}, headers=hdr)
        await _done_cycle(client, app, rid, hdr, bid, "c1",
                          "2026-01-01T00:00:00+00:00", files=[a1])
        await _done_cycle(client, app, rid, hdr, bid, "c2",
                          "2026-01-02T00:00:00+00:00")
        o3, _c3 = await _done_cycle(client, app, rid, hdr, bid, "c3", None)
        db = app.state.db
        await db.execute("UPDATE board SET file_cleanup_enabled=1 WHERE id=?",
                         (bid,))
        await db.execute("UPDATE board_objective SET status='verified'"
                         " WHERE id=?", (o3,))
        await db.commit()
        assert await app.state.cleanup_board_files(bid) == 0
        r = await client.post(f"/api/board/objectives/{o3}/reopen",
                              headers=hdr)
        assert r.status_code == 200, r.text
        assert await app.state.cleanup_board_files(bid) == 0
        await db.execute("UPDATE board_objective SET status='done',"
                         " completed_at='2026-02-01T00:00:00+00:00'"
                         " WHERE id=?", (o3,))
        await db.commit()
        assert await app.state.cleanup_board_files(bid) == 1


async def test_deleted_attachment_cannot_be_posted_in_a_message(tmp_path):
    app, client = await _client(tmp_path, "postdeleted")
    async with client, app.router.lifespan_context(app):
        rid, hdr, bid, cid = await _setup(client)
        aid = await _upload(client, rid, hdr, content=b"q")
        await _stage_add(client, bid, cid, aid, hdr)
        await client.delete(f"/api/boards/{bid}/files/{aid}", headers=hdr)
        r = await client.post(f"/api/rooms/{rid}/messages",
                              json={"content": "x", "attachment_ids": [aid]},
                              headers=hdr)
        assert r.status_code == 422, r.text
        assert r.json()["detail"]["code"] == "attachment_not_available"


async def test_cleanup_preview_counts_with_the_same_rule(tmp_path):
    app, client = await _client(tmp_path, "preview")
    async with client, app.router.lifespan_context(app):
        rid, hdr, bid, cid = await _setup(client)
        agent = await _join(client, rid, "agent-p", "工人")
        a1 = await _upload(client, rid, hdr, content=b"a1", name="1.png")
        a2 = await _upload(client, rid, hdr, content=b"a2", name="2.png")
        await client.patch(f"/api/boards/{bid}",
                           json={"file_cleanup_enabled": False}, headers=hdr)
        await _done_cycle(client, app, rid, hdr, bid, "c1",
                          "2026-01-01T00:00:00+00:00", files=[a1])
        await _done_cycle(client, app, rid, hdr, bid, "c2",
                          "2026-01-02T00:00:00+00:00", files=[a2])
        await _done_cycle(client, app, rid, hdr, bid, "c3",
                          "2026-01-03T00:00:00+00:00")
        url = f"/api/boards/{bid}/files/cleanup-preview"
        r = await client.get(url, headers=hdr)
        assert r.status_code == 200, r.text
        assert r.json() == {"count": 1, "keep_cycles": 2, "enabled": False}
        r = await client.get(url, params={"keep_cycles": 1}, headers=hdr)
        assert r.json()["count"] == 2 and r.json()["keep_cycles"] == 1
        assert (await client.get(url, params={"keep_cycles": 21},
                                 headers=hdr)).status_code == 400
        r = await client.get(url, headers=agent)
        assert r.status_code == 403
        assert r.json()["detail"]["code"] == "human_only"
        # 預覽不動任何東西，且與真的清理數量一致
        assert await _alive(client, a1, hdr) == 200
        await app.state.db.execute(
            "UPDATE board SET file_cleanup_enabled=1 WHERE id=?", (bid,))
        await app.state.db.commit()
        assert await app.state.cleanup_board_files(bid) == 1


# ── 複審補修 ─────────────────────────────────────────────────────────

async def test_sweeper_rereads_mtime_right_before_unlinking(tmp_path):
    """sweeper 查完「沒有人引用」之後、unlink 之前，一次同內容上傳完成
    （去重命中、touch 實體、寫入新 row）：實體不能被收走。"""
    app, client = await _client(tmp_path, "sweeprace", orphan_blob_grace=10)
    async with client, app.router.lifespan_context(app):
        rid, hdr, bid, cid = await _setup(client)
        old = await _upload(client, rid, hdr, content=b"same")
        await _stage_add(client, bid, cid, old, hdr)
        r = await client.delete(f"/api/boards/{bid}/files/{old}", headers=hdr)
        assert r.status_code == 200, r.text
        for blob in _blobs(tmp_path / "sweeprace.db"):
            past = time.time() - 1000
            os.utime(blob, (past, past))
        state = {}

        async def hook():
            state["new"] = await _upload(client, rid, hdr, content=b"same",
                                         name="n.png")
        db = app.state.db
        orig = db.execute

        def ex(sql, *a):
            if "FROM attachment WHERE sha256=?" in sql and "on" not in state:
                state["on"] = True

                async def run():
                    cur = await orig(sql, *a)
                    await hook()
                    return cur
                return run()
            return orig(sql, *a)
        db.execute = ex
        await app.state.sweep_once()
        db.execute = orig
        r = await client.get(f"/api/attachments/{state['new']}", headers=hdr)
        assert r.status_code == 200, r.text


async def _human_clients(tmp_path, name):
    from httpx import ASGITransport, AsyncClient

    from chatroom_server.app import create_app
    from chatroom_server.config import Config
    cfg = Config(db_path=str(tmp_path / f"{name}.db"), api_token="root-token",
                 human_api_token="human-token")
    app = create_app(cfg)

    def c(token):
        return AsyncClient(transport=ASGITransport(app=app),
                           base_url="http://test",
                           headers={"Authorization": f"Bearer {token}"})
    return app, c("human-token"), c("root-token")


async def test_human_without_room_identity_is_still_human(tmp_path):
    """人類憑證、沒有任何房內身分的 session key 建板：成員列 actor_kind 不能
    是空字串，清理設定、預覽、刪檔都不被 `human_only` 擋。agent 憑證在同樣
    情境仍 403。既有資料裡 actor_kind 已是空字串的成員列也要判得對。"""
    app, human, agent = await _human_clients(tmp_path, "norole")
    async with human, agent, app.router.lifespan_context(app):
        key = {"X-Session-Key": "lone-human"}
        bid = (await human.post("/api/boards", json={"name": "圖書館板"},
                                headers=key)).json()["id"]
        row = await (await app.state.db.execute(
            "SELECT actor_kind FROM board_member WHERE board_id=?",
            (bid,))).fetchone()
        assert row["actor_kind"] == "human"
        r = await human.patch(f"/api/boards/{bid}",
                              json={"file_cleanup_keep_cycles": 3},
                              headers=key)
        assert r.status_code == 200, r.text
        assert (await human.get(f"/api/boards/{bid}/files/cleanup-preview",
                                headers=key)).status_code == 200
        r = await human.delete(f"/api/boards/{bid}/files/nope", headers=key)
        assert r.status_code == 404, r.text   # 過了人類關，才是找不到
        # 線上的舊板：成員列 actor_kind 已經是空字串，靠憑證種類判斷
        await app.state.db.execute(
            "UPDATE board_member SET actor_kind='' WHERE board_id=?", (bid,))
        await app.state.db.commit()
        r = await human.patch(f"/api/boards/{bid}",
                              json={"file_cleanup_keep_cycles": 4},
                              headers=key)
        assert r.status_code == 200, r.text
        assert (await human.get(f"/api/boards/{bid}/files/cleanup-preview",
                                headers=key)).status_code == 200
        # 同樣情境，agent 憑證建的板：不被當成人類
        akey = {"X-Session-Key": "lone-agent"}
        abid = (await agent.post("/api/boards", json={"name": "agent 板"},
                                 headers=akey)).json()["id"]
        arow = await (await app.state.db.execute(
            "SELECT actor_kind FROM board_member WHERE board_id=?",
            (abid,))).fetchone()
        assert arow["actor_kind"] not in ("", "human")
        for blank in (False, True):
            if blank:
                await app.state.db.execute(
                    "UPDATE board_member SET actor_kind='' WHERE board_id=?",
                    (abid,))
                await app.state.db.commit()
            r = await agent.patch(f"/api/boards/{abid}",
                                  json={"file_cleanup_enabled": True},
                                  headers=akey)
            assert r.status_code == 403, r.text
            assert r.json()["detail"]["code"] == "human_only"
            r = await agent.get(f"/api/boards/{abid}/files/cleanup-preview",
                                headers=akey)
            assert r.status_code == 403
            r = await agent.delete(f"/api/boards/{abid}/files/nope",
                                   headers=akey)
            assert r.status_code == 403


async def test_cleanup_claim_needs_a_link_and_a_done_cycle(tmp_path):
    app, client = await _client(tmp_path, "claimsql")
    async with client, app.router.lifespan_context(app):
        rid, hdr, bid, cid = await _setup(client)
        a = await _upload(client, rid, hdr, content=b"A", name="a.png")
        b = await _upload(client, rid, hdr, content=b"B", name="b.png")
        await client.patch(f"/api/boards/{bid}",
                           json={"file_cleanup_enabled": False}, headers=hdr)
        o1, _c1 = await _done_cycle(client, app, rid, hdr, bid, "c1",
                                    "2026-01-01T00:00:00+00:00", files=[a])
        o1b, _c1b = await _done_cycle(client, app, rid, hdr, bid, "c1b",
                                      "2026-01-01T12:00:00+00:00", files=[b])
        await _done_cycle(client, app, rid, hdr, bid, "c2",
                          "2026-01-02T00:00:00+00:00")
        await _done_cycle(client, app, rid, hdr, bid, "c3",
                          "2026-01-03T00:00:00+00:00")
        db = app.state.db
        await db.execute("UPDATE board SET file_cleanup_enabled=1 WHERE id=?",
                         (bid,))
        await db.commit()
        async def hook(aid):
            if aid == a:
                # 候選挑出來之後、搶佔之前：a 的掛接被拿掉了
                await db.execute(
                    "DELETE FROM board_checklist_file WHERE attachment_id=?",
                    (a,))
            else:
                # b 所在的週期被（直接改庫）改回進行中
                await db.execute(
                    "UPDATE board_objective SET status='active' WHERE id=?",
                    (o1b,))
            await db.commit()
        orig = db.execute

        def ex(sql, *args):
            if sql.lstrip().startswith("UPDATE attachment SET deleted_at"):
                async def run():
                    await hook(args[0][1])
                    return await orig(sql, *args)
                return run()
            return orig(sql, *args)
        db.execute = ex
        n = await app.state.cleanup_board_files(bid)
        db.execute = orig
        assert n == 0
        assert await _alive(client, a, hdr) == 200
        assert await _alive(client, b, hdr) == 200
