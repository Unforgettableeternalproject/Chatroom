"""investigate 的 Jira 留言紀錄（1.3.1 方案 A 的「防重複」那一半）。

兩件事：

1. 領單時 investigate 的 run 多帶卡標題（執行器靠它抽票號）與「這張卡已發過
   留言的票號」；
2. `POST /api/runs/{run_id}/jira-comments` 只准這筆 run 自己的 investigate
   agent 記，記在 run 自己的 `ref` 上，是一筆 `board_event`。它要守
   「每個領走的 board_seq 恰一筆 event」，而且 agent 的紀錄不發收件匣通知。
"""

import pytest
from httpx import ASGITransport, AsyncClient

from chatroom_server.app import create_app
from chatroom_server.config import Config

pytestmark = pytest.mark.asyncio

ROOT = "root-token"


async def _client(tmp_path, name):
    cfg = Config(db_path=str(tmp_path / f"{name}.db"), api_token=ROOT)
    app = create_app(cfg)
    client = AsyncClient(transport=ASGITransport(app=app),
                         base_url="http://test",
                         headers={"Authorization": f"Bearer {ROOT}"})
    client.hub_app = app
    return app, client


async def _join(client, rid, key, name, role="agent"):
    r = await client.post(f"/api/rooms/{rid}/join", json={
        "kind": "human" if role == "human" else "claude", "role": role,
        "session_key": key, "preferred_name": name})
    assert r.status_code == 200, r.text
    return {"X-Participant-Id": r.json()["participant_id"],
            "X-Session-Key": key}


async def _setup(client):
    """工作房 ＋ 人類建的週期／階段／卡（卡標題帶票號）＋ 一台執行器。"""
    rid = (await client.post("/api/rooms", json={
        "name": "房", "session_key": "human-a"})).json()["id"]
    owner = await _join(client, rid, "human-a", "艾斯維爾", role="human")
    oid = (await client.post(f"/api/rooms/{rid}/board/objectives",
                             json={"title": "週期"},
                             headers=owner)).json()["id"]
    stage = (await client.post(f"/api/board/objectives/{oid}/checklists",
                                json={"title": "階段 XYZ-7"},
                                headers=owner)).json()["id"]
    card = (await client.post(f"/api/board/checklists/{stage}/tasks",
                              json={"title": "查 ABC-12 登入失敗"},
                              headers=owner)).json()["id"]
    db = client.hub_app.state.db
    await db.execute("UPDATE room SET kind='ops', workspace_key=? WHERE id=?",
                     ("ai-website", rid))
    await db.commit()
    r = await client.post("/api/runners/register",
                          json={"host": "esvel-pc", "label": "ex1",
                                "projects": ["ai-website"],
                                "max_parallel": 5, "version": "0.1"})
    assert r.status_code == 200, r.text
    runner = r.json()["runner"]["id"]
    rhdr = {"X-Runner-Token": r.json()["runner_token"]}
    return rid, owner, stage, card, runner, rhdr


async def _dispatch(client, rid, owner, runner, rhdr, ref, kind="investigate"):
    """派一筆、領走、推到 running，run agent 進房。回 (run_id, 領到的 run, 標頭)。"""
    r = await client.post(f"/api/rooms/{rid}/runs",
                          json={"kind": kind, "project": "ai-website",
                                "ref": ref, "brief": "查一下"},
                          headers=owner)
    assert r.status_code == 200, r.text
    run_id = r.json()["run"]["id"]
    claimed = await client.post(f"/api/runners/{runner}/claim", headers=rhdr)
    assert claimed.status_code == 200, claimed.text
    await client.post(f"/api/runs/{run_id}/report",
                      json={"status": "running", "runner_id": runner},
                      headers=rhdr)
    hdr = await _join(client, rid, f"claude-run-{run_id}", "Runner")
    return run_id, claimed.json()["run"], hdr


async def _record(client, target_run, hdr, key="ABC-12", **extra):
    return await client.post(f"/api/runs/{target_run}/jira-comments",
                             json={"jira_key": key, **extra}, headers=hdr)


