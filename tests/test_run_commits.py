"""每顆 commit 的追蹤（1.3.1 規格 5a）：Hub 端。

這份檔案守的幾條不變式，每一條都對應一個**安靜的錯誤**：

- 舊執行器不帶 commits 時 Hub 的行為被動到（`git_repos_json` 多出欄位、
  或憑空長出資料列）
- 卡片前綴撈到別的階段的卡，或前綴對上多張卡時任挑一張——commit 掛到錯的卡
- 同一顆 sha 被兩筆 run 回報時後到的蓋掉先到的，歸屬隨回報順序跳來跳去
- 一顆格式壞掉的 commit 讓整份終局回報 422，run 永遠收不了場
- commit 入庫後不推 board_seq：階段與週期的上版欄位進不了增量，App 一直
  顯示入庫前的值；反過來，沒有新列卻推號、或對建立者發通知也不行
"""

import json

import aiosqlite
import pytest

from test_board_release import (WS, _attach, _board_id, _clients, _heartbeat,
                                _join_human, _ops_room, _register_runner,
                                _tree)

from chatroom_server.db import DATA_VERSION, open_db
from chatroom_server.events import RoomEvents

pytestmark = pytest.mark.asyncio


def _c(sha, subject="做了一件事", card="", files=None, is_merge=False):
    return {"sha": sha, "subject": subject, "card": card,
            "files": files if files is not None else ["a.txt"],
            "files_truncated": False, "is_merge": is_merge}


def _repo(repo="hub", commits=None, before="b0", after="b1", **extra):
    entry = {"repo": repo, "branch": "develop", "head_before": before,
             "head_after": after}
    if commits is not None:
        entry["commits"] = commits
    entry.update(extra)
    return entry


async def _run_with(human, agent, rid, hdr, runner, *, kind="ticket", ref,
                    board_id, repos, status="done"):
    """派一筆 run、領走、終局回報帶 `git.repos`。回 run id。"""
    r = await human.post(f"/api/rooms/{rid}/runs",
                         json={"kind": kind, "project": WS, "ref": ref,
                               "brief": "做一下", "board_id": board_id},
                         headers=hdr)
    assert r.status_code == 200, r.text
    run_id = r.json()["run"]["id"]
    c = await agent.post(f"/api/runners/{runner}/claim", headers=runner.headers)
    assert c.status_code == 200 and c.json()["run"]["id"] == run_id, c.text
    first = repos[0] if repos else {}
    git = {"repo": first.get("repo", ""), "branch": "develop",
           "head_before": first.get("head_before", ""),
           "head_after": first.get("head_after", ""),
           "repos": repos}
    for st in ("running", status):
        rep = await agent.post(
            f"/api/runs/{run_id}/report",
            json={"status": st, "runner_id": str(runner), "git": git},
            headers=runner.headers)
        assert rep.status_code == 200, rep.text
    return run_id


async def _rows(app, where="1=1", params=()):
    cur = await app.state.db.execute(
        "SELECT * FROM agent_run_commit WHERE " + where
        + " ORDER BY repo, run_id, seq", params)
    return [dict(r) for r in await cur.fetchall()]


async def _world(tmp_path, name, tasks=2):
    app, human, agent = _clients(tmp_path, name)
    return app, human, agent


async def _setup(human, agent, tasks=2):
    rid = await _ops_room(human)
    hdr = await _join_human(human, rid)
    runner = await _register_runner(agent)
    await _heartbeat(agent, runner)
    oid, cid, tids = await _tree(human, rid, hdr, tasks=tasks)
    bid = await _board_id(human, oid)
    return rid, hdr, runner, oid, cid, tids, bid


# ── 歸屬 ─────────────────────────────────────────────────────────────

async def test_ticket_run_commits_belong_to_the_card_and_its_stage(tmp_path):
    app, human, agent = await _world(tmp_path, "ticket")
    async with human, agent:
        async with app.router.lifespan_context(app):
            rid, hdr, runner, oid, cid, tids, bid = await _setup(human, agent)
            run_id = await _run_with(
                human, agent, rid, hdr, runner, ref=tids[0], board_id=bid,
                repos=[_repo(commits=[
                    _c("a" * 40, "第一顆", files=["x.py", "y.py"]),
                    _c("b" * 40, "第二顆", is_merge=True)])])

            rows = await _rows(app)
            assert [(r["sha"], r["seq"], r["subject"]) for r in rows] == [
                ("a" * 40, 0, "第一顆"), ("b" * 40, 1, "第二顆")]
            for r in rows:
                assert (r["run_id"], r["repo"], r["board_id"],
                        r["checklist_id"], r["task_id"]) == (
                    run_id, "hub", bid, cid, tids[0])
                assert r["released_run_id"] == ""
            assert json.loads(rows[0]["files_json"]) == ["x.py", "y.py"]
            assert [bool(r["is_merge"]) for r in rows] == [False, True]


