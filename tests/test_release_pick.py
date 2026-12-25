"""挑選上版（1.3.1 第 6 項，Hub 部分）。

這份檔案守的幾條不變式，每一條都對應一個**安靜的錯誤**：

- 舊模式被動到：週期底下沒有 commit 紀錄時，候選、spec、完成條件都得與
  挑選上版出現之前一模一樣
- 必要集合算錯：merge commit、沒有穩定分支的 repo 被算進「還沒上版」，
  階段永遠停在 pending，完成閘卡死
- spec 收了 client 給的 sha：上版範圍變成呼叫端說了算
- 回報標記漏標／錯標：成功的 repo 沒標（階段永遠 partial），或失敗的 repo
  被標成已上版（那些 commit 再也進不了下一次）
- 鎖定有縫：上過版的週期被打回、被隨手記、被塞進新階段，板上寫的與穩定
  分支上的不再是同一件事
- 出口越權：agent 或不在工作房的人把階段標成不上版
"""

import json

import pytest
from test_board_release import (DASH, _board_id, _clients, _heartbeat, _join_agent,
                                _join_human, _ops_room, _register_runner,
                                _report, _tree)
from test_run_commits import _c, _repo, _run_with

from chatroom_server.db import DATA_VERSION, open_db

pytestmark = pytest.mark.asyncio


def _sha(n: int) -> str:
    return f"{n:040x}"


def _code(r) -> str:
    return r.json()["detail"]["code"]


async def _world(tmp_path, name):
    return _clients(tmp_path, name)


DASH_PICK = {**DASH, "capabilities": ["release_pick"]}


async def _setup(human, agent, stages=2):
    """ops 房＋執行器（宣告了 release_pick）＋一個週期，底下 `stages`
    個階段各一張卡。"""
    rid = await _ops_room(human)
    hdr = await _join_human(human, rid)
    runner = await _register_runner(agent)
    await _heartbeat(agent, runner, DASH_PICK)
    oid, cid, tids = await _tree(human, rid, hdr, tasks=1)
    bid = await _board_id(human, oid)
    w = {"rid": rid, "hdr": hdr, "runner": runner, "oid": oid, "bid": bid,
         "cids": [cid], "tids": [tids[0]]}
    for i in range(1, stages):
        c = (await human.post(f"/api/board/objectives/{oid}/checklists",
                              json={"title": f"階段{i + 1}"},
                              headers=hdr)).json()["id"]
        t = (await human.post(f"/api/board/checklists/{c}/tasks",
                              json={"title": f"卡{i + 1}"},
                              headers=hdr)).json()["id"]
        w["cids"].append(c)
        w["tids"].append(t)
    return w


async def _commit_run(human, agent, w, stage, repos):
    """`stage`（0 起算）的那張卡跑一筆 ticket，終局回報帶 commits。"""
    return await _run_with(human, agent, w["rid"], w["hdr"], w["runner"],
                           ref=w["tids"][stage], board_id=w["bid"],
                           repos=repos)


async def _verify(human, agent, w, release=None):
    """全部階段收尾 → agent 送審 → 人類確認（可順手上版）。回 response。"""
    hdr, oid = w["hdr"], w["oid"]
    for cid, tid in zip(w["cids"], w["tids"]):
        await human.post(f"/api/board/tasks/{tid}/status",
                         json={"status": "in_progress"}, headers=hdr)
        await human.post(f"/api/board/tasks/{tid}/status",
                         json={"status": "done"}, headers=hdr)
        r = await human.post(f"/api/board/checklists/{cid}/status",
                             json={"status": "done"}, headers=hdr)
        assert r.status_code == 200, r.text
    sender = await _join_agent(agent, w["rid"], "claude-worker", "工人")
    r = await agent.post(f"/api/board/objectives/{oid}/review",
                         headers=sender)
    assert r.status_code == 200, r.text
    r = await human.post(f"/api/board/objectives/{oid}/verify",
                         json=({"release": release} if release else {}),
                         headers=hdr)
    assert r.status_code == 200, r.text
    return r.json()


async def _cands(human, w):
    r = await human.get(
        f"/api/board/objectives/{w['oid']}/release/candidates",
        headers=w["hdr"])
    assert r.status_code == 200, r.text
    return r.json()


def _rel(w, stages, repos=("hub",), **extra):
    body = {"repos": [{"name": n, "source_branch": "develop"} for n in repos]}
    if stages is not None:
        body["stages"] = [w["cids"][i] if isinstance(i, int) else i
                          for i in stages]
    body.update(extra)
    return body


async def _post_release(human, w, body):
    return await human.post(f"/api/board/objectives/{w['oid']}/release",
                            json=body, headers=w["hdr"])


async def _spec(app, run_id):
    row = await (await app.state.db.execute(
        "SELECT spec_json FROM agent_run WHERE id=?", (run_id,))).fetchone()
    return json.loads(row["spec_json"])


async def _run_release(agent, w, run_id, status, picked=None, reason="",
                       repos=None):
    """領走 release run、回報 running，再回報終局（可帶逐 repo 的 picked）。"""
    c = await agent.post(f"/api/runners/{w['runner']}/claim",
                         headers=w["runner"].headers)
    assert c.status_code == 200 and c.json()["run"]["id"] == run_id, c.text
    await _report(agent, w["runner"], run_id, "running")
    git = {"repo": "hub", "branch": "", "head_before": "", "head_after": "",
           "repos": repos if repos is not None else [
               {"repo": n, "branch": "main", "head_before": "m1",
                "head_after": "m2", "picked": list(v)}
               for n, v in (picked or {}).items()]}
    r = await agent.post(
        f"/api/runs/{run_id}/report",
        json={"status": status, "runner_id": str(w["runner"]),
              "reason": reason, "git": git}, headers=w["runner"].headers)
    assert r.status_code == 200, r.text
    return r


async def _set_run(app, run_id, status):
    await app.state.db.execute(
        "UPDATE agent_run SET status=? WHERE id=?", (status, run_id))
    await app.state.db.commit()


async def _released_map(app):
    rows = await (await app.state.db.execute(
        "SELECT repo, sha, released_run_id FROM agent_run_commit")).fetchall()
    return {(r["repo"], r["sha"]): r["released_run_id"] for r in rows}


async def _std(human, agent):
    """兩個階段。階段1：hub h1(a.py) h2(b.py)、docs d1；階段2：hub h3(a.py)。"""
    w = await _setup(human, agent, stages=2)
    await _commit_run(human, agent, w, 0, [
        _repo("hub", commits=[_c(_sha(1), "h1", files=["a.py"]),
                              _c(_sha(2), "h2", files=["b.py"])],
              before="s0", after="s1"),
        _repo("docs", commits=[_c(_sha(3), "d1", files=["d.md"])],
              before="d0", after="d1")])
    await _commit_run(human, agent, w, 1, [
        _repo("hub", commits=[_c(_sha(4), "h3", files=["a.py"])],
              before="s1", after="s2")])
    return w


async def _lock(human, agent, app):
    """標準場景＋階段2 上版成功（hub 的 h3）⇒ 週期已鎖定、階段1 pending。"""
    w = await _std(human, agent)
    await _verify(human, agent, w)
    r = await _post_release(human, w, _rel(w, [1], repos=("hub",)))
    assert r.status_code == 200, r.text
    run_id = r.json()["run"]["id"]
    await _run_release(agent, w, run_id, "done", picked={"hub": [_sha(4)]})
    fix_id = r.json()["fix_run"]["id"]
    await _set_run(app, fix_id, "done")
    w["release_run"], w["fix_run"] = run_id, fix_id
    return w


# ── 模式判定 ─────────────────────────────────────────────────────────

async def test_merge_mode_candidates_have_no_pick_fields_and_reject_stages(
        tmp_path):
    """沒有任何 commit 紀錄＝舊模式：候選不帶新欄位、spec 沒有 mode、
    帶 stages 就 422。"""
    app, human, agent = await _world(tmp_path, "merge")
    async with human, agent:
        async with app.router.lifespan_context(app):
            w = await _setup(human, agent, stages=1)
            # 舊執行器：動過 repo 但不帶 commits
            await _run_with(human, agent, w["rid"], w["hdr"], w["runner"],
                            ref=w["tids"][0], board_id=w["bid"],
                            repos=[_repo("hub", before="s0", after="s1")])
            await _verify(human, agent, w)
            body = await _cands(human, w)
            for k in ("mode", "stages", "merge_commits", "stage_deps",
                      "remaining", "untracked_runs"):
                assert k not in body
            assert body["possible"] is True
            r = await _post_release(human, w, _rel(w, [0]))
            assert r.status_code == 422, r.text
            assert _code(r) == "release_stages_not_applicable"
            r = await _post_release(human, w, _rel(w, None))
            assert r.status_code == 200, r.text
            spec = await _spec(app, r.json()["run"]["id"])
            assert "mode" not in spec and "stages" not in spec
            assert all("commits" not in x for x in spec["repos"])
            snap = (await human.get(f"/api/rooms/{w['rid']}/board",
                                    headers=w["hdr"])).json()
            o = next(x for x in snap["objectives"] if x["id"] == w["oid"])
            assert (o["release_mode"], o["release_locked"],
                    o["release_remaining"]) == ("merge", False, 0)
            assert all(c["release_state"] is None
                       for c in snap["checklists"])


