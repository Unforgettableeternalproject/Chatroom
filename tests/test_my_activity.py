"""`GET /api/ops/my-activity`：「我在的房間」活動，只回數量。

「我」＝`session.party='host'`；在房判定、私人房／私人板、訊息歸類、
agent 去重與 route、派工、卡片，以及權限與區間錯誤（與 digest 一致）。
"""

import json
import uuid
from datetime import datetime, timezone

import pytest
from httpx import ASGITransport, AsyncClient

from chatroom_server.app import READONLY_TOKEN_ALLOWED, actor_key, create_app
from chatroom_server.config import Config
from chatroom_server.db import DATA_VERSION

pytestmark = pytest.mark.asyncio

ROOT = "root-token"
HUMAN = "human-token"
DAY = {"date": "2026-12-11", "tz": "+08:00"}   # UTC 12/10 16:00 ~ 12/11 16:00


def _auth(token):
    return {"Authorization": f"Bearer {token}"}


def _utc(y, m, d, h=0, mi=0):
    return datetime(y, m, d, h, mi, tzinfo=timezone.utc).isoformat()


INSIDE = _utc(2026, 12, 11, 3)
BEFORE = _utc(2026, 12, 10, 15, 59)
AFTER = _utc(2026, 12, 11, 16, 0)


async def _hub(tmp_path, name, **cfg_kw):
    cfg = Config(db_path=str(tmp_path / f"{name}.db"), api_token=ROOT, **cfg_kw)
    app = create_app(cfg)
    return app, AsyncClient(transport=ASGITransport(app=app),
                            base_url="http://test")


async def _issue(client, label="整合", by=ROOT, audience="readonly"):
    r = await client.post("/api/tokens",
                          json={"label": label, "audience": audience},
                          headers=_auth(by))
    assert r.status_code == 200, r.text
    return r.json()["token"]


async def _room(client, token, session_key, name, visibility="public"):
    r = await client.post("/api/rooms", json={
        "name": name, "visibility": visibility},
        headers={**_auth(token), "X-Session-Key": session_key})
    assert r.status_code == 200, r.text
    return r.json()["id"]


async def _join(client, token, rid, session_key, name, role="agent"):
    kind = "human" if role == "human" else "claude"
    r = await client.post(f"/api/rooms/{rid}/join", json={
        "kind": kind, "role": role, "session_key": session_key,
        "preferred_name": name},
        headers={**_auth(token), "X-Session-Key": session_key})
    assert r.status_code == 200, r.text
    pid = r.json()["participant_id"]
    return pid, {**_auth(token), "X-Participant-Id": pid,
                 "X-Session-Key": session_key}


async def _say(client, rid, hdr, text):
    r = await client.post(f"/api/rooms/{rid}/messages",
                          json={"content": text}, headers=hdr)
    assert r.status_code == 200, r.text


async def _stamp_all(app, when):
    """全部訊息與成員的時間釘到指定時刻（join 的 system 訊息也在內）。"""
    db = app.state.db
    await db.execute("UPDATE message SET created_at=?", (when,))
    await db.execute("UPDATE participant SET joined_at=?, left_at=NULL",
                     (when,))
    await db.commit()


async def _set_presence(app, pid, joined, left=None):
    await app.state.db.execute(
        "UPDATE participant SET joined_at=?, left_at=? WHERE id=?",
        (joined, left, pid))
    await app.state.db.commit()


async def _seed_participant(app, rid, session_key, kind, role, joined,
                            name=None, party="host", run_id="", left=None):
    """直接寫入成員與 session（測「不是從 API 進來」的歸類用）。"""
    db = app.state.db
    now = _utc(2026, 12, 11, 3)
    await db.execute(
        "INSERT OR IGNORE INTO session (session_key, kind, party,"
        " first_seen_at, last_seen_at) VALUES (?,?,?,?,?)",
        (session_key, kind, party, now, now))
    pid = uuid.uuid4().hex
    await db.execute(
        "INSERT INTO participant (id, room_id, kind, session_key,"
        " display_name, role, status, joined_at, last_seen_at, left_at,"
        " run_id) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
        (pid, rid, kind, session_key, name or f"n-{pid[:6]}", role,
         "left" if left else "active", joined, now, left, run_id))
    await db.commit()
    return pid


async def _get(client, token, **params):
    return await client.get("/api/ops/my-activity", params=params,
                            headers=_auth(token))