async def test_stage_run_resolves_the_card_prefix_inside_its_own_stage(
        tmp_path):
    app, human, agent = await _world(tmp_path, "stage")
    async with human, agent:
        async with app.router.lifespan_context(app):
            rid, hdr, runner, oid, cid, tids, bid = await _setup(human, agent)
            # 另一個階段的卡：前綴就算對得上也不能被撈到
            other_cid = (await human.post(
                f"/api/board/objectives/{oid}/checklists",
                json={"title": "別的階段"}, headers=hdr)).json()["id"]
            other_card = (await human.post(
                f"/api/board/checklists/{other_cid}/tasks",
                json={"title": "別階段的卡"}, headers=hdr)).json()["id"]
            run_id = await _run_with(
                human, agent, rid, hdr, runner, kind="stage", ref=cid,
                board_id=bid, repos=[_repo(commits=[
                    _c("1" * 40, card=tids[0][:8]),            # 一張
                    _c("2" * 40, card=other_card[:8]),         # 別的階段
                    _c("3" * 40, card="f" * 8 if not tids[0].startswith("f" * 8)
                       and not tids[1].startswith("f" * 8) else "e" * 8),
                    _c("4" * 40, card=""),                     # 沒標
                    _c("5" * 40, card=tids[1]),                # 完整 id 也行
                ])])
            by_sha = {r["sha"]: r for r in await _rows(app)}
            assert by_sha["1" * 40]["task_id"] == tids[0]
            assert by_sha["2" * 40]["task_id"] == "", \
                "別的階段的卡不會被前綴撈到，歸到階段"
            assert by_sha["3" * 40]["task_id"] == ""
            assert by_sha["4" * 40]["task_id"] == ""
            assert by_sha["5" * 40]["task_id"] == tids[1]
            for r in by_sha.values():
                assert r["checklist_id"] == cid and r["run_id"] == run_id


async def test_stage_card_prefix_matching_several_cards_stays_on_the_stage(
        tmp_path):
    app, human, agent = await _world(tmp_path, "ambig")
    async with human, agent:
        async with app.router.lifespan_context(app):
            rid, hdr, runner, oid, cid, tids, bid = await _setup(human, agent)
            # 讓兩張卡的 id 共用前綴：直接改欄位（id 是 uuid，造不出共同前綴）
            db = app.state.db
            await db.execute("UPDATE board_task SET id=? WHERE id=?",
                             ("abcdef01" + "0" * 24, tids[0]))
            await db.execute("UPDATE board_task SET id=? WHERE id=?",
                             ("abcdef01" + "1" * 24, tids[1]))
            await db.commit()
            await _run_with(
                human, agent, rid, hdr, runner, kind="stage", ref=cid,
                board_id=bid, repos=[_repo(commits=[
                    _c("1" * 40, card="abcdef01"),               # 兩張
                    _c("2" * 40, card="abcdef01" + "1" * 8)])])  # 一張
            by_sha = {r["sha"]: r for r in await _rows(app)}
            assert by_sha["1" * 40]["task_id"] == ""
            assert by_sha["2" * 40]["task_id"] == "abcdef01" + "1" * 24


async def test_missing_ref_is_still_recorded_with_what_is_known(tmp_path):
    app, human, agent = await _world(tmp_path, "missing")
    async with human, agent:
        async with app.router.lifespan_context(app):
            rid, hdr, runner, oid, cid, tids, bid = await _setup(human, agent)
            await _run_with(human, agent, rid, hdr, runner, ref="gone-card",
                            board_id=bid,
                            repos=[_repo(commits=[_c("1" * 40)])])
            await _run_with(human, agent, rid, hdr, runner, kind="stage",
                            ref="gone-stage", board_id=bid,
                            repos=[_repo("docs", commits=[
                                _c("2" * 40, card="a" * 8)])])
            by_sha = {r["sha"]: r for r in await _rows(app)}
            ticket = by_sha["1" * 40]
            assert (ticket["task_id"], ticket["checklist_id"],
                    ticket["board_id"]) == ("gone-card", "", bid)
            stage = by_sha["2" * 40]
            assert (stage["task_id"], stage["checklist_id"],
                    stage["board_id"]) == ("", "gone-stage", bid)