async def test_mixed_cycle_is_pick_mode_and_reports_untracked_runs(tmp_path):
    app, human, agent = await _world(tmp_path, "mixed")
    async with human, agent:
        async with app.router.lifespan_context(app):
            w = await _setup(human, agent, stages=2)
            # 階段1：換版前跑的（動過 repo、沒有 commit 紀錄）
            await _commit_run(human, agent, w, 0, [
                _repo("hub", before="s0", after="s1")])
            # 階段2：有紀錄
            await _commit_run(human, agent, w, 1, [
                _repo("hub", commits=[_c(_sha(1))], before="s1",
                      after="s2")])
            await _verify(human, agent, w)
            body = await _cands(human, w)
            assert body["mode"] == "pick"
            assert body["untracked_runs"] == {
                "count": 1,
                "stages": [{"checklist_id": w["cids"][0], "title": "Hub 端",
                            "count": 1}]}
            by = {s["checklist_id"]: s for s in body["stages"]}
            # 沒有 commit 紀錄的階段也是 pending（必要集合為 0，不可勾選）
            assert by[w["cids"][0]]["state"] == "pending"
            assert by[w["cids"][0]]["required_count"] == 0
            assert by[w["cids"][0]]["selectable"] is False
            assert by[w["cids"][1]]["state"] == "pending"


# ── 候選 ─────────────────────────────────────────────────────────────

async def test_candidate_stages_required_set_merge_and_nonparticipating(
        tmp_path):
    """必要集合＝參與上版的 repo 裡的非 merge commit。merge 照列但不計入、
    另列警示；沒有穩定分支的 repo 不列也不計；只有 merge 或沒有 commit 的
    階段是 pending（必要集合為 0），但不可勾選。"""
    app, human, agent = await _world(tmp_path, "cand")
    async with human, agent:
        async with app.router.lifespan_context(app):
            w = await _setup(human, agent, stages=3)
            await _commit_run(human, agent, w, 0, [
                _repo("hub", commits=[
                    _c(_sha(1), "h1"),
                    _c(_sha(2), "merge it", is_merge=True)],
                    before="s0", after="s1"),
                _repo("docs", commits=[_c(_sha(3), "d1")],
                      before="d0", after="d1"),
                # DASH 裡 app 沒有穩定分支：不參與
                _repo("app", commits=[_c(_sha(9), "a1")],
                      before="a0", after="a1")])
            await _commit_run(human, agent, w, 1, [
                _repo("hub", commits=[_c(_sha(5), "only merge",
                                         is_merge=True)],
                      before="s1", after="s2")])
            await _commit_run(human, agent, w, 2, [
                _repo("app", commits=[_c(_sha(10), "a2")],
                      before="a1", after="a2")])
            await _verify(human, agent, w)
            body = await _cands(human, w)
            assert body["mode"] == "pick"
            s1, s2, s3 = body["stages"]
            assert (s1["state"], s2["state"], s3["state"]) == (
                "pending", "pending", "pending")
            assert (s2["required_count"], s3["required_count"]) == (0, 0)
            assert s1["selectable"] is True and s2["selectable"] is False
            assert [r["name"] for r in s1["repos"]] == ["docs", "hub"]
            hub = next(r for r in s1["repos"] if r["name"] == "hub")
            assert hub["commits"] == [
                {"sha": _sha(1), "subject": "h1", "is_merge": False,
                 "task_id": w["tids"][0], "released": False},
                {"sha": _sha(2), "subject": "merge it", "is_merge": True,
                 "task_id": w["tids"][0], "released": False}]
            assert s3["repos"] == []
            assert body["merge_commits"] == [
                {"checklist_id": w["cids"][0], "repo": "hub",
                 "sha": _sha(2), "subject": "merge it"},
                {"checklist_id": w["cids"][1], "repo": "hub",
                 "sha": _sha(5), "subject": "only merge"}]
            assert body["remaining"] == 3
            assert body["untracked_runs"] == {"count": 0, "stages": []}


async def test_stage_deps_overlap_truncation_and_released_edges(tmp_path):
    app, human, agent = await _world(tmp_path, "deps")
    async with human, agent:
        async with app.router.lifespan_context(app):
            w = await _setup(human, agent, stages=3)
            await _commit_run(human, agent, w, 0, [
                _repo("hub", commits=[_c(_sha(1), files=["a.py", "b.py"])],
                      before="s0", after="s1")])
            await _commit_run(human, agent, w, 1, [
                _repo("hub", commits=[_c(_sha(2), files=["a.py", "z.py"])],
                      before="s1", after="s2")])
            # 階段3：檔案清單被截斷 ⇒ 視為與前面兩個階段都有重疊
            await _commit_run(human, agent, w, 2, [
                _repo("hub", commits=[{**_c(_sha(3), files=["q.py"]),
                                       "files_truncated": True}],
                      before="s2", after="s3")])
            await _verify(human, agent, w)
            body = await _cands(human, w)
            c0, c1, c2 = w["cids"]
            edges = {(e["stage"], e["needs"], e["repo"]): e["files"]
                     for e in body["stage_deps"]}
            assert edges == {(c1, c0, "hub"): ["a.py"],
                             (c2, c0, "hub"): [],
                             (c2, c1, "hub"): []}
            # 階段1 已上版 ⇒ 不再產生以它為 needs 的邊
            db = app.state.db
            await db.execute(
                "UPDATE agent_run_commit SET released_run_id='r1'"
                " WHERE sha=?", (_sha(1),))
            await db.commit()
            body = await _cands(human, w)
            assert {(e["stage"], e["needs"]) for e in body["stage_deps"]} \
                == {(c2, c1)}


# ── 上版請求 ─────────────────────────────────────────────────────────

async def test_release_request_validation(tmp_path):
    app, human, agent = await _world(tmp_path, "validate")
    async with human, agent:
        async with app.router.lifespan_context(app):
            w = await _std(human, agent)
            # 另一個週期的階段
            _o, other_cid, _t = await _tree(
                human, w["rid"], w["hdr"], title="別的週期")
            await _verify(human, agent, w)

            r = await _post_release(human, w, _rel(w, None))
            assert r.status_code == 422 and _code(r) == "release_stages_required"
            r = await _post_release(human, w, _rel(w, []))
            assert r.status_code == 422 and _code(r) == "release_stages_required"
            r = await _post_release(human, w, _rel(w, [other_cid]))
            assert r.status_code == 409
            assert _code(r) == "release_stage_not_in_objective"
            # 勾的階段在 docs 也有 commit，請求卻只帶 hub ⇒ 不允許半套
            r = await _post_release(human, w, _rel(w, [0], repos=("hub",)))
            assert r.status_code == 409 and _code(r) == "release_repo_missing"
            assert r.json()["detail"]["repos"] == ["docs"]
            # repo 不在候選
            r = await _post_release(human, w, _rel(
                w, [0], repos=("hub", "docs", "nope")))
            assert r.status_code == 409
            assert _code(r) == "release_repo_not_eligible"
            # 不收 client 給的 sha（多出來的欄位被忽略，spec 照 DB 組）
            body = _rel(w, [1], repos=("hub",), commits=["f" * 40])
            body["repos"][0]["commits"] = ["f" * 40]
            r = await _post_release(human, w, body)
            assert r.status_code == 200, r.text
            spec = await _spec(app, r.json()["run"]["id"])
            assert spec["repos"][0]["commits"] == [_sha(4)]


async def test_release_spec_shape_matches_the_contract(tmp_path):
    app, human, agent = await _world(tmp_path, "spec")
    async with human, agent:
        async with app.router.lifespan_context(app):
            w = await _std(human, agent)
            await _verify(human, agent, w)
            r = await _post_release(human, w, _rel(
                w, [0, 1], repos=("hub", "docs"), tag="v1"))
            assert r.status_code == 200, r.text
            spec = await _spec(app, r.json()["run"]["id"])
            repos = {x["name"]: x for x in spec.pop("repos")}
            assert spec.pop("room_id") == w["rid"]
            assert spec == {
                "objective_id": w["oid"], "objective_title": "週期一",
                "tag": "v1", "mode": "pick", "move_tag": False,
                "stages": [{"checklist_id": w["cids"][0], "title": "Hub 端"},
                           {"checklist_id": w["cids"][1], "title": "階段2"}]}
            assert repos["hub"] == {
                "name": "hub", "source_branch": "develop",
                "stable_branch": "main",
                "commits": [_sha(1), _sha(2), _sha(4)]}
            assert repos["docs"]["commits"] == [_sha(3)]
            # fix 的 spec 帶著同一份 repos／commits，另加 mode、stages
            fix = await _spec(app, r.json()["fix_run"]["id"])
            assert fix["mode"] == "pick" and len(fix["stages"]) == 2
            assert fix["repos"] == (await _spec(
                app, r.json()["run"]["id"]))["repos"]