async def _ok(client, token=ROOT, **params):
    params = params or DAY
    r = await _get(client, token, **params)
    assert r.status_code == 200, r.text
    return r.json()


# ---------- 權限 ----------

async def test_whitelist_contains_endpoint():
    assert ("GET", "/api/ops/my-activity") in READONLY_TOKEN_ALLOWED


async def test_permissions_same_as_digest(tmp_path):
    app, client = await _hub(tmp_path, "perm", human_api_token=HUMAN)
    async with client, app.router.lifespan_context(app):
        assert (await client.get("/api/ops/my-activity")).status_code == 401
        assert (await _get(client, "wrong")).status_code == 401
        # 人類憑證與唯讀權杖可讀
        assert (await _get(client, HUMAN)).status_code == 200
        ro = await _issue(client, "唯讀", by=HUMAN)
        assert (await _get(client, ro)).status_code == 200
        # agent 憑證（分離期的主 token、agent 邀請碼）403，code 同 digest
        for tok in (ROOT, await _issue(client, "agent", by=HUMAN,
                                       audience="agent")):
            r = await _get(client, tok)
            assert r.status_code == 403
            assert r.json()["detail"]["code"] == "digest_forbidden"
            d = await client.get("/api/ops/digest", headers=_auth(tok))
            assert d.status_code == 403
            assert d.json()["detail"] == r.json()["detail"]


async def test_compat_mode_root_token_is_human(tmp_path):
    """未設 human token 的相容期：主 token 當人類憑證，與 digest 一致。"""
    app, client = await _hub(tmp_path, "compat")
    async with client, app.router.lifespan_context(app):
        assert (await _get(client, ROOT)).status_code == 200
        agent = await _issue(client, "agent", audience="agent")
        r = await _get(client, agent)
        assert r.status_code == 403
        assert r.json()["detail"]["code"] == "digest_forbidden"


# ---------- 區間與錯誤行為（與 digest 一致） ----------

async def test_range_matches_digest(tmp_path):
    app, client = await _hub(tmp_path, "range")
    async with client, app.router.lifespan_context(app):
        body = await _ok(client, **DAY)
        d = (await client.get("/api/ops/digest", params=DAY,
                              headers=_auth(ROOT))).json()
        assert body["range"] == d["range"]
        assert body["range"]["since"] == _utc(2026, 12, 10, 16)
        assert body["range"]["until"] == _utc(2026, 12, 11, 16)
        assert body["data_version"] == DATA_VERSION == d["data_version"]
        assert body["app_version"] == d["app_version"] == app.version
        # date 省略＝今天
        today = await _ok(client, tz="+08:00")
        assert today["range"]["date"] is None
        sa = await _ok(client, since="2026-12-11T00:00:00+00:00",
                       until="2026-12-11T06:00:00+00:00")
        assert sa["range"]["date"] is None


@pytest.mark.parametrize("params", [
    {"date": "2026-12-11", "since": "2026-12-11T00:00:00+00:00"},
    {"date": "12/11"},
    {"since": "2026-12-11T06:00:00+00:00", "until": "2026-12-11T00:00:00+00:00"},
    {"until": "2026-12-11T00:00:00+00:00"},
    {"since": "x"},
    {"since": "2026-01-01T00:00:00+00:00", "until": "2026-12-01T00:00:00+00:00"},
    {"date": "2026-12-11", "tz": "+24:00"},
    {"date": "2026-12-11", "tz": "Mars/Base"},
    {"date": "9999-12-31"},
    {"date": "0001-01-01", "tz": "+08:00"},
])
async def test_errors_identical_to_digest(tmp_path, params):
    app, client = await _hub(tmp_path, "err")
    async with client, app.router.lifespan_context(app):
        a = await _get(client, ROOT, **params)
        d = await client.get("/api/ops/digest", params=params,
                             headers=_auth(ROOT))
        assert a.status_code == d.status_code, (params, a.text, d.text)
        assert a.json() == d.json() if a.status_code != 200 else True
        assert a.status_code in (200, 422)


# ---------- 我在的房間：邊界 ----------