# ── 輸入 ─────────────────────────────────────────────────────────────

async def test_old_runner_without_commits_changes_nothing(tmp_path):
    """舊 Runner 不帶 commits：沒有資料列，`git_repos_json` 與現在一模一樣。"""
    app, human, agent = await _world(tmp_path, "old")
    async with human, agent:
        async with app.router.lifespan_context(app):
            rid, hdr, runner, oid, cid, tids, bid = await _setup(human, agent)
            run_id = await _run_with(human, agent, rid, hdr, runner,
                                     ref=tids[0], board_id=bid,
                                     repos=[_repo(), _repo("docs")])
            assert await _rows(app) == []
            row = await (await app.state.db.execute(
                "SELECT git_repos_json FROM agent_run WHERE id=?",
                (run_id,))).fetchone()
            assert json.loads(row["git_repos_json"]) == [
                {"repo": "hub", "branch": "develop", "head_before": "b0",
                 "head_after": "b1"},
                {"repo": "docs", "branch": "develop", "head_before": "b0",
                 "head_after": "b1"}]


async def test_new_fields_do_not_leak_into_git_repos_json(tmp_path):
    app, human, agent = await _world(tmp_path, "noleak")
    async with human, agent:
        async with app.router.lifespan_context(app):
            rid, hdr, runner, oid, cid, tids, bid = await _setup(human, agent)
            run_id = await _run_with(
                human, agent, rid, hdr, runner, ref=tids[0], board_id=bid,
                repos=[_repo(commits=[_c("1" * 40)], commits_truncated=True,
                             range_rewritten=True)])
            row = await (await app.state.db.execute(
                "SELECT git_repos_json FROM agent_run WHERE id=?",
                (run_id,))).fetchone()
            assert [set(g) for g in json.loads(row["git_repos_json"])] == [
                {"repo", "branch", "head_before", "head_after"}]


async def test_invalid_commits_are_skipped_without_failing_the_report(
        tmp_path):
    app, human, agent = await _world(tmp_path, "invalid")
    async with human, agent:
        async with app.router.lifespan_context(app):
            rid, hdr, runner, oid, cid, tids, bid = await _setup(human, agent)
            good = _c("c" * 40, "x" * 500, card="NOT-HEX",
                      files=["f" * 3000, "", 7, "ok.txt"])
            bad = [None, "str", 5, [], {}, {"sha": 12},
                   {"sha": "ABCDEF1"},          # 大寫
                   {"sha": "abc12"},             # 太短
                   {"sha": "g" * 40},            # 非十六進位
                   {"sha": "a" * 65},            # 太長
                   _c("short-bad")]
            run_id = await _run_with(
                human, agent, rid, hdr, runner, ref=tids[0], board_id=bid,
                repos=[_repo(commits=[*bad[:6], good, *bad[6:]])])
            rows = await _rows(app)
            assert [r["sha"] for r in rows] == ["c" * 40]
            r = rows[0]
            assert len(r["subject"]) == 200
            assert json.loads(r["files_json"]) == ["f" * 1024, "ok.txt"]
            run = (await human.get(f"/api/runs/{run_id}",
                                   headers=hdr)).json()["run"]
            assert run["status"] == "done"


async def test_counts_are_capped(tmp_path):
    app, human, agent = await _world(tmp_path, "caps")
    async with human, agent:
        async with app.router.lifespan_context(app):
            rid, hdr, runner, oid, cid, tids, bid = await _setup(human, agent)
            commits = [_c(f"{i:040x}", files=[f"f{j}" for j in range(250)])
                       for i in range(1, 251)]
            await _run_with(human, agent, rid, hdr, runner, ref=tids[0],
                            board_id=bid, repos=[_repo(commits=commits)])
            rows = await _rows(app)
            assert len(rows) == 200
            assert len(json.loads(rows[0]["files_json"])) == 200
            assert rows[0]["files_truncated"] == 1