async def test_repo_without_picks_is_left_out_of_the_spec(tmp_path):
    app, human, agent = await _world(tmp_path, "leftout")
    async with human, agent:
        async with app.router.lifespan_context(app):
            w = await _std(human, agent)
            await _verify(human, agent, w)
            # 階段2 只動 hub；docs 也帶上不會進 spec
            r = await _post_release(human, w, _rel(
                w, [1], repos=("hub", "docs")))
            assert r.status_code == 200, r.text
            spec = await _spec(app, r.json()["run"]["id"])
            assert [x["name"] for x in spec["repos"]] == ["hub"]
            await _run_release(agent, w, r.json()["run"]["id"], "failed",
                               reason="release_partial", repos=[])
            await _set_run(app, r.json()["fix_run"]["id"], "failed")
            # 只請求 docs 去上階段2：docs 沒東西可撿，而 hub 有 ⇒ 半套，409
            r = await _post_release(human, w, _rel(w, [1], repos=("docs",)))
            assert r.status_code == 409
            assert _code(r) == "release_repo_missing"


async def test_released_skipped_and_empty_stages_are_not_selectable(tmp_path):
    app, human, agent = await _world(tmp_path, "notsel")
    async with human, agent:
        async with app.router.lifespan_context(app):
            w = await _setup(human, agent, stages=3)
            await _commit_run(human, agent, w, 0, [
                _repo("hub", commits=[_c(_sha(1))], before="s0",
                      after="s1")])
            await _commit_run(human, agent, w, 1, [
                _repo("hub", commits=[_c(_sha(2))], before="s1",
                      after="s2")])
            await _verify(human, agent, w)
            db = app.state.db
            await db.execute("UPDATE agent_run_commit SET released_run_id='x'"
                             " WHERE sha=?", (_sha(1),))
            await db.execute(
                "UPDATE board_checklist SET release_skip_reason='不要'"
                " WHERE id=?", (w["cids"][1],))
            await db.commit()
            for i, state in ((0, "released"), (1, "skipped"), (2, "pending")):
                r = await _post_release(human, w, _rel(w, [i]))
                assert r.status_code == 409, r.text
                d = r.json()["detail"]
                assert d["code"] == "release_stage_not_selectable"
                assert d["release_state"] == state


# ── 回報標記 ─────────────────────────────────────────────────────────

async def test_report_marks_only_successful_repos_and_spec_commits(tmp_path):
    app, human, agent = await _world(tmp_path, "mark")
    async with human, agent:
        async with app.router.lifespan_context(app):
            w = await _std(human, agent)
            await _verify(human, agent, w)
            r = await _post_release(human, w, _rel(
                w, [0, 1], repos=("hub", "docs")))
            run_id = r.json()["run"]["id"]
            before_seq = (await (await app.state.db.execute(
                "SELECT board_seq FROM board WHERE id=?",
                (w["bid"],))).fetchone())["board_seq"]
            # hub 推成功（多報一顆 spec 裡沒有的與一個壞元素），docs 失敗
            # （沒有 picked 的條目是 push 失敗的殘局）
            await _run_release(agent, w, run_id, "failed",
                               reason="release_partial", repos=[
                {"repo": "hub", "branch": "main", "head_before": "m1",
                 "head_after": "m2",
                 "picked": [_sha(1), _sha(2), _sha(4), "e" * 40, 5]},
                {"repo": "docs", "branch": "main", "head_before": "m1",
                 "head_after": "m9"}])
            got = await _released_map(app)
            assert got[("hub", _sha(1))] == run_id
            assert got[("hub", _sha(2))] == run_id
            assert got[("hub", _sha(4))] == run_id
            assert got[("docs", _sha(3))] == ""
            assert ("hub", "e" * 40) not in got
            # 成功的 repo 不進 git_repos_json，失敗的才是 resume 的依據
            repos_json = json.loads((await (await app.state.db.execute(
                "SELECT git_repos_json FROM agent_run WHERE id=?",
                (run_id,))).fetchone())["git_repos_json"])
            assert [e["repo"] for e in repos_json] == ["docs"]
            # 階段1 partial（docs 還沒上）、階段2 released；增量帶得到
            body = await _cands(human, w)
            assert [s["state"] for s in body["stages"]] == [
                "partial", "released"]
            snap = (await human.get(
                f"/api/boards/{w['bid']}?after_board_seq={before_seq}",
                headers={"X-Session-Key": "human-a"})).json()
            assert {c["id"]: c["release_state"]
                    for c in snap["checklists"]} == {
                w["cids"][0]: "partial", w["cids"][1]: "released"}
            o = next(x for x in snap["objectives"] if x["id"] == w["oid"])
            assert (o["release_mode"], o["release_locked"],
                    o["release_remaining"]) == ("pick", True, 1)
            ev = await (await app.state.db.execute(
                "SELECT COUNT(*) AS n FROM board_event WHERE board_id=?"
                " AND event_type='objective_release_picked'",
                (w["bid"],))).fetchone()
            assert ev["n"] == 1
            # 重送同一份終局回報：409，標記不變
            rep = await agent.post(
                f"/api/runs/{run_id}/report",
                json={"status": "failed", "runner_id": str(w["runner"]),
                      "git": {"repos": [{"repo": "docs",
                                         "picked": [_sha(3)]}]}},
                headers=w["runner"].headers)
            assert rep.status_code == 409
            assert (await _released_map(app))[("docs", _sha(3))] == ""
            # 只剩 docs：下一次請求只會帶尚未上版的 commit
            await _set_run(app, r.json()["fix_run"]["id"], "failed")
            r2 = await _post_release(human, w, _rel(
                w, [0], repos=("hub", "docs")))
            assert r2.status_code == 200, r2.text
            spec = await _spec(app, r2.json()["run"]["id"])
            assert [x["name"] for x in spec["repos"]] == ["docs"]
            assert spec["repos"][0]["commits"] == [_sha(3)]


async def test_old_runner_without_picked_marks_nothing_but_leaves_a_trace(
        tmp_path, caplog):
    app, human, agent = await _world(tmp_path, "oldrunner")
    async with human, agent:
        async with app.router.lifespan_context(app):
            w = await _std(human, agent)
            await _verify(human, agent, w)
            r = await _post_release(human, w, _rel(w, [1], repos=("hub",)))
            run_id = r.json()["run"]["id"]
            with caplog.at_level("WARNING"):
                await _run_release(agent, w, run_id, "done", repos=[])
            assert all(v == "" for v in (await _released_map(app)).values())
            assert any("picked" in m for m in caplog.messages)
            detail = json.loads((await (await app.state.db.execute(
                "SELECT detail_json FROM agent_run_event WHERE run_id=?"
                " AND to_status='done'", (run_id,))).fetchone())
                ["detail_json"])
            assert detail["release_pick"]["unreported_repos"] == ["hub"]
            assert detail["release_pick"]["marked"] == 0
            # 沒有 commit 被標成已上版 ⇒ Hub 不認為上過版（鎖定只看標記）
            assert (await _cands(human, w))["stages"][1]["state"] == "pending"


# ── 鎖定 ─────────────────────────────────────────────────────────────

async def test_locked_objective_cannot_be_reopened(tmp_path):
    app, human, agent = await _world(tmp_path, "lockreopen")
    async with human, agent:
        async with app.router.lifespan_context(app):
            w = await _lock(human, agent, app)
            r = await human.post(
                f"/api/board/objectives/{w['oid']}/reopen", headers=w["hdr"])
            assert r.status_code == 409, r.text
            assert _code(r) == "objective_release_locked"
            row = await (await app.state.db.execute(
                "SELECT status FROM board_objective WHERE id=?",
                (w["oid"],))).fetchone()
            assert row["status"] == "verified"