async def test_presence_boundaries_and_non_host(tmp_path):
    app, client = await _hub(tmp_path, "presence")
    async with client, app.router.lifespan_context(app):
        guest = await _issue(client, "訪客", audience="human")
        rooms = {}
        for tag in ("left_before", "left_inside", "joined_after", "still",
                    "left_at_start", "joined_at_end"):
            rooms[tag] = await _room(client, ROOT, "host-s", f"房-{tag}")
        pids = {}
        for tag, rid in rooms.items():
            pids[tag], _ = await _join(client, ROOT, rid, "host-s",
                                       f"主持-{tag}", role="human")
        lo, hi = _utc(2026, 12, 10, 16), _utc(2026, 12, 11, 16)
        await _set_presence(app, pids["left_before"],
                            _utc(2026, 12, 9), BEFORE)
        await _set_presence(app, pids["left_inside"],
                            _utc(2026, 12, 9), INSIDE)
        await _set_presence(app, pids["joined_after"], AFTER)
        await _set_presence(app, pids["still"], _utc(2026, 12, 9), None)
        await _set_presence(app, pids["left_at_start"], _utc(2026, 12, 9), lo)
        await _set_presence(app, pids["joined_at_end"], hi)

        # 非 host party 的成員所在的房不算
        other = await _room(client, guest, "guest-s", "別人的房")
        gp, _ = await _join(client, guest, other, "guest-s", "訪客",
                            role="human")
        await _set_presence(app, gp, _utc(2026, 12, 9), None)

        body = await _ok(client)
        # left_before、joined_after、joined_at_end 不算；
        # left_inside、still、left_at_start（left_at >= 區間開始）算
        assert body["rooms_present"] == 3
        # 沒有訊息的房不列在 rooms
        assert body["rooms"] == []


async def test_agent_member_counts_as_presence(tmp_path):
    """人或 agent 在房都算「我在」。"""
    app, client = await _hub(tmp_path, "agentpresence")
    async with client, app.router.lifespan_context(app):
        guest = await _issue(client, "訪客", audience="human")
        rid = await _room(client, guest, "guest-s", "別人的房")
        await _join(client, guest, rid, "guest-s", "訪客", role="human")
        pid, _ = await _join(client, ROOT, rid, "host-agent", "我的代理")
        await _stamp_all(app, INSIDE)
        body = await _ok(client)
        assert body["rooms_present"] == 1
        assert pid


async def test_open_mode_has_no_me(tmp_path):
    cfg = Config(db_path=str(tmp_path / "open.db"), api_token="")
    app = create_app(cfg)
    client = AsyncClient(transport=ASGITransport(app=app), base_url="http://t")
    async with client, app.router.lifespan_context(app):
        rid = (await client.post("/api/rooms", json={
            "name": "x", "session_key": "s"})).json()["id"]
        await client.post(f"/api/rooms/{rid}/join", json={
            "kind": "claude", "role": "agent", "session_key": "s",
            "preferred_name": "甲"})
        r = await client.get("/api/ops/my-activity", params=DAY)
        assert r.status_code == 200
        b = r.json()
        assert b["rooms_present"] == 0 and b["rooms"] == []
        assert b["agents"]["joined"] == 0 and b["tasks_completed"] == 0


# ---------- 私人房／私人板 ----------

async def test_private_room_member_not_creator_counts_with_name(tmp_path):
    app, client = await _hub(tmp_path, "private")
    async with client, app.router.lifespan_context(app):
        guest = await _issue(client, "訪客", audience="human")
        rid = await _room(client, guest, "guest-s", "別人的秘密房",
                          visibility="private")
        _, gh = await _join(client, guest, rid, "guest-s", "訪客",
                            role="human")
        # 我被邀請進去：直接以 host session 成為成員
        await _seed_participant(app, rid, "host-s", "human", "human",
                                INSIDE, name="主持人")
        await _say(client, rid, gh, "秘密")
        # 我不在的別人私人房：完全不出現
        other = await _room(client, guest, "guest-s2", "另一間秘密房",
                            visibility="private")
        _, oh = await _join(client, guest, other, "guest-s2", "訪客二",
                            role="human")
        await _say(client, other, oh, "更秘密")
        await _stamp_all_messages_only(app)
        r = await _get(client, ROOT, **DAY)
        body = r.json()
        assert body["rooms_present"] == 1
        [room] = body["rooms"]
        assert room["id"] == rid
        # 我在的私人房照常回房名；我不在的那間連名字都不出現
        assert room["is_private"] is True and room["name"] == "別人的秘密房"
        assert "另一間秘密房" not in r.text and other not in r.text


async def _stamp_all_messages_only(app):
    await app.state.db.execute("UPDATE message SET created_at=?", (INSIDE,))
    await app.state.db.commit()


# ---------- 訊息計數與歸類 ----------