async def test_same_sha_in_two_runs_first_one_wins(tmp_path):
    app, human, agent = await _world(tmp_path, "twice")
    async with human, agent:
        async with app.router.lifespan_context(app):
            rid, hdr, runner, oid, cid, tids, bid = await _setup(human, agent)
            first = await _run_with(
                human, agent, rid, hdr, runner, ref=tids[0], board_id=bid,
                repos=[_repo(commits=[_c("a" * 40, "先到")])])
            await _run_with(
                human, agent, rid, hdr, runner, ref=tids[1], board_id=bid,
                repos=[_repo(commits=[_c("a" * 40, "後到"),
                                      _c("b" * 40, "只有後到這顆")])])
            by_sha = {r["sha"]: r for r in await _rows(app)}
            assert by_sha["a" * 40]["run_id"] == first
            assert by_sha["a" * 40]["task_id"] == tids[0]
            assert by_sha["a" * 40]["subject"] == "先到"
            assert by_sha["b" * 40]["task_id"] == tids[1]
            # 同一個 sha 在不同 repo 是不同的 commit（主鍵含 repo）
            await _run_with(
                human, agent, rid, hdr, runner, ref=tids[1], board_id=bid,
                repos=[_repo("docs", commits=[_c("a" * 40)])])
            assert len(await _rows(app, "sha=?", ("a" * 40,))) == 2


async def test_resending_the_same_report_is_idempotent(tmp_path):
    app, human, agent = await _world(tmp_path, "resend")
    async with human, agent:
        async with app.router.lifespan_context(app):
            rid, hdr, runner, oid, cid, tids, bid = await _setup(human, agent)
            repos = [_repo(commits=[_c("a" * 40), _c("a" * 40, "同一顆重複"),
                                    _c("b" * 40)])]
            run_id = await _run_with(human, agent, rid, hdr, runner,
                                     ref=tids[0], board_id=bid, repos=repos)
            assert [r["sha"] for r in await _rows(app)] == ["a" * 40,
                                                            "b" * 40]
            # 終局之後再送同一份：被當成非法轉移擋下，資料列不變
            again = await agent.post(
                f"/api/runs/{run_id}/report",
                json={"status": "done", "runner_id": str(runner),
                      "git": {"repo": "hub", "repos": repos}},
                headers=runner.headers)
            assert again.status_code == 409
            assert len(await _rows(app)) == 2


async def test_other_kinds_are_ignored(tmp_path):
    app, human, agent = await _world(tmp_path, "kinds")
    async with human, agent:
        async with app.router.lifespan_context(app):
            rid, hdr, runner, oid, cid, tids, bid = await _setup(human, agent)
            await _run_with(human, agent, rid, hdr, runner,
                            kind="investigate", ref=tids[0], board_id=bid,
                            repos=[_repo(commits=[_c("a" * 40)])])
            assert await _rows(app) == []


async def _seq_and_events(app, bid):
    db = app.state.db
    seq = (await (await db.execute(
        "SELECT board_seq FROM board WHERE id=?", (bid,))).fetchone()
    )["board_seq"]
    ev = [r["event_type"] for r in await (await db.execute(
        "SELECT event_type FROM board_event WHERE board_id=?"
        " ORDER BY board_seq", (bid,))).fetchall()]
    return seq, ev


async def _delta(human, bid, after):
    r = await human.get(f"/api/boards/{bid}?after_board_seq={after}",
                        headers={"X-Session-Key": "human-a"})
    assert r.status_code == 200, r.text
    return r.json()


async def _second_stage(human, oid, hdr):
    cid = (await human.post(f"/api/board/objectives/{oid}/checklists",
                            json={"title": "第二階段"}, headers=hdr)
           ).json()["id"]
    tid = (await human.post(f"/api/board/checklists/{cid}/tasks",
                            json={"title": "第二階段的卡"}, headers=hdr)
           ).json()["id"]
    return cid, tid