async def test_release_fix_agent_gets_a_409_on_a_locked_objective(tmp_path):
    app, human, agent = await _world(tmp_path, "lockfix")
    async with human, agent:
        async with app.router.lifespan_context(app):
            w = await _std(human, agent)
            await _verify(human, agent, w)
            r = await _post_release(human, w, _rel(w, [1], repos=("hub",)))
            run_id, fix_id = (r.json()["run"]["id"],
                              r.json()["fix_run"]["id"])
            # hub 推上去了，整筆 run 因別的原因 failed ⇒ fix 被領走
            await _run_release(agent, w, run_id, "failed",
                               reason="release_partial",
                               picked={"hub": [_sha(4)]})
            c = await agent.post(f"/api/runners/{w['runner']}/claim",
                                 headers=w["runner"].headers)
            assert c.json()["run"]["id"] == fix_id
            await _report(agent, w["runner"], fix_id, "running")
            fixer = await _join_agent(human, w["rid"],
                                      f"claude-run-{fix_id}", "修復者")
            rr = await human.post(
                f"/api/board/objectives/{w['oid']}/reopen", headers=fixer)
            assert rr.status_code == 409, rr.text
            assert _code(rr) == "objective_release_locked"


async def test_every_door_into_a_locked_objective_stays_shut(tmp_path):
    """逐一試所有能讓週期回到 active、或在它底下新增階段／卡的入口。"""
    app, human, agent = await _world(tmp_path, "doors")
    async with human, agent:
        async with app.router.lifespan_context(app):
            w = await _lock(human, agent, app)
            hdr, oid, db = w["hdr"], w["oid"], app.state.db
            key = {"X-Session-Key": "human-a"}

            async def counts():
                a = await (await db.execute(
                    "SELECT COUNT(*) AS n FROM board_checklist")).fetchone()
                b = await (await db.execute(
                    "SELECT COUNT(*) AS n FROM board_task")).fetchone()
                return a["n"], b["n"]

            before = await counts()
            # 1. 建階段
            r = await human.post(f"/api/board/objectives/{oid}/checklists",
                                 json={"title": "新階段"}, headers=hdr)
            assert r.status_code == 409, r.text
            # 2. 在既有階段建卡
            r = await human.post(
                f"/api/board/checklists/{w['cids'][0]}/tasks",
                json={"title": "新卡"}, headers=hdr)
            assert r.status_code == 409, r.text
            # 3. 重新打開階段
            r = await human.post(
                f"/api/board/checklists/{w['cids'][0]}/status",
                json={"status": "open"}, headers=hdr)
            assert r.status_code == 409 and _code(r) == "objective_closed"
            # 4. 推卡片狀態
            r = await human.post(f"/api/board/tasks/{w['tids'][0]}/status",
                                 json={"status": "in_progress"}, headers=hdr)
            assert r.status_code == 409
            # 5. 改週期、階段、卡
            for path, body in (
                    (f"/api/board/objectives/{oid}", {"title": "改"}),
                    (f"/api/board/checklists/{w['cids'][0]}",
                     {"title": "改"}),
                    (f"/api/board/tasks/{w['tids'][0]}", {"title": "改"})):
                r = await human.patch(path, json=body, headers=hdr)
                assert r.status_code == 409, (path, r.text)
            # 6. reorder（階段、卡）
            for kind, ids in (("checklist", w["cids"]), ("task", w["tids"])):
                r = await human.post(
                    f"/api/boards/{w['bid']}/reorder",
                    json={"kind": kind, "items": [
                        {"id": i, "order_index": n}
                        for n, i in enumerate(reversed(ids))]},
                    headers=key)
                assert r.status_code == 409, (kind, r.text)
            # 7. 把別的週期的階段搬進來
            _o, other_cid, _t = await _tree(human, w["rid"], hdr,
                                            title="別的週期")
            r = await human.post(f"/api/board/checklists/{other_cid}/move",
                                 json={"objective_id": oid}, headers=hdr)
            assert r.status_code == 409, r.text
            # 8. 取消、打回、再送審
            r = await human.post(f"/api/board/objectives/{oid}/cancel",
                                 headers=hdr)
            assert r.status_code == 409
            r = await human.post(f"/api/board/objectives/{oid}/reopen",
                                 headers=hdr)
            assert r.status_code == 409
            assert _code(r) == "objective_release_locked"
            r = await human.post(f"/api/board/objectives/{oid}/review",
                                 headers=hdr)
            assert r.status_code == 409
            # 只多了別的週期那一組
            assert await counts() == (before[0] + 1, before[1] + 1)
            row = await (await db.execute(
                "SELECT status FROM board_objective WHERE id=?",
                (oid,))).fetchone()
            assert row["status"] == "verified"


async def test_a_locked_active_objective_still_refuses_moved_in_stages(
        tmp_path):
    """升級前已經上過版又被打回的週期（active 且鎖定）：搬進來也擋。"""
    app, human, agent = await _world(tmp_path, "legacyactive")
    async with human, agent:
        async with app.router.lifespan_context(app):
            w = await _lock(human, agent, app)
            db = app.state.db
            await db.execute("UPDATE board_objective SET status='active'"
                             " WHERE id=?", (w["oid"],))
            await db.commit()
            _o, other_cid, _t = await _tree(human, w["rid"], w["hdr"],
                                            title="別的週期")
            r = await human.post(f"/api/board/checklists/{other_cid}/move",
                                 json={"objective_id": w["oid"]},
                                 headers=w["hdr"])
            assert r.status_code == 409
            assert _code(r) == "objective_release_locked"


async def test_loose_task_into_a_locked_inbox_page_is_refused(tmp_path):
    """「未分類」頁走完上版後（verified 且已上過版）：隨手記 409
    `objective_release_locked`、不建卡、不把那一頁打回 active。"""
    app, human, agent = await _world(tmp_path, "inbox")
    async with human, agent:
        async with app.router.lifespan_context(app):
            rid = await _ops_room(human)
            hdr = await _join_human(human, rid)
            runner = await _register_runner(agent)
            await _heartbeat(agent, runner, DASH_PICK)
            r = await human.post(f"/api/rooms/{rid}/board/tasks",
                                 json={"title": "隨手記"}, headers=hdr)
            assert r.status_code == 200, r.text
            tid = r.json()["id"]
            db = app.state.db
            row = await (await db.execute(
                "SELECT t.board_id, c.id AS cid, o.id AS oid FROM board_task t"
                " JOIN board_checklist c ON c.id=t.checklist_id"
                " JOIN board_objective o ON o.id=c.objective_id"
                " WHERE t.id=?", (tid,))).fetchone()
            w = {"rid": rid, "hdr": hdr, "runner": runner, "oid": row["oid"],
                 "bid": row["board_id"], "cids": [row["cid"]], "tids": [tid]}
            await _commit_run(human, agent, w, 0, [
                _repo("hub", commits=[_c(_sha(1))], before="s0",
                      after="s1")])
            await _verify(human, agent, w)
            rr = await _post_release(human, w, _rel(w, [0]))
            assert rr.status_code == 200, rr.text
            await _run_release(agent, w, rr.json()["run"]["id"], "done",
                               picked={"hub": [_sha(1)]})
            n = (await (await db.execute(
                "SELECT COUNT(*) AS n FROM board_task")).fetchone())["n"]
            r = await human.post(f"/api/rooms/{rid}/board/tasks",
                                 json={"title": "又一件"}, headers=hdr)
            assert r.status_code == 409, r.text
            assert _code(r) == "objective_release_locked"
            assert (await (await db.execute(
                "SELECT COUNT(*) AS n FROM board_task")).fetchone())["n"] == n
            assert (await (await db.execute(
                "SELECT status FROM board_objective WHERE id=?",
                (row["oid"],))).fetchone())["status"] == "verified"
            # 階段被軟刪、頁卻鎖著：補階段那條也不能進去
            await db.execute(
                "UPDATE board_checklist SET deleted=1 WHERE id=?",
                (row["cid"],))
            await db.commit()
            r = await human.post(f"/api/rooms/{rid}/board/tasks",
                                 json={"title": "再一件"}, headers=hdr)
            assert r.status_code == 409, r.text
            assert _code(r) == "objective_release_locked"


# ── 兩個出口 ─────────────────────────────────────────────────────────