async def test_message_counts_and_classification(tmp_path):
    app, client = await _hub(tmp_path, "msgs")
    async with client, app.router.lifespan_context(app):
        guest = await _issue(client, "訪客", audience="human")
        # 加發的 agent 憑證沿用訪客那一群，不屬於 host
        r = await client.post("/api/tokens", json={
            "label": "訪客代理", "audience": "agent", "parent_token": guest},
            headers=_auth(ROOT))
        assert r.status_code == 200, r.text
        guest_agent = r.json()["token"]
        rid = await _room(client, ROOT, "host-s", "公開房")
        _, h = await _join(client, ROOT, rid, "host-s", "主持人", role="human")
        _, a = await _join(client, ROOT, rid, "host-agent", "我的代理")
        _, g = await _join(client, guest, rid, "guest-s", "訪客",
                           role="human")
        _, ga = await _join(client, guest_agent, rid, "guest-agent", "他的代理")
        await _say(client, rid, h, "人一")
        await _say(client, rid, h, "人二")
        await _say(client, rid, h, "已刪除")
        await _say(client, rid, a, "我的代理一")
        await _say(client, rid, ga, "他的代理一")
        await _say(client, rid, ga, "他的代理二")
        await _say(client, rid, g, "訪客一")
        await _stamp_all(app, INSIDE)
        await app.state.db.execute(
            "UPDATE message SET deleted=1 WHERE content='已刪除'")
        # 區間外的訊息不算
        await app.state.db.execute(
            "UPDATE message SET created_at=? WHERE content='人二'", (BEFORE,))
        await app.state.db.commit()

        r = await _get(client, ROOT, **DAY)
        body = r.json()
        [room] = body["rooms"]
        assert room["name"] == "公開房" and room["is_private"] is False
        assert room["kind"] == "chat"
        # chat 且未刪除、區間內：人一、我的代理一、他的代理×2、訪客一
        assert room["message_count"] == 5
        assert room["my_messages"] == 1          # 只有「我」的人類
        assert room["agent_messages"] == 3       # 別人的 agent 也算
        # 訪客（非 host 人類）兩者都不算，但計入 message_count
        assert room["agents_joined"] == 1        # 只算「我」的 agent
        assert body["rooms_present"] == 1


async def test_rooms_sorted_by_message_count_desc(tmp_path):
    app, client = await _hub(tmp_path, "sort")
    async with client, app.router.lifespan_context(app):
        ids = []
        for i, n in enumerate((1, 3, 2)):
            rid = await _room(client, ROOT, "host-s", f"房{i}")
            _, h = await _join(client, ROOT, rid, "host-s", f"主{i}",
                               role="human")
            for _ in range(n):
                await _say(client, rid, h, "話")
            ids.append(rid)
        await _stamp_all(app, INSIDE)
        body = await _ok(client)
        assert [r["message_count"] for r in body["rooms"]] == [3, 2, 1]
        assert body["rooms_present"] == 3


# ---------- agents ----------

async def test_agents_dedupe_routes_and_kinds(tmp_path):
    app, client = await _hub(tmp_path, "agents")
    async with client, app.router.lifespan_context(app):
        r1 = await _room(client, ROOT, "host-s", "房一")
        r2 = await _room(client, ROOT, "host-s", "房二")
        await _seed_participant(app, r1, "host-s", "human", "human", INSIDE)
        await _seed_participant(app, r2, "host-s", "human", "human", INSIDE)
        # run：run_id 非空
        await _seed_participant(app, r1, "claude-run-aaa", "claude", "agent",
                                INSIDE, run_id="aaa")
        # assignment：有 accepted 的指派
        await _seed_participant(app, r1, "assigned-s", "codex", "agent",
                                INSIDE)
        await app.state.db.execute(
            "INSERT INTO assignment (id, room_id, target_session_key, status,"
            " party, created_at) VALUES (?,?,?,?,?,?)",
            ("as1", r1, "assigned-s", "accepted", "host", INSIDE))
        # pending 的指派不算 assignment → self
        await _seed_participant(app, r1, "pending-s", "claude", "agent",
                                INSIDE)
        await app.state.db.execute(
            "INSERT INTO assignment (id, room_id, target_session_key, status,"
            " party, created_at) VALUES (?,?,?,?,?,?)",
            ("as2", r1, "pending-s", "pending", "host", INSIDE))
        # self：同一個 session_key 進兩間房，只算一個
        await _seed_participant(app, r1, "self-s", "claude", "agent", INSIDE)
        await _seed_participant(app, r2, "self-s", "claude", "agent", INSIDE)
        # 非 host 的 agent、區間外加入的 agent 都不算
        await _seed_participant(app, r1, "stranger-s", "claude", "agent",
                                INSIDE, party="p:other")
        await _seed_participant(app, r1, "early-s", "claude", "agent", BEFORE)
        await _seed_participant(app, r1, "late-s", "claude", "agent", AFTER)

        body = await _ok(client)
        ag = body["agents"]
        assert ag["joined"] == 4
        assert ag["by_route"] == {"run": 1, "assignment": 1, "self": 2}
        assert ag["by_kind"] == {"claude": 3, "codex": 1}