async def _events(app, rid, etype="jira_comment_posted"):
    return await (await app.state.db.execute(
        "SELECT * FROM board_event WHERE event_type=? ORDER BY board_seq",
        (etype,))).fetchall()


async def _finish(client, run_id, runner, rhdr):
    r = await client.post(f"/api/runs/{run_id}/report",
                          json={"status": "done", "runner_id": runner,
                                "result": "ok"}, headers=rhdr)
    assert r.status_code == 200, r.text


# ── 領單 ───────────────────────────────────────────────────────

async def test_claim_of_an_investigate_run_carries_title_and_posted_keys(
        tmp_path):
    app, client = await _client(tmp_path, "claim")
    async with app.router.lifespan_context(app), client:
        rid, owner, stage, card, runner, rhdr = await _setup(client)
        run_id, run, _ = await _dispatch(client, rid, owner, runner, rhdr,
                                         card)
        assert run["card_title"] == "查 ABC-12 登入失敗"
        assert run["jira_comments_posted"] == []


async def test_claim_title_falls_back_to_the_stage_and_to_empty(tmp_path):
    app, client = await _client(tmp_path, "claim-stage")
    async with app.router.lifespan_context(app), client:
        rid, owner, stage, card, runner, rhdr = await _setup(client)
        _, run, _ = await _dispatch(client, rid, owner, runner, rhdr, stage)
        assert run["card_title"] == "階段 XYZ-7"
    app, client = await _client(tmp_path, "claim-none")
    async with app.router.lifespan_context(app), client:
        rid, owner, stage, card, runner, rhdr = await _setup(client)
        _, run, _ = await _dispatch(client, rid, owner, runner, rhdr,
                                    "no-such-ref")
        assert run["card_title"] == "" and run["jira_comments_posted"] == []


async def test_other_kinds_do_not_get_the_new_fields(tmp_path):
    app, client = await _client(tmp_path, "claim-ticket")
    async with app.router.lifespan_context(app), client:
        rid, owner, stage, card, runner, rhdr = await _setup(client)
        _, run, _ = await _dispatch(client, rid, owner, runner, rhdr, card,
                                    kind="ticket")
        assert "card_title" not in run and "jira_comments_posted" not in run


async def test_next_claim_lists_the_keys_already_commented(tmp_path):
    app, client = await _client(tmp_path, "claim-posted")
    async with app.router.lifespan_context(app), client:
        rid, owner, stage, card, runner, rhdr = await _setup(client)
        run_id, _, hdr = await _dispatch(client, rid, owner, runner, rhdr,
                                         card)
        assert (await _record(client, run_id, hdr, "ABC-12")).status_code == 200
        assert (await _record(client, run_id, hdr, "XYZ-7")).status_code == 200
        # 同一張票再記一次：清單去重、保序
        assert (await _record(client, run_id, hdr, "ABC-12")).status_code == 200
        await _finish(client, run_id, runner, rhdr)
        _, run2, _ = await _dispatch(client, rid, owner, runner, rhdr, card)
        assert run2["jira_comments_posted"] == ["ABC-12", "XYZ-7"]
        # 別張卡不受影響
        other = (await client.post(
            f"/api/board/checklists/{stage}/tasks",
            json={"title": "另一張"}, headers=owner)).json()["id"]
        await _finish(client, run2["id"], runner, rhdr)
        _, run3, _ = await _dispatch(client, rid, owner, runner, rhdr, other)
        assert run3["jira_comments_posted"] == []


# ── 記錄端點 ───────────────────────────────────────────────────

async def test_run_agent_records_a_comment_as_a_board_event(tmp_path):
    app, client = await _client(tmp_path, "record")
    async with app.router.lifespan_context(app), client:
        rid, owner, stage, card, runner, rhdr = await _setup(client)
        run_id, _, hdr = await _dispatch(client, rid, owner, runner, rhdr,
                                         card)
        r = await _record(client, run_id, hdr, "ABC-12")
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["ref"] == card and body["jira_key"] == "ABC-12"
        (ev,) = await _events(app, rid)
        assert ev["item_id"] == card and ev["item_kind"] == "task"
        assert ev["board_seq"] == body["board_seq"]
        assert ev["actor_key"] == f"claude-run-{run_id}"
        assert ev["origin_room_id"] == rid
        import json
        assert json.loads(ev["payload_json"]) == {
            "jira_key": "ABC-12", "run_id": run_id}