async def test_skip_stage_rules_and_cancel(tmp_path):
    app, human, agent = await _world(tmp_path, "skip")
    async with human, agent:
        async with app.router.lifespan_context(app):
            w = await _lock(human, agent, app)
            c0, c1 = w["cids"]
            hdr = w["hdr"]
            url = f"/api/board/checklists/{c0}/release-skip"
            # 理由必填、非空白
            for bad in ({}, {"reason": ""}, {"reason": "   "},
                        {"reason": "x" * 501}):
                r = await human.post(url, json=bad, headers=hdr)
                assert r.status_code == 422, (bad, r.text)
            # agent 不行（403，與上版同一組 code）
            ag = await _join_agent(agent, w["rid"], "claude-w2", "別的工人")
            r = await agent.post(url, json={"reason": "不要"}, headers=ag)
            assert r.status_code == 403 and _code(r) == \
                "release_requires_human"
            # 已上版的階段（階段2）不能標
            r = await human.post(
                f"/api/board/checklists/{c1}/release-skip",
                json={"reason": "不要"}, headers=hdr)
            assert r.status_code == 409 and _code(r) == \
                "release_stage_not_pending"
            assert r.json()["detail"]["release_state"] == "released"
            before = (await (await app.state.db.execute(
                "SELECT board_seq FROM board WHERE id=?",
                (w["bid"],))).fetchone())["board_seq"]
            r = await human.post(url, json={"reason": "  這版不上  "},
                                 headers=hdr)
            assert r.status_code == 200, r.text
            out = r.json()
            assert out["release_state"] == "skipped"
            assert out["release_skip_reason"] == "這版不上"
            assert out["board_seq"] == before + 1
            ev = await (await app.state.db.execute(
                "SELECT event_type, item_id FROM board_event"
                " WHERE board_id=? AND board_seq=?",
                (w["bid"], out["board_seq"]))).fetchone()
            assert (ev["event_type"], ev["item_id"]) == (
                "checklist_release_skipped", c0)
            row = await (await app.state.db.execute(
                "SELECT release_skip_reason, release_skipped_at,"
                " release_skipped_by_name FROM board_checklist WHERE id=?",
                (c0,))).fetchone()
            assert row["release_skip_reason"] == "這版不上"
            assert row["release_skipped_at"] and row["release_skipped_by_name"]
            body = await _cands(human, w)
            assert [s["state"] for s in body["stages"]] == [
                "skipped", "released"]
            assert body["remaining"] == 0 and body["possible"] is False
            # 再標一次：已經不是 pending
            r = await human.post(url, json={"reason": "again"}, headers=hdr)
            assert r.status_code == 409
            # 取消標記
            r = await human.delete(url, headers=hdr)
            assert r.status_code == 200, r.text
            assert r.json()["release_state"] == "pending"
            r = await human.delete(url, headers=hdr)
            assert r.status_code == 409 and _code(r) == \
                "release_stage_not_skipped"
            ev = await (await app.state.db.execute(
                "SELECT event_type FROM board_event WHERE board_id=?"
                " ORDER BY board_seq DESC LIMIT 1", (w["bid"],))).fetchone()
            assert ev["event_type"] == "checklist_release_unskipped"


async def test_exits_need_a_locked_objective_and_refuse_partial_stages(
        tmp_path):
    app, human, agent = await _world(tmp_path, "exitsrules")
    async with human, agent:
        async with app.router.lifespan_context(app):
            w = await _std(human, agent)
            await _verify(human, agent, w)
            hdr = w["hdr"]
            # 還沒上過版：不需要出口
            r = await human.post(
                f"/api/board/checklists/{w['cids'][0]}/release-skip",
                json={"reason": "x"}, headers=hdr)
            assert r.status_code == 409
            assert _code(r) == "release_not_locked"
            # 階段1 的 hub 上了、docs 沒上 ⇒ partial：defer 不給（skip 見
            # test_skip_a_partial_stage…）
            rr = await _post_release(human, w, _rel(
                w, [0], repos=("hub", "docs")))
            await _run_release(agent, w, rr.json()["run"]["id"], "failed",
                               reason="release_partial",
                               picked={"hub": [_sha(1), _sha(2)]})
            await _set_run(app, rr.json()["fix_run"]["id"], "failed")
            body = await _cands(human, w)
            assert body["stages"][0]["state"] == "partial"
            target = (await human.post(
                f"/api/rooms/{w['rid']}/board/objectives",
                json={"title": "下一輪"}, headers=hdr)).json()["id"]
            r = await human.post(
                f"/api/board/checklists/{w['cids'][0]}/release-defer",
                json={"objective_id": target}, headers=hdr)
            assert r.status_code == 409
            assert _code(r) == "release_stage_not_pending"
            # 進行中的上板：出口暫停
            rr = await _post_release(human, w, _rel(w, [0], repos=("docs",)))
            assert rr.status_code == 200, rr.text
            r = await human.post(
                f"/api/board/checklists/{w['cids'][1]}/release-skip",
                json={"reason": "x"}, headers=hdr)
            assert r.status_code == 409
            assert _code(r) == "release_in_progress"


async def test_defer_moves_the_stage_and_its_commits(tmp_path):
    app, human, agent = await _world(tmp_path, "defer")
    async with human, agent:
        async with app.router.lifespan_context(app):
            w = await _lock(human, agent, app)
            c0 = w["cids"][0]
            hdr, db = w["hdr"], app.state.db
            key = {"X-Session-Key": "human-a"}
            url = f"/api/board/checklists/{c0}/release-defer"
            # 目標必須是同板、active
            other_board = (await human.post(
                "/api/boards", json={"name": "別的板"},
                headers=key)).json()["id"]
            ob = (await human.post(f"/api/boards/{other_board}/objectives",
                                   json={"title": "別板週期"},
                                   headers=key)).json()["id"]
            r = await human.post(url, json={"objective_id": ob}, headers=hdr)
            assert r.status_code == 409 and _code(r) == "move_cross_board"
            r = await human.post(url, json={"objective_id": w["oid"]},
                                 headers=hdr)
            assert r.status_code == 400
            done_oid = (await human.post(
                f"/api/rooms/{w['rid']}/board/objectives",
                json={"title": "已取消"}, headers=hdr)).json()["id"]
            await human.post(f"/api/board/objectives/{done_oid}/cancel",
                             headers=hdr)
            r = await human.post(url, json={"objective_id": done_oid},
                                 headers=hdr)
            assert r.status_code == 409 and \
                _code(r) == "release_defer_target_not_active"
            # agent 不行
            ag = await _join_agent(agent, w["rid"], "claude-w3", "工人三")
            target = (await human.post(
                f"/api/rooms/{w['rid']}/board/objectives",
                json={"title": "下一輪"}, headers=hdr)).json()["id"]
            r = await agent.post(url, json={"objective_id": target},
                                 headers=ag)
            assert r.status_code == 403
            seq0 = (await (await db.execute(
                "SELECT board_seq FROM board WHERE id=?",
                (w["bid"],))).fetchone())["board_seq"]
            r = await human.post(url, json={"objective_id": target},
                                 headers=hdr)
            assert r.status_code == 200, r.text
            assert r.json()["objective_id"] == target
            ev = await (await db.execute(
                "SELECT event_type, payload_json FROM board_event"
                " WHERE board_id=? AND board_seq=?",
                (w["bid"], seq0 + 1))).fetchone()
            assert ev["event_type"] == "checklist_moved"
            assert json.loads(ev["payload_json"])["via"] == "release_defer"
            # 卡與 commit 紀錄跟著走：原週期少一個 pending 階段，目標週期
            # 變成挑選模式
            tasks = await (await db.execute(
                "SELECT COUNT(*) AS n FROM board_task WHERE checklist_id=?",
                (c0,))).fetchone()
            assert tasks["n"] == 1
            snap = (await human.get(f"/api/rooms/{w['rid']}/board",
                                    headers=hdr)).json()
            objs = {o["id"]: o for o in snap["objectives"]}
            assert objs[w["oid"]]["release_remaining"] == 0
            assert (objs[target]["release_mode"],
                    objs[target]["release_remaining"]) == ("pick", 1)
            ch = {c["id"]: c for c in snap["checklists"]}
            assert ch[c0]["release_state"] == "pending"
            assert ch[c0]["objective_id"] == target
            # 來源週期仍是 verified 且鎖著，完成不再被 pending 擋
            r = await human.post(f"/api/board/objectives/{w['oid']}/complete",
                                 headers=hdr)
            assert r.status_code == 200, r.text


async def test_defer_refuses_a_stage_with_a_released_commit_outside_the_view(
        tmp_path):
    """階段狀態只算參與上版的 repo；已退出儀表板的 repo 若有已上版的
    commit，搬過去會讓目標週期變成「上過版」——defer 要擋。"""
    app, human, agent = await _world(tmp_path, "deferhidden")
    async with human, agent:
        async with app.router.lifespan_context(app):
            w = await _lock(human, agent, app)
            db = app.state.db
            # app 沒有穩定分支（不參與），給階段1 一顆已上版的 app commit
            await db.execute(
                "INSERT INTO agent_run_commit (run_id, repo, sha, seq,"
                " subject, board_id, checklist_id, released_run_id,"
                " created_at) VALUES ('r','app',?,0,'x',?,?,'rx','t')",
                (_sha(77), w["bid"], w["cids"][0]))
            await db.commit()
            target = (await human.post(
                f"/api/rooms/{w['rid']}/board/objectives",
                json={"title": "下一輪"}, headers=w["hdr"])).json()["id"]
            r = await human.post(
                f"/api/board/checklists/{w['cids'][0]}/release-defer",
                json={"objective_id": target}, headers=w["hdr"])
            assert r.status_code == 409, r.text
            assert _code(r) == "release_stage_not_pending"