@pytest.mark.parametrize("kind", ["ticket", "stage"])
async def test_new_commits_reach_the_board_delta(tmp_path, kind):
    """依卡派與依階段派各一：commit 入庫後增量帶回階段列與週期列。週期第一次
    有 commit 時整個週期翻成挑選模式，兄弟階段的列也要回來。"""
    app, human, agent = await _world(tmp_path, f"delta-{kind}")
    async with human, agent:
        async with app.router.lifespan_context(app):
            rid, hdr, runner, oid, cid, tids, bid = await _setup(human, agent)
            sibling, sibling_card = await _second_stage(human, oid, hdr)
            before = (await _delta(human, bid, 0))["board_seq"]
            _, ev_before = await _seq_and_events(app, bid)

            await _run_with(
                human, agent, rid, hdr, runner, kind=kind,
                ref=tids[0] if kind == "ticket" else cid, board_id=bid,
                repos=[_repo(commits=[_c("a" * 40)])])

            snap = await _delta(human, bid, before)
            stages = {c["id"]: (c["release_state"],
                                c["release_required_count"])
                      for c in snap["checklists"]}
            assert stages == {cid: ("pending", 1), sibling: ("pending", 0)}
            assert [(o["id"], o["release_mode"], o["release_remaining"])
                    for o in snap["objectives"]] == [(oid, "pick", 2)]
            # running 與 done 兩次回報都帶同一份 git：只領一個號、記一筆
            seq, ev = await _seq_and_events(app, bid)
            assert seq == before + 1
            assert ev[len(ev_before):] == ["checklist_commits_recorded"]

            # 週期已是挑選模式：之後只推有新 commit 的那個階段
            await _run_with(human, agent, rid, hdr, runner, ref=sibling_card,
                            board_id=bid,
                            repos=[_repo(commits=[_c("b" * 40)])])
            snap = await _delta(human, bid, seq)
            assert [(c["id"], c["release_required_count"])
                    for c in snap["checklists"]] == [(sibling, 1)]
            assert [o["id"] for o in snap["objectives"]] == [oid]


async def test_only_new_rows_on_a_live_stage_move_the_board(tmp_path):
    app, human, agent = await _world(tmp_path, "quiet")
    async with human, agent:
        async with app.router.lifespan_context(app):
            rid, hdr, runner, oid, cid, tids, bid = await _setup(human, agent)
            # 沒帶 commits：不動
            await _run_with(human, agent, rid, hdr, runner, ref=tids[0],
                            board_id=bid, repos=[_repo()])
            baseline, _ = await _seq_and_events(app, bid)

            repos = [_repo(commits=[_c("a" * 40)])]
            await _run_with(human, agent, rid, hdr, runner, ref=tids[0],
                            board_id=bid, repos=repos)
            seq, ev = await _seq_and_events(app, bid)
            assert seq == baseline + 1
            # 同一顆 sha 被另一筆 run 回報：沒有新列，不推號
            await _run_with(human, agent, rid, hdr, runner, ref=tids[1],
                            board_id=bid, repos=repos)
            assert await _seq_and_events(app, bid) == (seq, ev)

            # 階段已軟刪除：回報照樣成功、commit 照記，不推號
            await app.state.db.execute(
                "UPDATE board_checklist SET deleted=1 WHERE id=?", (cid,))
            await app.state.db.commit()
            await _run_with(human, agent, rid, hdr, runner, ref=tids[0],
                            board_id=bid,
                            repos=[_repo(commits=[_c("c" * 40)])])
            assert len(await _rows(app)) == 2
            assert await _seq_and_events(app, bid) == (seq, ev)

            # 沒有板、房列也不在的舊階段列：沒有軸可領號，回報照收、commit 照記
            db = app.state.db
            await db.execute("PRAGMA foreign_keys=OFF")
            await db.execute(
                "UPDATE board_checklist SET deleted=0, board_id='',"
                " room_id='gone-room' WHERE id=?", (cid,))
            await db.commit()
            await db.execute("PRAGMA foreign_keys=ON")
            await _run_with(human, agent, rid, hdr, runner, kind="stage",
                            ref=cid, board_id=bid,
                            repos=[_repo(commits=[_c("d" * 40)])])
            assert len(await _rows(app)) == 3
            assert await _seq_and_events(app, bid) == (seq, ev)


async def test_new_commits_wake_every_room_on_the_board(tmp_path, monkeypatch):
    app, human, agent = await _world(tmp_path, "wake")
    async with human, agent:
        async with app.router.lifespan_context(app):
            rid, hdr, runner, oid, cid, tids, bid = await _setup(human, agent)
            other = await _ops_room(human)
            await _attach(human, bid, other)
            woken: list[str] = []
            real = RoomEvents.notify

            async def spy(self, room_id):
                woken.append(room_id)
                await real(self, room_id)

            monkeypatch.setattr(RoomEvents, "notify", spy)
            await _run_with(human, agent, rid, hdr, runner, ref=tids[0],
                            board_id=bid,
                            repos=[_repo(commits=[_c("a" * 40)])])
            assert other in woken