async def test_agent_route_precedence_per_session_key(tmp_path):
    """同一個 session_key 多次加入：run > assignment > self。"""
    app, client = await _hub(tmp_path, "prec")
    async with client, app.router.lifespan_context(app):
        r1 = await _room(client, ROOT, "host-s", "房一")
        r2 = await _room(client, ROOT, "host-s", "房二")
        await _seed_participant(app, r1, "host-s", "human", "human", INSIDE)
        await _seed_participant(app, r1, "dup-s", "claude", "agent", INSIDE)
        await _seed_participant(app, r2, "dup-s", "claude", "agent", INSIDE)
        await app.state.db.execute(
            "INSERT INTO assignment (id, room_id, target_session_key, status,"
            " party, created_at) VALUES (?,?,?,?,?,?)",
            ("as1", r2, "dup-s", "accepted", "host", INSIDE))
        await app.state.db.commit()
        ag = (await _ok(client))["agents"]
        assert ag["joined"] == 1
        assert ag["by_route"] == {"run": 0, "assignment": 1, "self": 0}


# ---------- runs ----------

async def _run(app, rid, status, ended=None):
    await app.state.db.execute(
        "INSERT INTO agent_run (id, room_id, kind, status, created_at,"
        " updated_at, ended_at, ref) VALUES (?,?,?,?,?,?,?,?)",
        (uuid.uuid4().hex, rid, "ticket", status, INSIDE, INSIDE, ended,
         uuid.uuid4().hex))
    await app.state.db.commit()


async def test_runs_by_status_and_range(tmp_path):
    app, client = await _hub(tmp_path, "runs")
    async with client, app.router.lifespan_context(app):
        rid = await _room(client, ROOT, "host-s", "工作房")
        await _seed_participant(app, rid, "host-s", "human", "human", INSIDE)
        for st, when in (("done", INSIDE), ("done", INSIDE),
                         ("done", BEFORE), ("failed", INSIDE),
                         ("cancelled", INSIDE), ("cancelled", AFTER),
                         ("handoff", INSIDE)):
            await _run(app, rid, st, when)
        for st in ("queued", "running"):
            await _run(app, rid, st)

        # 我不在的房間：那裡的派工一筆都不算
        other = await _room(client, ROOT, "guest-s", "別人的工作房")
        await _seed_participant(app, other, "guest-s", "human", "human",
                                INSIDE, party="guest")
        for st, when in (("done", INSIDE), ("failed", INSIDE),
                         ("cancelled", INSIDE)):
            await _run(app, other, st, when)
        await _run(app, other, "running")

        # 過去的日期：done／failed／cancelled 依結束時間，active 為 0
        past = (await _ok(client))["runs"]
        assert past == {"done": 2, "failed": 1, "cancelled": 1, "active": 0}

        # 涵蓋現在的區間（預設今天）：active＝目前未結束（handoff 已結束，不算）
        today = (await _ok(client, tz="UTC"))["runs"]
        assert today["active"] == 2


# ---------- boards / tasks_completed ----------

async def _board_with_done(client, app, token, session_key, room_name,
                           n_done, when=INSIDE, visibility=None):
    rid = await _room(client, token, session_key, room_name)
    _, hdr = await _join(client, token, rid, session_key, "成員",
                         role="human")
    tids = []
    for i in range(n_done):
        r = await client.post(f"/api/rooms/{rid}/board/tasks",
                              json={"title": f"卡片標題{room_name}{i}"},
                              headers=hdr)
        assert r.status_code == 200, r.text
        tids.append(r.json()["id"])
    bid = (await client.get(f"/api/rooms/{rid}/board",
                            headers=hdr)).json()["board_id"]
    db = app.state.db
    for tid in tids:
        await db.execute(
            "UPDATE board_task SET status='done', completed_at=? WHERE id=?",
            (when, tid))
    if visibility:
        await db.execute("UPDATE board SET visibility=? WHERE id=?",
                         (visibility, bid))
    await db.commit()
    return rid, bid