# ── 完成條件 ─────────────────────────────────────────────────────────

async def test_complete_gate_counts_pending_and_partial_stages(tmp_path):
    app, human, agent = await _world(tmp_path, "complete")
    async with human, agent:
        async with app.router.lifespan_context(app):
            w = await _lock(human, agent, app)
            hdr = w["hdr"]
            r = await human.post(f"/api/board/objectives/{w['oid']}/complete",
                                 headers=hdr)
            assert r.status_code == 409, r.text
            d = r.json()["detail"]
            assert d["code"] == "release_stages_pending"
            assert (d["remaining"], d["pending"], d["partial"]) == (1, 1, 0)
            # 標成不上版 ⇒ 放行
            r = await human.post(
                f"/api/board/checklists/{w['cids'][0]}/release-skip",
                json={"reason": "下一版再說"}, headers=hdr)
            assert r.status_code == 200, r.text
            r = await human.post(f"/api/board/objectives/{w['oid']}/complete",
                                 headers=hdr)
            assert r.status_code == 200, r.text


async def test_never_released_pick_objective_completes_freely(tmp_path):
    app, human, agent = await _world(tmp_path, "never")
    async with human, agent:
        async with app.router.lifespan_context(app):
            w = await _std(human, agent)
            await _verify(human, agent, w)
            r = await human.post(f"/api/board/objectives/{w['oid']}/complete",
                                 headers=w["hdr"])
            assert r.status_code == 200, r.text


async def test_failed_last_release_with_all_stages_resolved_still_completes(
        tmp_path):
    """最近一次 release 失敗、但每個階段都已上版／不上版：放行（否則重新上板
    因為沒有東西可撿而 409，週期永遠完成不了）；還在進行中仍擋。"""
    app, human, agent = await _world(tmp_path, "waive")
    async with human, agent:
        async with app.router.lifespan_context(app):
            w = await _std(human, agent)
            await _verify(human, agent, w)
            r = await _post_release(human, w, _rel(
                w, [0, 1], repos=("hub", "docs")))
            run_id, fix_id = (r.json()["run"]["id"],
                              r.json()["fix_run"]["id"])
            c = await agent.post(f"/api/runners/{w['runner']}/claim",
                                 headers=w["runner"].headers)
            assert c.json()["run"]["id"] == run_id
            await _report(agent, w["runner"], run_id, "running")
            rr = await human.post(
                f"/api/board/objectives/{w['oid']}/complete",
                headers=w["hdr"])
            assert rr.status_code == 409
            assert _code(rr) == "release_not_done"
            await _report(agent, w["runner"], run_id, "failed",
                          "release_tag_failed")
            await _set_run(app, fix_id, "failed")
            # 所有 commit 其實都推上去了（只有 tag 失敗）
            await app.state.db.execute(
                "UPDATE agent_run_commit SET released_run_id=?", (run_id,))
            await app.state.db.commit()
            rr = await human.post(
                f"/api/board/objectives/{w['oid']}/complete",
                headers=w["hdr"])
            assert rr.status_code == 200, rr.text


# ── DB ───────────────────────────────────────────────────────────────

async def test_data_version_unchanged_and_old_db_gains_the_columns(tmp_path):
    path = str(tmp_path / "old.db")
    db = await open_db(path)
    for col in ("release_skip_reason", "release_skipped_at",
                "release_skipped_by", "release_skipped_by_name"):
        await db.execute(f"ALTER TABLE board_checklist DROP COLUMN {col}")
    await db.commit()
    await db.close()
    db = await open_db(path)
    cols = {r["name"] for r in await (await db.execute(
        "PRAGMA table_info(board_checklist)")).fetchall()}
    assert {"release_skip_reason", "release_skipped_at",
            "release_skipped_by", "release_skipped_by_name"} <= cols
    ver = await (await db.execute("PRAGMA user_version")).fetchone()
    assert ver[0] == DATA_VERSION
    await db.close()


# ── 鎖定後不再派 ticket／stage ───────────────────────────────────────

async def test_locked_objective_refuses_ticket_and_stage_runs(tmp_path):
    app, human, agent = await _world(tmp_path, "lockrun")
    async with human, agent:
        async with app.router.lifespan_context(app):
            w = await _lock(human, agent, app)
            db = app.state.db

            async def n_runs():
                return (await (await db.execute(
                    "SELECT COUNT(*) AS n FROM agent_run")).fetchone())["n"]

            before = await n_runs()
            for kind, ref in (("ticket", w["tids"][0]),
                              ("stage", w["cids"][0])):
                r = await human.post(
                    f"/api/rooms/{w['rid']}/runs",
                    json={"kind": kind, "project": "ai-website", "ref": ref,
                          "brief": "再做", "board_id": w["bid"]},
                    headers=w["hdr"])
                assert r.status_code == 409, r.text
                assert _code(r) == "objective_release_locked"
            assert await n_runs() == before
            r = await human.post(
                f"/api/rooms/{w['rid']}/runs",
                json={"kind": "investigate", "project": "ai-website",
                      "ref": w["tids"][0], "brief": "看看",
                      "board_id": w["bid"]}, headers=w["hdr"])
            assert r.status_code == 200, r.text


async def test_unlocked_verified_objective_still_accepts_runs(tmp_path):
    app, human, agent = await _world(tmp_path, "unlockrun")
    async with human, agent:
        async with app.router.lifespan_context(app):
            w = await _std(human, agent)
            await _verify(human, agent, w)
            r = await human.post(
                f"/api/rooms/{w['rid']}/runs",
                json={"kind": "ticket", "project": "ai-website",
                      "ref": w["tids"][0], "brief": "再做",
                      "board_id": w["bid"]}, headers=w["hdr"])
            assert r.status_code == 200, r.text


# ── 審查補修 ─────────────────────────────────────────────────────────

async def test_skip_a_partial_stage_keeps_released_marks(tmp_path):
    app, human, agent = await _world(tmp_path, "skippartial")
    async with human, agent:
        async with app.router.lifespan_context(app):
            w = await _std(human, agent)
            await _verify(human, agent, w)
            rr = await _post_release(human, w, _rel(
                w, [0], repos=("hub", "docs")))
            await _run_release(agent, w, rr.json()["run"]["id"], "failed",
                               reason="release_partial",
                               picked={"hub": [_sha(1), _sha(2)]})
            await _set_run(app, rr.json()["fix_run"]["id"], "failed")
            c0 = w["cids"][0]
            url = f"/api/board/checklists/{c0}/release-skip"
            body = await _cands(human, w)
            st = body["stages"][0]
            assert (st["state"], st["released_count"],
                    st["required_count"]) == ("partial", 2, 3)
            r = await human.post(url, json={"reason": "剩下的不上"},
                                 headers=w["hdr"])
            assert r.status_code == 200, r.text
            assert r.json()["released_count"] == 2
            body = await _cands(human, w)
            st = body["stages"][0]
            assert (st["state"], st["released_count"],
                    st["required_count"]) == ("skipped", 2, 3)
            # 已上版的標記不動；之後不可再選
            got = await _released_map(app)
            assert got[("hub", _sha(1))] and not got[("docs", _sha(3))]
            r = await _post_release(human, w, _rel(w, [0], repos=("docs",)))
            assert _code(r) == "release_stage_not_selectable"
            snap = (await human.get(f"/api/rooms/{w['rid']}/board",
                                    headers=w["hdr"])).json()
            ch = next(c for c in snap["checklists"] if c["id"] == c0)
            assert (ch["release_state"], ch["release_released_count"]) == (
                "skipped", 2)
            # 階段2 還沒上，完成被擋；階段2 也不上之後放行
            r = await human.post(f"/api/board/objectives/{w['oid']}/complete",
                                 headers=w["hdr"])
            assert _code(r) == "release_stages_pending"
            await human.post(
                f"/api/board/checklists/{w['cids'][1]}/release-skip",
                json={"reason": "不上"}, headers=w["hdr"])
            r = await human.post(f"/api/board/objectives/{w['oid']}/complete",
                                 headers=w["hdr"])
            assert r.status_code == 200, r.text