# ── 讀取端點 ─────────────────────────────────────────────────────────

async def test_stage_commits_endpoint_contents_order_and_scope(tmp_path):
    app, human, agent = await _world(tmp_path, "read")
    async with human, agent:
        async with app.router.lifespan_context(app):
            rid, hdr, runner, oid, cid, tids, bid = await _setup(human, agent)
            other_cid = (await human.post(
                f"/api/board/objectives/{oid}/checklists",
                json={"title": "別的階段"}, headers=hdr)).json()["id"]
            other_card = (await human.post(
                f"/api/board/checklists/{other_cid}/tasks",
                json={"title": "別階段的卡"}, headers=hdr)).json()["id"]
            r1 = await _run_with(
                human, agent, rid, hdr, runner, ref=tids[0], board_id=bid,
                repos=[_repo("hub", commits=[_c("1" * 40, "hub-1"),
                                             _c("2" * 40, "hub-2")]),
                       _repo("app", commits=[_c("3" * 40, "app-1")])])
            r2 = await _run_with(
                human, agent, rid, hdr, runner, kind="stage", ref=cid,
                board_id=bid,
                repos=[_repo("hub", commits=[
                    _c("4" * 40, "hub-3", card=tids[1][:8])])])
            await _run_with(human, agent, rid, hdr, runner, ref=other_card,
                            board_id=bid,
                            repos=[_repo(commits=[_c("5" * 40, "別階段")])])

            r = await human.get(
                f"/api/boards/{bid}/checklists/{cid}/commits", headers=hdr)
            assert r.status_code == 200, r.text
            commits = r.json()["commits"]
            assert [(c["repo"], c["subject"]) for c in commits] == [
                ("app", "app-1"), ("hub", "hub-1"), ("hub", "hub-2"),
                ("hub", "hub-3")]
            first = commits[1]
            assert set(first) >= {"repo", "sha", "subject", "is_merge",
                                  "task_id", "run_id", "released_run_id",
                                  "files", "created_at"}
            assert (first["task_id"], first["run_id"], first["files"],
                    first["released_run_id"]) == (tids[0], r1, ["a.txt"], "")
            assert commits[3]["task_id"] == tids[1]
            assert commits[3]["run_id"] == r2

            # 另一個階段只看得到自己的
            other = (await human.get(
                f"/api/boards/{bid}/checklists/{other_cid}/commits",
                headers=hdr)).json()["commits"]
            assert [c["subject"] for c in other] == ["別階段"]
            # 階段不屬於這塊板：404
            bad = await human.get(
                f"/api/boards/{bid}/checklists/nope/commits", headers=hdr)
            assert bad.status_code == 404


async def test_stage_commits_endpoint_permissions(tmp_path):
    app, human, agent = await _world(tmp_path, "perm")
    async with human, agent:
        async with app.router.lifespan_context(app):
            rid, hdr, runner, oid, cid, tids, bid = await _setup(human, agent)
            url = f"/api/boards/{bid}/checklists/{cid}/commits"
            # 不是這塊板的成員：與讀板同一個 403
            r = await human.get(url, headers={
                "X-Session-Key": "human-nobody"})
            assert r.status_code == 403
            assert r.json()["detail"]["code"] == "not_board_member"
            # 板的成員讀得到
            ok = await human.get(url, headers=hdr)
            assert ok.status_code == 200 and ok.json() == {"commits": []}
            # 沒有憑證
            anon = await human.get(url, headers={"Authorization": ""})
            assert anon.status_code in (401, 403)


async def test_readonly_token_cannot_read_stage_commits(tmp_path):
    app, human, agent = await _world(tmp_path, "ro")
    async with human, agent:
        async with app.router.lifespan_context(app):
            rid, hdr, runner, oid, cid, tids, bid = await _setup(human, agent)
            t = await human.post("/api/tokens",
                                 json={"label": "唯讀", "audience": "readonly"})
            assert t.status_code == 200, t.text
            r = await human.get(
                f"/api/boards/{bid}/checklists/{cid}/commits",
                headers={"Authorization": f"Bearer {t.json()['token']}"})
            assert r.status_code == 403
            assert r.json()["detail"]["code"] == "readonly_token_forbidden"


# ── 舊庫 ─────────────────────────────────────────────────────────────