async def test_boards_and_tasks_completed(tmp_path):
    app, client = await _hub(tmp_path, "boards")
    async with client, app.router.lifespan_context(app):
        guest = await _issue(client, "訪客", audience="human")
        # 我在的房間的板（公開）：2 張
        _, pub = await _board_with_done(client, app, ROOT, "host-s", "公開板房", 2)
        # 我在的房間的私人板：1 張，照常回板名
        _, priv = await _board_with_done(client, app, ROOT, "host-s2",
                                         "私人板房", 1, visibility="private")
        # 別人的房、別人的板：不算
        grid, theirs = await _board_with_done(client, app, guest, "guest-s",
                                              "別人的板房", 3)
        # 別人的房，但板擁有者是「我」：算
        grid2, mine_owned = await _board_with_done(client, app, guest,
                                                   "guest-s2", "別人房我的板", 4)
        await app.state.db.execute(
            "UPDATE board SET owner_actor_key=? WHERE id=?",
            (actor_key("host-s"), mine_owned))
        # 我在的房間，但卡在區間外完成：不算
        _, old = await _board_with_done(client, app, ROOT, "host-s3",
                                        "舊板房", 5, when=BEFORE)
        # 別人的私人板、我在那間房：掛在我在的房間，算（也回板名）
        await _seed_participant(app, grid, "host-s", "human", "human", INSIDE,
                                name="旁聽")
        await app.state.db.execute(
            "UPDATE board SET visibility='private' WHERE id=?", (theirs,))
        await app.state.db.commit()

        r = await _get(client, ROOT, **DAY)
        assert r.status_code == 200, r.text
        body = r.json()
        by_id = {b["id"]: b for b in body["boards"]}
        assert set(by_id) == {pub, priv, theirs, mine_owned}
        assert old not in by_id
        assert by_id[pub]["tasks_done"] == 2 and by_id[pub]["is_private"] is False
        assert by_id[pub]["name"]
        assert by_id[priv]["name"] and by_id[priv]["is_private"] is True
        assert by_id[theirs]["name"] and by_id[theirs]["is_private"] is True
        assert [b["tasks_done"] for b in body["boards"]] == sorted(
            (b["tasks_done"] for b in body["boards"]), reverse=True)
        assert body["tasks_completed"] == 2 + 1 + 3 + 4
        assert "卡片標題" not in r.text


async def test_board_not_mine_is_excluded(tmp_path):
    app, client = await _hub(tmp_path, "notmine")
    async with client, app.router.lifespan_context(app):
        guest = await _issue(client, "訪客", audience="human")
        await _board_with_done(client, app, guest, "guest-s", "別人的板房", 3)
        body = await _ok(client)
        assert body["boards"] == [] and body["tasks_completed"] == 0


# ---------- 不洩漏內容 ----------

async def test_response_has_counts_only(tmp_path):
    app, client = await _hub(tmp_path, "noleak")
    async with client, app.router.lifespan_context(app):
        guest = await _issue(client, "訪客", audience="human")
        rid = await _room(client, ROOT, "host-s", "公開房")
        _, h = await _join(client, ROOT, rid, "host-s", "獨特主持人名", role="human")
        _, a = await _join(client, ROOT, rid, "host-a", "獨特代理名")
        _, g = await _join(client, guest, rid, "guest-s", "獨特訪客名",
                           role="human")
        await _say(client, rid, h, "獨特訊息內容甲")
        await _say(client, rid, a, "獨特訊息內容乙")
        await client.post(f"/api/rooms/{rid}/board/tasks",
                          json={"title": "獨特卡片標題"}, headers=h)
        await client.post(f"/api/rooms/{rid}/questions", json={
            "target": "獨特主持人名", "prompt": "獨特提問內容"}, headers=a)
        await _stamp_all(app, INSIDE)
        await app.state.db.execute(
            "UPDATE board_task SET status='done', completed_at=?", (INSIDE,))
        await app.state.db.commit()

        r = await _get(client, ROOT, **DAY)
        assert r.status_code == 200
        text = json.dumps(r.json(), ensure_ascii=False)
        for secret in ("獨特訊息內容", "獨特卡片標題", "獨特提問內容",
                       "獨特主持人名", "獨特代理名", "獨特訪客名",
                       "host-s", "host-a", "guest-s"):
            assert secret not in text, secret
        assert r.json()["tasks_completed"] == 1