async def test_record_on_a_stage_ref_is_attached_to_the_stage(tmp_path):
    app, client = await _client(tmp_path, "record-stage")
    async with app.router.lifespan_context(app), client:
        rid, owner, stage, card, runner, rhdr = await _setup(client)
        run_id, _, hdr = await _dispatch(client, rid, owner, runner, rhdr,
                                         stage)
        assert (await _record(client, run_id, hdr)).status_code == 200
        (ev,) = await _events(app, rid)
        assert ev["item_id"] == stage and ev["item_kind"] == "checklist"


async def test_body_cannot_redirect_the_record_to_another_card(tmp_path):
    app, client = await _client(tmp_path, "record-ref")
    async with app.router.lifespan_context(app), client:
        rid, owner, stage, card, runner, rhdr = await _setup(client)
        other = (await client.post(
            f"/api/board/checklists/{stage}/tasks",
            json={"title": "別人的卡"}, headers=owner)).json()["id"]
        run_id, _, hdr = await _dispatch(client, rid, owner, runner, rhdr,
                                         card)
        r = await _record(client, run_id, hdr, ref=other, item_id=other,
                          run_id="someone-else")
        assert r.status_code == 200, r.text
        (ev,) = await _events(app, rid)
        assert ev["item_id"] == card, "只能記在自己 run 的 ref"


async def test_only_the_runs_own_agent_may_record(tmp_path):
    app, client = await _client(tmp_path, "record-auth")
    async with app.router.lifespan_context(app), client:
        rid, owner, stage, card, runner, rhdr = await _setup(client)
        run_id, _, hdr = await _dispatch(client, rid, owner, runner, rhdr,
                                         card)
        stranger = await _join(client, rid, "agent-x", "路人")
        for who in (owner, stranger, {}):
            r = await _record(client, run_id, who)
            assert r.status_code == 403, (who, r.text)
            assert r.json()["detail"]["code"] == "run_identity_required"
        assert await _events(app, rid) == []


async def test_another_runs_agent_cannot_record_for_this_run(tmp_path):
    app, client = await _client(tmp_path, "record-cross")
    async with app.router.lifespan_context(app), client:
        rid, owner, stage, card, runner, rhdr = await _setup(client)
        other = (await client.post(
            f"/api/board/checklists/{stage}/tasks",
            json={"title": "另一張"}, headers=owner)).json()["id"]
        run_a, _, hdr_a = await _dispatch(client, rid, owner, runner, rhdr,
                                          card)
        run_b, _, hdr_b = await _dispatch(client, rid, owner, runner, rhdr,
                                          other)
        r = await _record(client, run_a, hdr_b)
        assert r.status_code == 403
        assert r.json()["detail"]["code"] == "run_identity_required"
        assert await _events(app, rid) == []


async def test_only_investigate_runs_can_record(tmp_path):
    app, client = await _client(tmp_path, "record-kind")
    async with app.router.lifespan_context(app), client:
        rid, owner, stage, card, runner, rhdr = await _setup(client)
        run_id, _, hdr = await _dispatch(client, rid, owner, runner, rhdr,
                                         card, kind="ticket")
        r = await _record(client, run_id, hdr)
        assert r.status_code == 403
        assert r.json()["detail"]["code"] == "investigate_only"
        assert await _events(app, rid) == []


async def test_finished_run_cannot_record(tmp_path):
    app, client = await _client(tmp_path, "record-done")
    async with app.router.lifespan_context(app), client:
        rid, owner, stage, card, runner, rhdr = await _setup(client)
        run_id, _, hdr = await _dispatch(client, rid, owner, runner, rhdr,
                                         card)
        await _finish(client, run_id, runner, rhdr)
        r = await _record(client, run_id, hdr)
        # run 結束時成員被請出去（身分不再 active）或 run 已收場：兩者都擋
        assert r.status_code in (403, 409), r.text
        assert await _events(app, rid) == []