async def test_existing_db_at_current_version_gets_the_table_without_a_bump(
        tmp_path):
    """已在目前版次的舊庫（沒有這張表）開啟後表存在、版本不變。"""
    path = str(tmp_path / "old.db")
    db = await open_db(path)
    await db.close()
    async with aiosqlite.connect(path) as raw:
        await raw.execute("DROP TABLE agent_run_commit")
        await raw.execute(f"PRAGMA user_version={DATA_VERSION}")
        await raw.commit()
        tables = {r[0] for r in await (await raw.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")).fetchall()}
        assert "agent_run_commit" not in tables

    db = await open_db(path)
    try:
        cols = {r[1] for r in await (await db.execute(
            "PRAGMA table_info(agent_run_commit)")).fetchall()}
        assert {"run_id", "repo", "sha", "seq", "subject", "files_json",
                "files_truncated", "is_merge", "board_id", "checklist_id",
                "task_id", "released_run_id", "created_at"} == cols
        idx = {r[1] for r in await (await db.execute(
            "PRAGMA index_list(agent_run_commit)")).fetchall()}
        assert {"idx_agent_run_commit_checklist",
                "idx_agent_run_commit_run"} <= idx
        assert (await (await db.execute(
            "PRAGMA user_version")).fetchone())[0] == DATA_VERSION
    finally:
        await db.close()


# ── 依階段派的 ticket run ────────────────────────────────────────────

async def test_ticket_run_on_a_stage_ref_belongs_to_the_stage(tmp_path):
    """ticket 的 `ref` 是階段 id 時照階段歸屬：`checklist_id` 是那個階段、
    `task_id` 只由 card 前綴決定，不會被填成階段 id。"""
    app, human, agent = await _world(tmp_path, "stageref")
    async with human, agent:
        async with app.router.lifespan_context(app):
            rid, hdr, runner, oid, cid, tids, bid = await _setup(human, agent)
            run_id = await _run_with(
                human, agent, rid, hdr, runner, ref=cid, board_id=bid,
                repos=[_repo(commits=[
                    _c("1" * 40, card=tids[0][:8]),
                    _c("2" * 40, card=""),
                    # ticket 提示詞叫 agent 用 ref 前 8 碼：ref 是階段時對不到卡
                    _c("3" * 40, card=cid[:8])])])
            r = await human.get(
                f"/api/boards/{bid}/checklists/{cid}/commits", headers=hdr)
            assert r.status_code == 200, r.text
            assert [(c["sha"], c["task_id"], c["run_id"])
                    for c in r.json()["commits"]] == [
                ("1" * 40, tids[0], run_id), ("2" * 40, "", run_id),
                ("3" * 40, "", run_id)]
            for row in await _rows(app):
                assert (row["checklist_id"], row["board_id"]) == (cid, bid)


async def test_migration_repairs_rows_that_stored_a_stage_id_as_task_id(
        tmp_path):
    """版次 16：`task_id` 是階段 id 且沒有 `checklist_id` 的列搬回階段；
    其他列不動，重跑無副作用。"""
    path = str(tmp_path / "old.db")
    db = await open_db(path)
    await db.execute("PRAGMA foreign_keys=OFF")
    await db.execute(
        "INSERT INTO board_checklist (id, objective_id, room_id, title,"
        " created_at) VALUES ('stage1','o1','r1','階段','t')")
    for sha, checklist_id, task_id in (
            ("broken", "", "stage1"), ("card", "stage1", "card1"),
            ("gone", "", "gone-card"), ("onstage", "stage1", "")):
        await db.execute(
            "INSERT INTO agent_run_commit (run_id, repo, sha, checklist_id,"
            " task_id, created_at) VALUES ('run1','hub',?,?,?,'t')",
            (sha, checklist_id, task_id))
    await db.execute("PRAGMA user_version=15")
    await db.commit()
    await db.close()

    expected = {"broken": ("stage1", ""), "card": ("stage1", "card1"),
                "gone": ("", "gone-card"), "onstage": ("stage1", "")}
    for _ in range(2):
        db = await open_db(path)
        try:
            rows = await (await db.execute(
                "SELECT sha, checklist_id, task_id FROM agent_run_commit"
            )).fetchall()
            assert {r["sha"]: (r["checklist_id"], r["task_id"])
                    for r in rows} == expected
            assert (await (await db.execute(
                "PRAGMA user_version")).fetchone())[0] == DATA_VERSION
            await db.execute("PRAGMA user_version=15")
            await db.commit()
        finally:
            await db.close()