async def test_unskip_a_partial_stage_returns_to_partial(tmp_path):
    app, human, agent = await _world(tmp_path, "unskippartial")
    async with human, agent:
        async with app.router.lifespan_context(app):
            w = await _std(human, agent)
            await _verify(human, agent, w)
            rr = await _post_release(human, w, _rel(
                w, [0], repos=("hub", "docs")))
            await _run_release(agent, w, rr.json()["run"]["id"], "failed",
                               reason="release_partial",
                               picked={"hub": [_sha(1), _sha(2)]})
            await _set_run(app, rr.json()["fix_run"]["id"], "failed")
            url = f"/api/board/checklists/{w['cids'][0]}/release-skip"
            await human.post(url, json={"reason": "x"}, headers=w["hdr"])
            r = await human.delete(url, headers=w["hdr"])
            assert r.status_code == 200, r.text
            assert r.json()["release_state"] == "partial"


async def test_runner_without_release_pick_capability_is_refused(tmp_path):
    app, human, agent = await _world(tmp_path, "nocap")
    async with human, agent:
        async with app.router.lifespan_context(app):
            w = await _std(human, agent)
            await _heartbeat(agent, w["runner"])  # 舊執行器：沒有 capabilities
            # review 狀態的 verify 夾帶上版：409，週期維持 review
            for cid, tid in zip(w["cids"], w["tids"]):
                for st in ("in_progress", "done"):
                    await human.post(f"/api/board/tasks/{tid}/status",
                                     json={"status": st}, headers=w["hdr"])
                await human.post(f"/api/board/checklists/{cid}/status",
                                 json={"status": "done"}, headers=w["hdr"])
            sender = await _join_agent(agent, w["rid"], "claude-worker", "工")
            await agent.post(f"/api/board/objectives/{w['oid']}/review",
                             headers=sender)
            r = await human.post(
                f"/api/board/objectives/{w['oid']}/verify",
                json={"release": _rel(w, [0, 1], repos=("hub", "docs"))},
                headers=w["hdr"])
            assert r.status_code == 409, r.text
            assert _code(r) == "release_runner_unsupported"
            row = await (await app.state.db.execute(
                "SELECT status FROM board_objective WHERE id=?",
                (w["oid"],))).fetchone()
            assert row["status"] == "review"
            await human.post(f"/api/board/objectives/{w['oid']}/verify",
                             json={}, headers=w["hdr"])
            body = await _cands(human, w)
            assert body["mode"] == "pick" and body["pick_supported"] is False
            n = (await (await app.state.db.execute(
                "SELECT COUNT(*) AS n FROM agent_run WHERE kind='release'"
                )).fetchone())["n"]
            r = await _post_release(human, w, _rel(w, [1]))
            assert r.status_code == 409
            assert _code(r) == "release_runner_unsupported"
            assert (await (await app.state.db.execute(
                "SELECT COUNT(*) AS n FROM agent_run WHERE kind='release'"
                )).fetchone())["n"] == n
            await _heartbeat(agent, w["runner"], DASH_PICK)
            assert (await _cands(human, w))["pick_supported"] is True


async def test_pick_runs_are_only_claimed_by_capable_runners(tmp_path):
    app, human, agent = await _world(tmp_path, "claimfilter")
    async with human, agent:
        async with app.router.lifespan_context(app):
            w = await _std(human, agent)
            await _verify(human, agent, w)
            r = await _post_release(human, w, _rel(w, [1], repos=("hub",)))
            run_id = r.json()["run"]["id"]
            await _heartbeat(agent, w["runner"])  # 能力撤掉了
            c = await agent.post(f"/api/runners/{w['runner']}/claim",
                                 headers=w["runner"].headers)
            assert c.status_code == 204, c.text
            row = await (await app.state.db.execute(
                "SELECT status FROM agent_run WHERE id=?",
                (run_id,))).fetchone()
            assert row["status"] == "queued"
            await _heartbeat(agent, w["runner"], DASH_PICK)
            c = await agent.post(f"/api/runners/{w['runner']}/claim",
                                 headers=w["runner"].headers)
            assert c.status_code == 200 and c.json()["run"]["id"] == run_id


async def test_pick_spec_never_carries_resume_head(tmp_path):
    app, human, agent = await _world(tmp_path, "noresume")
    async with human, agent:
        async with app.router.lifespan_context(app):
            w = await _std(human, agent)
            await _verify(human, agent, w)
            r = await _post_release(human, w, _rel(
                w, [0, 1], repos=("hub", "docs")))
            # hub push 失敗留下殘局（git.repos 裡沒有 picked 的條目）
            await _run_release(agent, w, r.json()["run"]["id"], "failed",
                               reason="release_partial", repos=[
                {"repo": "hub", "branch": "main", "head_before": "m1",
                 "head_after": "deadbeef"}])
            await _set_run(app, r.json()["fix_run"]["id"], "failed")
            r2 = await _post_release(human, w, _rel(
                w, [1], repos=("hub",)))
            assert r2.status_code == 200, r2.text
            spec = await _spec(app, r2.json()["run"]["id"])
            assert all("resume_head" not in x for x in spec["repos"])


async def test_merge_mode_released_objective_is_not_locked(tmp_path):
    """舊模式（沒有 commit 列）上板成功後行為與改動前相同：可打回、可派工。"""
    app, human, agent = await _world(tmp_path, "mergeunlocked")
    async with human, agent:
        async with app.router.lifespan_context(app):
            w = await _setup(human, agent, stages=1)
            await _run_with(human, agent, w["rid"], w["hdr"], w["runner"],
                            ref=w["tids"][0], board_id=w["bid"],
                            repos=[_repo("hub", before="s0", after="s1")])
            out = await _verify(human, agent, w, release=_rel(w, None))
            await _run_release(agent, w, out["release_run"]["id"], "done",
                               repos=[])
            await _set_run(app, out["release_fix_run"]["id"], "done")
            snap = (await human.get(f"/api/rooms/{w['rid']}/board",
                                    headers=w["hdr"])).json()
            o = next(x for x in snap["objectives"] if x["id"] == w["oid"])
            assert o["release_locked"] is False
            r = await human.post(
                f"/api/rooms/{w['rid']}/runs",
                json={"kind": "ticket", "project": "ai-website",
                      "ref": w["tids"][0], "brief": "再做",
                      "board_id": w["bid"]}, headers=w["hdr"])
            assert r.status_code == 200, r.text
            await human.post(f"/api/runs/{r.json()['run']['id']}/cancel",
                             headers=w["hdr"])
            r = await human.post(
                f"/api/board/objectives/{w['oid']}/reopen", headers=w["hdr"])
            assert r.status_code == 200, r.text


# ── 完成條件：週期內現存的每個階段 ───────────────────────────────────

async def _lock_with_empty_stage(human, agent, app):
    """標準場景＋第三個沒有任何 commit 的階段；階段2（h3）上版成功 ⇒ 鎖定。"""
    w = await _std(human, agent)
    c = (await human.post(f"/api/board/objectives/{w['oid']}/checklists",
                          json={"title": "空階段"},
                          headers=w["hdr"])).json()["id"]
    t = (await human.post(f"/api/board/checklists/{c}/tasks",
                          json={"title": "卡3"}, headers=w["hdr"])).json()["id"]
    w["cids"].append(c)
    w["tids"].append(t)
    await _verify(human, agent, w)
    r = await _post_release(human, w, _rel(w, [1], repos=("hub",)))
    assert r.status_code == 200, r.text
    await _run_release(agent, w, r.json()["run"]["id"], "done",
                       picked={"hub": [_sha(4)]})
    await _set_run(app, r.json()["fix_run"]["id"], "done")
    return w


async def test_a_stage_without_commits_blocks_completion_until_handled(
        tmp_path):
    app, human, agent = await _world(tmp_path, "emptystage")
    async with human, agent:
        async with app.router.lifespan_context(app):
            w = await _lock_with_empty_stage(human, agent, app)
            hdr, empty = w["hdr"], w["cids"][2]
            body = await _cands(human, w)
            st = body["stages"][2]
            assert (st["state"], st["required_count"], st["released_count"],
                    st["selectable"], st["repos"]) == (
                "pending", 0, 0, False, [])
            assert body["remaining"] == 2
            # 勾選它：維持既有的拒絕（release_stage_not_selectable）
            r = await _post_release(human, w, _rel(w, [2]))
            assert r.status_code == 409
            assert _code(r) == "release_stage_not_selectable"
            snap = (await human.get(f"/api/rooms/{w['rid']}/board",
                                    headers=hdr)).json()
            o = next(x for x in snap["objectives"] if x["id"] == w["oid"])
            assert o["release_remaining"] == 2
            ch = next(c for c in snap["checklists"] if c["id"] == empty)
            assert (ch["release_state"], ch["release_required_count"]) == (
                "pending", 0)
            # 階段1 處理掉還不夠：空階段也得處理
            await human.post(
                f"/api/board/checklists/{w['cids'][0]}/release-skip",
                json={"reason": "不上"}, headers=hdr)
            r = await human.post(f"/api/board/objectives/{w['oid']}/complete",
                                 headers=hdr)
            assert r.status_code == 409
            d = r.json()["detail"]
            assert (d["code"], d["remaining"], d["pending"]) == (
                "release_stages_pending", 1, 1)
            # 鎖定後 skip 空階段可用
            r = await human.post(
                f"/api/board/checklists/{empty}/release-skip",
                json={"reason": "沒東西"}, headers=hdr)
            assert r.status_code == 200, r.text
            r = await human.post(f"/api/board/objectives/{w['oid']}/complete",
                                 headers=hdr)
            assert r.status_code == 200, r.text