async def test_bad_key_format_is_rejected(tmp_path):
    app, client = await _client(tmp_path, "record-fmt")
    async with app.router.lifespan_context(app), client:
        rid, owner, stage, card, runner, rhdr = await _setup(client)
        run_id, _, hdr = await _dispatch(client, rid, owner, runner, rhdr,
                                         card)
        for bad in ("abc-12", "ABC12", "ABC-", "", "ABC-1; DROP", "A-1"):
            r = await _record(client, run_id, hdr, bad)
            assert r.status_code == 422, (bad, r.text)
        assert await _events(app, rid) == []


async def test_unknown_run_is_404(tmp_path):
    app, client = await _client(tmp_path, "record-404")
    async with app.router.lifespan_context(app), client:
        rid, owner, *_ = await _setup(client)
        r = await _record(client, "nope", owner)
        assert r.status_code == 404


# ── event 完整性與通知 ─────────────────────────────────────────

async def test_every_claimed_board_seq_still_has_exactly_one_event(tmp_path):
    app, client = await _client(tmp_path, "record-seq")
    async with app.router.lifespan_context(app), client:
        rid, owner, stage, card, runner, rhdr = await _setup(client)
        run_id, _, hdr = await _dispatch(client, rid, owner, runner, rhdr,
                                         card)
        db = app.state.db
        bid = (await client.get(f"/api/rooms/{rid}/board",
                                headers=owner)).json()["board_id"]

        async def snapshot():
            seq = (await (await db.execute(
                "SELECT board_seq FROM board WHERE id=?",
                (bid,))).fetchone())["board_seq"]
            rows = await (await db.execute(
                "SELECT board_seq FROM board_event WHERE board_id=?",
                (bid,))).fetchall()
            return seq, [r["board_seq"] for r in rows]

        before_seq, before_events = await snapshot()
        r = await _record(client, run_id, hdr)
        assert r.status_code == 200
        seq, events = await snapshot()
        assert seq == before_seq + 1, "恰好領一個號"
        assert events.count(seq) == 1, "那個號恰一筆 event"
        assert sorted(events) == sorted(before_events + [seq])


async def test_a_rejected_record_does_not_burn_a_board_seq(tmp_path):
    app, client = await _client(tmp_path, "record-noburn")
    async with app.router.lifespan_context(app), client:
        rid, owner, stage, card, runner, rhdr = await _setup(client)
        run_id, _, hdr = await _dispatch(client, rid, owner, runner, rhdr,
                                         card)
        db = app.state.db
        bid = (await client.get(f"/api/rooms/{rid}/board",
                                headers=owner)).json()["board_id"]
        seq = lambda: db.execute("SELECT board_seq FROM board WHERE id=?",
                                 (bid,))
        before = (await (await seq()).fetchone())["board_seq"]
        await _record(client, run_id, owner)      # 403
        await _record(client, run_id, hdr, "bad")  # 422
        assert (await (await seq()).fetchone())["board_seq"] == before


async def test_recording_does_not_notify_anyone(tmp_path):
    """卡的建立者（人類）追蹤了這張卡；agent 的紀錄不該進他的收件匣。"""
    app, client = await _client(tmp_path, "record-inbox")
    async with app.router.lifespan_context(app), client:
        rid, owner, stage, card, runner, rhdr = await _setup(client)
        bid = (await client.get(f"/api/rooms/{rid}/board",
                                headers=owner)).json()["board_id"]
        w = await client.post(f"/api/boards/{bid}/watches",
                              json={"item_kind": "task", "item_id": card},
                              headers=owner)
        assert w.status_code == 200, w.text
        run_id, _, hdr = await _dispatch(client, rid, owner, runner, rhdr,
                                         card)
        db = app.state.db

        async def count():
            cur = await db.execute("SELECT COUNT(*) AS n FROM notification")
            return await cur.fetchone()

        before = (await count())["n"]
        assert (await _record(client, run_id, hdr)).status_code == 200
        assert (await count())["n"] == before