async def test_an_empty_stage_can_be_deferred_while_locked(tmp_path):
    app, human, agent = await _world(tmp_path, "emptydefer")
    async with human, agent:
        async with app.router.lifespan_context(app):
            w = await _lock_with_empty_stage(human, agent, app)
            hdr = w["hdr"]
            target = (await human.post(
                f"/api/rooms/{w['rid']}/board/objectives",
                json={"title": "下一輪"}, headers=hdr)).json()["id"]
            r = await human.post(
                f"/api/board/checklists/{w['cids'][2]}/release-defer",
                json={"objective_id": target}, headers=hdr)
            assert r.status_code == 200, r.text
            assert r.json()["objective_id"] == target
            snap = (await human.get(f"/api/rooms/{w['rid']}/board",
                                    headers=hdr)).json()
            o = next(x for x in snap["objectives"] if x["id"] == w["oid"])
            assert o["release_remaining"] == 1  # 只剩階段1
            # 被移走的不算：階段1 也處理掉就能完成
            await human.post(
                f"/api/board/checklists/{w['cids'][0]}/release-skip",
                json={"reason": "不上"}, headers=hdr)
            r = await human.post(f"/api/board/objectives/{w['oid']}/complete",
                                 headers=hdr)
            assert r.status_code == 200, r.text


# ── 同名 tag ─────────────────────────────────────────────────────────

async def test_reusing_a_tag_needs_move_tag(tmp_path):
    app, human, agent = await _world(tmp_path, "tagreuse")
    async with human, agent:
        async with app.router.lifespan_context(app):
            w = await _std(human, agent)
            await _verify(human, agent, w)
            r1 = await _post_release(human, w, _rel(
                w, [1], repos=("hub",), tag="v1.0"))
            assert r1.status_code == 200, r1.text
            assert (await _spec(app, r1.json()["run"]["id"]))[
                "move_tag"] is False
            await _run_release(agent, w, r1.json()["run"]["id"], "failed",
                               reason="release_tag_exists", repos=[])
            await _set_run(app, r1.json()["fix_run"]["id"], "failed")

            def n_runs():
                return app.state.db.execute(
                    "SELECT COUNT(*) AS n FROM agent_run WHERE kind='release'")
            before = (await (await n_runs()).fetchone())["n"]
            r = await _post_release(human, w, _rel(
                w, [0], repos=("hub", "docs"), tag="v1.0"))
            assert r.status_code == 409, r.text
            d = r.json()["detail"]
            assert d["code"] == "release_tag_exists"
            assert d["tag"] == "v1.0" and d["repos"] == ["hub"]
            assert (await (await n_runs()).fetchone())["n"] == before
            # 別的 tag、或沒有 tag：不擋
            r = await _post_release(human, w, _rel(
                w, [1], repos=("hub",), tag="v1.1"))
            assert r.status_code == 200, r.text
            await _run_release(agent, w, r.json()["run"]["id"], "failed",
                               reason="release_partial", repos=[])
            await _set_run(app, r.json()["fix_run"]["id"], "failed")
            # 確認過要移動：放行，spec 帶 move_tag
            r = await _post_release(human, w, _rel(
                w, [0], repos=("hub", "docs"), tag="v1.0", move_tag=True))
            assert r.status_code == 200, r.text
            spec = await _spec(app, r.json()["run"]["id"])
            assert spec["move_tag"] is True and spec["tag"] == "v1.0"
            fix = await _spec(app, r.json()["fix_run"]["id"])
            assert fix["move_tag"] is True


async def test_tag_check_covers_verify_and_leaves_no_half_state(tmp_path):
    app, human, agent = await _world(tmp_path, "tagverify")
    async with human, agent:
        async with app.router.lifespan_context(app):
            w = await _std(human, agent)
            await _verify(human, agent, w)
            r1 = await _post_release(human, w, _rel(
                w, [1], repos=("hub",), tag="v2.0"))
            await _run_release(agent, w, r1.json()["run"]["id"], "done",
                               picked={"hub": [_sha(4)]})
            await _set_run(app, r1.json()["fix_run"]["id"], "done")
            # 同一塊板的第二個週期，確認並上板時撞到同名 tag
            oid2, cid2, tids2 = await _tree(human, w["rid"], w["hdr"],
                                            title="週期二", tasks=1)
            w2 = dict(w, oid=oid2, cids=[cid2], tids=[tids2[0]])
            await _commit_run(human, agent, w2, 0, [
                _repo("hub", commits=[_c(_sha(50), "n1")], before="s2",
                      after="s3")])
            for tid in w2["tids"]:
                for st in ("in_progress", "done"):
                    await human.post(f"/api/board/tasks/{tid}/status",
                                     json={"status": st}, headers=w["hdr"])
            await human.post(f"/api/board/checklists/{cid2}/status",
                             json={"status": "done"}, headers=w["hdr"])
            sender = await _join_agent(agent, w["rid"], "claude-w9", "工九")
            await agent.post(f"/api/board/objectives/{oid2}/review",
                             headers=sender)
            r = await human.post(
                f"/api/board/objectives/{oid2}/verify",
                json={"release": _rel(w2, [0], repos=("hub",),
                                      tag="v2.0")}, headers=w["hdr"])
            assert r.status_code == 409, r.text
            assert _code(r) == "release_tag_exists"
            row = await (await app.state.db.execute(
                "SELECT status FROM board_objective WHERE id=?",
                (oid2,))).fetchone()
            assert row["status"] == "review"
            assert (await (await app.state.db.execute(
                "SELECT COUNT(*) AS n FROM agent_run WHERE kind='release'"
                " AND ref=?", (oid2,))).fetchone())["n"] == 0


async def test_merge_mode_ignores_tag_reuse_and_move_tag(tmp_path):
    app, human, agent = await _world(tmp_path, "mergetag")
    async with human, agent:
        async with app.router.lifespan_context(app):
            w = await _setup(human, agent, stages=1)
            await _run_with(human, agent, w["rid"], w["hdr"], w["runner"],
                            ref=w["tids"][0], board_id=w["bid"],
                            repos=[_repo("hub", before="s0", after="s1")])
            await _verify(human, agent, w)
            r1 = await _post_release(human, w, _rel(w, None, tag="v9"))
            assert r1.status_code == 200, r1.text
            await _run_release(agent, w, r1.json()["run"]["id"], "failed",
                               reason="release_partial", repos=[])
            await _set_run(app, r1.json()["fix_run"]["id"], "failed")
            r2 = await _post_release(human, w, _rel(w, None, tag="v9"))
            assert r2.status_code == 200, r2.text
            assert "move_tag" not in await _spec(app, r2.json()["run"]["id"])


# ── 依階段派的 ticket run ────────────────────────────────────────────

async def test_stage_ref_ticket_runs_show_up_in_the_release_candidates(
        tmp_path):
    """ticket run 的 `ref` 是階段 id：有紀錄的 commit 進上板候選，沒有紀錄
    的 run 計數歸到那個階段。"""
    app, human, agent = await _world(tmp_path, "stageref")
    async with human, agent:
        async with app.router.lifespan_context(app):
            w = await _setup(human, agent, stages=2)
            await _run_with(human, agent, w["rid"], w["hdr"], w["runner"],
                            ref=w["cids"][0], board_id=w["bid"],
                            repos=[_repo("hub", before="s0", after="s1")])
            await _run_with(human, agent, w["rid"], w["hdr"], w["runner"],
                            ref=w["cids"][1], board_id=w["bid"],
                            repos=[_repo("hub", commits=[_c(_sha(1))],
                                         before="s1", after="s2")])
            await _verify(human, agent, w)
            body = await _cands(human, w)
            assert body["mode"] == "pick"
            by = {s["checklist_id"]: s for s in body["stages"]}
            stage = by[w["cids"][1]]
            assert stage["required_count"] == 1 and stage["selectable"] is True
            assert [(c["sha"], c["task_id"])
                    for r in stage["repos"] for c in r["commits"]] == [
                (_sha(1), "")]
            assert body["untracked_runs"] == {
                "count": 1,
                "stages": [{"checklist_id": w["cids"][0], "title": "Hub 端",
                            "count": 1}]}
