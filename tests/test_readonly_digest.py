"""每日彙總端點與唯讀整合權杖。

兩件事一起驗，因為它們是同一個功能的兩半：
- `GET /api/ops/digest`：計數、時區日界、私人房／私人板規則、不含內容
- `access_token.audience='readonly'`：白名單以外一律 403（預設拒絕）、可撤銷
"""

from datetime import datetime, timedelta, timezone

import pytest
from httpx import ASGITransport, AsyncClient

from chatroom_server.app import READONLY_TOKEN_ALLOWED, create_app
from chatroom_server.config import Config
from chatroom_server.db import DATA_VERSION

pytestmark = pytest.mark.asyncio

ROOT = "root-token"
HUMAN = "human-token"


def _auth(token):
    return {"Authorization": f"Bearer {token}"}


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
    return {**_auth(token), "X-Participant-Id": r.json()["participant_id"],
            "X-Session-Key": session_key}


async def _say(client, rid, hdr, text="內容"):
    r = await client.post(f"/api/rooms/{rid}/messages",
                          json={"content": text}, headers=hdr)
    assert r.status_code == 200, r.text


async def _stamp_messages(app, rid, when):
    """把房內全部訊息的時間釘到指定時刻（測日界用）。"""
    await app.state.db.execute(
        "UPDATE message SET created_at=? WHERE room_id=?", (when, rid))
    await app.state.db.commit()


def _utc(y, m, d, h=0, mi=0):
    return datetime(y, m, d, h, mi, tzinfo=timezone.utc).isoformat()


async def _digest(client, token, **params):
    return await client.get("/api/ops/digest", params=params,
                            headers=_auth(token))


# ---------- digest：計數與日界 ----------

async def test_digest_counts_and_timezone_boundary(tmp_path):
    """台北 12/11 ＝ UTC 12/10 16:00 ~ 12/11 16:00。邊界兩側各放一則。"""
    app, client = await _hub(tmp_path, "tz")
    async with client, app.router.lifespan_context(app):
        rid = await _room(client, ROOT, "host-s", "公開房")
        h = await _join(client, ROOT, rid, "host-s", "主持人", role="human")
        a = await _join(client, ROOT, rid, "agent-s", "代理甲")
        await _say(client, rid, h, "一")
        await _say(client, rid, h, "二")
        await _say(client, rid, a, "三")
        await _say(client, rid, a, "四")
        # 先全部釘在區間內，再把其中一則挪到邊界之外
        await _stamp_messages(app, rid, _utc(2026, 12, 11, 3))
        await app.state.db.execute(
            "UPDATE message SET created_at=? WHERE room_id=? AND content=?",
            (_utc(2026, 12, 10, 15, 59), rid, "一"))   # 台北 12/10 23:59
        await app.state.db.execute(
            "UPDATE message SET created_at=? WHERE room_id=? AND content=?",
            (_utc(2026, 12, 11, 16, 0), rid, "四"))    # 台北 12/12 00:00
        await app.state.db.commit()

        r = await _digest(client, ROOT, date="2026-12-11", tz="+08:00")
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["data_version"] == DATA_VERSION
        assert body["range"]["since"] == _utc(2026, 12, 10, 16)
        assert body["range"]["until"] == _utc(2026, 12, 11, 16)
        [room] = body["rooms"]
        assert room["name"] == "公開房"
        assert room["is_private"] is False
        # 「一」「四」在邊界外；剩 二（人）三（agent）
        assert room["message_count"] == 2
        assert room["human_speakers"] == 1
        assert room["agent_speakers"] == 1
        assert room["creator_is_host"] is True
        # 不回訊息內容
        assert "二" not in r.text and "三" not in r.text


async def test_digest_iana_timezone(tmp_path):
    pytest.importorskip("tzdata")
    app, client = await _hub(tmp_path, "iana")
    async with client, app.router.lifespan_context(app):
        r = await _digest(client, ROOT, date="2026-12-11", tz="Asia/Taipei")
        assert r.status_code == 200, r.text
        assert r.json()["range"]["since"] == _utc(2026, 12, 10, 16)
        bad = await _digest(client, ROOT, date="2026-12-11", tz="Mars/Base")
        assert bad.status_code == 422
        assert bad.json()["detail"]["code"] == "invalid_tz"


async def test_digest_since_until_and_bad_ranges(tmp_path):
    app, client = await _hub(tmp_path, "range")
    async with client, app.router.lifespan_context(app):
        r = await _digest(client, ROOT, since="2026-12-11T00:00:00+00:00",
                          until="2026-12-11T06:00:00+00:00")
        assert r.status_code == 200
        assert r.json()["range"]["date"] is None
        for params in (
            {"date": "2026-12-11", "since": "2026-12-11T00:00:00+00:00"},
            {"date": "12/11"},
            {"since": "2026-12-11T06:00:00+00:00",
             "until": "2026-12-11T00:00:00+00:00"},
            {"until": "2026-12-11T00:00:00+00:00"},
            {"since": "2026-01-01T00:00:00+00:00",
             "until": "2026-12-01T00:00:00+00:00"},
        ):
            r = await _digest(client, ROOT, **params)
            assert r.status_code == 422, (params, r.text)


async def test_digest_deleted_and_system_messages_not_counted(tmp_path):
    app, client = await _hub(tmp_path, "kinds")
    async with client, app.router.lifespan_context(app):
        rid = await _room(client, ROOT, "host-s", "房")
        h = await _join(client, ROOT, rid, "host-s", "主持人", role="human")
        await _say(client, rid, h, "留下")
        await _say(client, rid, h, "刪掉")
        await app.state.db.execute(
            "UPDATE message SET deleted=1 WHERE room_id=? AND content='刪掉'",
            (rid,))
        await app.state.db.commit()
        # join 會產生 system 訊息；它們不能被算進來
        r = await _digest(client, ROOT, since="2000-01-01T00:00:00+00:00",
                          until="2100-01-01T00:00:00+00:00")
        # 區間 > 93 天會被擋，所以改用今天
        assert r.status_code == 422
        r = await _digest(client, ROOT)
        [room] = r.json()["rooms"]
        assert room["message_count"] == 1


# ---------- digest：私人房規則 ----------

async def test_private_room_rules(tmp_path):
    app, client = await _hub(tmp_path, "private")
    async with client, app.router.lifespan_context(app):
        guest = await _issue(client, "訪客", audience="human")

        # 主持人本人的私人房：列出、不帶房名
        mine = await _room(client, ROOT, "host-s", "我的秘密房",
                           visibility="private")
        h = await _join(client, ROOT, mine, "host-s", "主持人", role="human")
        await _say(client, mine, h)
        # 別人的私人房：完全不出現
        theirs = await _room(client, guest, "guest-s", "別人的秘密房",
                             visibility="private")
        g = await _join(client, guest, theirs, "guest-s", "訪客", role="human")
        await _say(client, theirs, g)
        # 別人的公開房：列出、帶房名、creator_is_host=False
        pub = await _room(client, guest, "guest-s", "別人的公開房")
        gp = await _join(client, guest, pub, "guest-s", "訪客", role="human")
        await _say(client, pub, gp)

        r = await _digest(client, ROOT)
        assert r.status_code == 200, r.text
        by_id = {x["id"]: x for x in r.json()["rooms"]}
        assert set(by_id) == {mine, pub}
        assert by_id[mine]["is_private"] is True
        assert by_id[mine]["name"] is None
        assert by_id[mine]["creator_is_host"] is True
        assert by_id[pub]["name"] == "別人的公開房"
        assert by_id[pub]["creator_is_host"] is False
        # 房名與別人私人房的 id 都不能出現在回應任何位置
        assert "我的秘密房" not in r.text
        assert "別人的秘密房" not in r.text
        assert theirs not in r.text


async def test_open_mode_private_rooms_never_listed(tmp_path):
    """開放模式沒有身分，每個 session 都落在 host 群——不能因此把私人房
    都當成「主持人本人」的。"""
    cfg = Config(db_path=str(tmp_path / "open.db"), api_token="")
    app = create_app(cfg)
    client = AsyncClient(transport=ASGITransport(app=app), base_url="http://t")
    async with client, app.router.lifespan_context(app):
        rid = (await client.post("/api/rooms", json={
            "name": "秘密", "visibility": "private", "session_key": "s"})).json()["id"]
        j = await client.post(f"/api/rooms/{rid}/join", json={
            "kind": "claude", "role": "agent", "session_key": "s",
            "preferred_name": "甲"})
        await client.post(f"/api/rooms/{rid}/messages", json={"content": "x"},
                          headers={"X-Participant-Id": j.json()["participant_id"],
                                   "X-Session-Key": "s"})
        r = await client.get("/api/ops/digest")
        assert r.status_code == 200
        assert r.json()["rooms"] == []


# ---------- digest：週期與卡片 ----------

async def _cycle(client, app, rid, hdr, title, when, done=2, cancelled=1,
                 moved=1, todo=1):
    oid = (await client.post(f"/api/rooms/{rid}/board/objectives",
                             json={"title": title}, headers=hdr)).json()["id"]
    cid = (await client.post(f"/api/board/objectives/{oid}/checklists",
                             json={"title": "階段一"},
                             headers=hdr)).json()["id"]
    tids = []
    for i in range(done + cancelled + moved + todo):
        r = await client.post(f"/api/board/checklists/{cid}/tasks",
                              json={"title": f"卡{i}"}, headers=hdr)
        assert r.status_code == 200, r.text
        tids.append(r.json()["id"])
    plan = (["done"] * done + ["cancelled"] * cancelled
            + ["moved"] * moved + ["todo"] * todo)
    db = app.state.db
    for tid, st in zip(tids, plan):
        await db.execute(
            "UPDATE board_task SET status=?, completed_at=? WHERE id=?",
            (st, when if st != "todo" else None, tid))
    await db.execute(
        "UPDATE board_objective SET status='done', completed_at=? WHERE id=?",
        (when, oid))
    await db.commit()
    return oid


async def test_digest_cycles_and_completed_tasks(tmp_path):
    app, client = await _hub(tmp_path, "cycles")
    async with client, app.router.lifespan_context(app):
        rid = await _room(client, ROOT, "host-s", "板房")
        hdr = await _join(client, ROOT, rid, "host-s", "主持人", role="human")
        inside = _utc(2026, 12, 11, 3)
        inc = await _cycle(client, app, rid, hdr, "當天完成", inside)
        await _cycle(client, app, rid, hdr, "前一天完成",
                     _utc(2026, 12, 10, 3))

        r = await _digest(client, ROOT, date="2026-12-11", tz="+08:00")
        assert r.status_code == 200, r.text
        body = r.json()
        [c] = body["cycles"]
        assert c["id"] == inc
        assert c["title"] == "當天完成"
        assert c["board_name"]
        assert c["completed_at"] == inside
        assert c["stage_count"] == 1
        assert (c["task_total"], c["tasks_done"], c["tasks_cancelled"],
                c["tasks_moved"]) == (5, 2, 1, 1)
        # 當天完成的卡：只有 inside 那個週期的 2 張 done
        assert body["tasks_completed"] == 2


async def test_digest_private_board_of_others_is_hidden(tmp_path):
    app, client = await _hub(tmp_path, "pboard")
    async with client, app.router.lifespan_context(app):
        guest = await _issue(client, "訪客", audience="human")
        when = _utc(2026, 12, 11, 3)

        grid = await _room(client, guest, "guest-s", "訪客房")
        gh = await _join(client, guest, grid, "guest-s", "訪客", role="human")
        await _cycle(client, app, grid, gh, "別人的週期", when)
        gbid = (await client.get(f"/api/rooms/{grid}/board",
                                 headers=gh)).json()["board_id"]
        await app.state.db.execute(
            "UPDATE board SET visibility='private' WHERE id=?", (gbid,))

        hrid = await _room(client, ROOT, "host-s", "主持人房")
        hh = await _join(client, ROOT, hrid, "host-s", "主持人", role="human")
        await _cycle(client, app, hrid, hh, "我的週期", when, done=1,
                     cancelled=0, moved=0, todo=0)
        hbid = (await client.get(f"/api/rooms/{hrid}/board",
                                 headers=hh)).json()["board_id"]
        await app.state.db.execute(
            "UPDATE board SET visibility='private' WHERE id=?", (hbid,))
        await app.state.db.commit()

        body = (await _digest(client, ROOT, date="2026-12-11",
                              tz="UTC")).json()
        [c] = body["cycles"]
        assert c["title"] == "我的週期"
        assert c["board_is_private"] is True
        assert c["board_name"] is None
        assert body["tasks_completed"] == 1   # 別人私人板的 done 不計


# ---------- 權限 ----------

async def test_digest_requires_auth_and_human_or_readonly(tmp_path):
    app, client = await _hub(tmp_path, "perm", human_api_token=HUMAN)
    async with client, app.router.lifespan_context(app):
        assert (await client.get("/api/ops/digest")).status_code == 401
        assert (await _digest(client, "wrong")).status_code == 401
        # 分離期：人類憑證可以；agent 用的主 token 與 agent 邀請碼不行
        assert (await _digest(client, HUMAN)).status_code == 200
        r = await _digest(client, ROOT)
        assert r.status_code == 403
        assert r.json()["detail"]["code"] == "digest_forbidden"
        agent = await _issue(client, "agent", by=HUMAN, audience="agent")
        assert (await _digest(client, agent)).status_code == 403
        ro = await _issue(client, "唯讀", by=HUMAN)
        assert (await _digest(client, ro)).status_code == 200


# ---------- 唯讀權杖 ----------

@pytest.mark.parametrize("split", [False, True])
async def test_readonly_token_whitelist(tmp_path, split):
    kw = {"human_api_token": HUMAN} if split else {}
    app, client = await _hub(tmp_path, f"wl{int(split)}", **kw)
    owner = HUMAN if split else ROOT
    async with client, app.router.lifespan_context(app):
        ro = await _issue(client, "Utopia", by=owner)
        rid = await _room(client, owner, "host-s", "房")
        hdr = await _join(client, owner, rid, "host-s", "主持人", role="human")
        r = await client.post(f"/api/rooms/{rid}/board/tasks",
                              json={"title": "卡"}, headers=hdr)
        bid = (await client.get(f"/api/rooms/{rid}/board",
                                headers=hdr)).json()["board_id"]

        ok = [
            ("/api/health", None),
            ("/api/ops/digest", None),
            ("/api/boards", None),
            (f"/api/boards/{bid}/cycles", None),
            (f"/api/boards/{bid}/events", None),
        ]
        for path, _ in ok:
            r = await client.get(path, headers=_auth(ro))
            assert r.status_code == 200, (path, r.status_code, r.text)
        # 唯讀權杖看得到所有板，不需要 session
        boards = (await client.get("/api/boards", headers=_auth(ro))).json()
        assert [b["id"] for b in boards["boards"]] == [bid]

        # 其他讀取端點、寫入端點、權杖管理、即時通道：一律 403
        denied = [
            ("GET", "/api/rooms"), ("GET", f"/api/rooms/{rid}"),
            ("GET", f"/api/rooms/{rid}/messages"),
            ("GET", f"/api/boards/{bid}/outline"),
            ("GET", "/api/tokens"),
            ("POST", "/api/rooms"), ("POST", f"/api/rooms/{rid}/join"),
            ("POST", f"/api/rooms/{rid}/messages"),
            ("POST", "/api/boards"), ("POST", f"/api/boards/{bid}/objectives"),
            ("POST", "/api/tokens"), ("DELETE", f"/api/tokens/{ro}"),
            ("PATCH", f"/api/rooms/{rid}"), ("DELETE", f"/api/rooms/{rid}"),
        ]
        for method, path in denied:
            r = await client.request(method, path, json={},
                                     headers=_auth(ro))
            assert r.status_code == 403, (method, path, r.status_code)
            assert r.json()["detail"]["code"] == "readonly_token_forbidden"
        # 白名單端點只開 GET
        r = await client.post("/api/boards", json={"name": "x"},
                              headers=_auth(ro))
        assert r.status_code == 403
        # 帶 X-Host-View 也升不了級
        r = await client.get(f"/api/rooms/{rid}",
                             headers={**_auth(ro), "X-Host-View": "1"})
        assert r.status_code == 403


async def test_readonly_token_cannot_open_websocket_identity(tmp_path):
    from fastapi.testclient import TestClient
    from starlette.websockets import WebSocketDisconnect

    cfg = Config(db_path=str(tmp_path / "ws.db"), api_token=ROOT)
    app = create_app(cfg)
    async with app.router.lifespan_context(app):
        ro = await _issue_sync(app)
    with TestClient(app) as tc:
        with pytest.raises(WebSocketDisconnect):
            with tc.websocket_connect(f"/ws?token={ro}"):
                pass


async def _issue_sync(app):
    import uuid
    tok = uuid.uuid4().hex
    await app.state.db.execute(
        "INSERT INTO access_token (token, label, audience, party, created_at)"
        " VALUES (?,?,?,?,?)", (tok, "ro", "readonly", "", "2026-01-01T00:00:00+00:00"))
    await app.state.db.commit()
    return tok


async def test_readonly_token_revoke_and_rotate(tmp_path):
    app, client = await _hub(tmp_path, "revoke")
    async with client, app.router.lifespan_context(app):
        ro = await _issue(client, "甲")
        other = await _issue(client, "乙")
        assert (await client.get("/api/boards", headers=_auth(ro))).status_code == 200

        # 換發：舊的失效、新的仍是唯讀（audience 沿用）
        r = await client.post(f"/api/tokens/{ro}/rotate", headers=_auth(ROOT))
        assert r.status_code == 200
        new = r.json()["token"]
        assert r.json()["audience"] == "readonly"
        assert (await client.get("/api/boards", headers=_auth(ro))).status_code == 401
        assert (await client.get("/api/rooms", headers=_auth(new))).status_code == 403

        # 撤銷
        assert (await client.delete(f"/api/tokens/{new}",
                                    headers=_auth(ROOT))).status_code == 200
        assert (await client.get("/api/boards", headers=_auth(new))).status_code == 401
        # 另一張不受影響
        assert (await client.get("/api/boards", headers=_auth(other))).status_code == 200

        # 清單看得到 label 與 audience
        rows = (await client.get("/api/tokens", headers=_auth(ROOT))).json()["tokens"]
        assert [(t["label"], t["audience"]) for t in rows] == [("乙", "readonly")]


async def test_readonly_token_cannot_mint_and_no_parent(tmp_path):
    app, client = await _hub(tmp_path, "mint")
    async with client, app.router.lifespan_context(app):
        ro = await _issue(client, "唯讀")
        r = await client.post("/api/tokens", json={"label": "x"},
                              headers=_auth(ro))
        assert r.status_code == 403
        # 不能掛在其他邀請底下
        parent = await _issue(client, "人", audience="human")
        r = await client.post("/api/tokens", json={
            "label": "x", "audience": "readonly", "parent_token": parent},
            headers=_auth(ROOT))
        assert r.status_code == 422
        # 不合法的 audience
        r = await client.post("/api/tokens", json={"audience": "admin"},
                              headers=_auth(ROOT))
        assert r.status_code == 422


async def test_readonly_whitelist_is_the_only_gate(tmp_path):
    """守衛：列舉 app 的所有路由，唯讀權杖打過去，白名單以外沒有任何一條
    回 403 以外的狀態。以後新增路由卻忘了它，這裡會紅——預設拒絕要由
    `require_auth` 擔，而不是各路由各自記得。"""
    import re

    app, client = await _hub(tmp_path, "enum")
    async with client, app.router.lifespan_context(app):
        ro = await _issue(client, "唯讀")
        allowed = [(m, re.compile("^" + re.escape(p).replace(r"\{\}", "[^/]+") + "$"))
                   for m, p in READONLY_TOKEN_ALLOWED]
        unguarded = []
        for route in app.routes:
            methods = getattr(route, "methods", None)
            path = getattr(route, "path", "")
            if not methods or not path.startswith("/api/"):
                continue
            concrete = path
            for seg in [s for s in path.split("/") if s.startswith("{")]:
                concrete = concrete.replace(seg, "x")
            for method in methods - {"HEAD", "OPTIONS"}:
                if any(m == method and pat.match(concrete) for m, pat in allowed):
                    continue
                r = await client.request(method, concrete, json={},
                                         headers=_auth(ro))
                if r.status_code != 403:
                    unguarded.append((method, path, r.status_code))
        # 沒掛 `require_auth` 的公開端點（health 在白名單內，其餘若有會列在這裡）
        assert unguarded == []


# ---------- 唯讀權杖不可見別人的私人板 ----------

async def test_readonly_token_cannot_see_others_private_boards(tmp_path):
    app, client = await _hub(tmp_path, "ro_private_board")
    async with client, app.router.lifespan_context(app):
        guest = await _issue(client, "訪客", audience="human")
        ro = await _issue(client, "唯讀")

        async def board(token, key, room_name, visibility):
            rid = await _room(client, token, key, room_name)
            hdr = await _join(client, token, rid, key, "成員", role="human")
            r = await client.post(f"/api/rooms/{rid}/board/tasks",
                                  json={"title": "卡"}, headers=hdr)
            assert r.status_code == 200, r.text
            bid = (await client.get(f"/api/rooms/{rid}/board",
                                    headers=hdr)).json()["board_id"]
            await app.state.db.execute(
                "UPDATE board SET visibility=? WHERE id=?", (visibility, bid))
            await app.state.db.commit()
            return bid

        theirs_private = await board(guest, "guest-s", "別人私人板房", "private")
        theirs_public = await board(guest, "guest-s2", "別人公開板房", "public")
        mine_private = await board(ROOT, "host-s", "我的私人板房", "private")

        r = await client.get("/api/boards", headers=_auth(ro))
        assert r.status_code == 200, r.text
        ids = {b["id"] for b in r.json()["boards"]}
        assert ids == {theirs_public, mine_private}
        assert theirs_private not in r.text

        for tail in ("cycles", "events"):
            r = await client.get(f"/api/boards/{theirs_private}/{tail}",
                                 headers=_auth(ro))
            assert r.status_code == 404, (tail, r.status_code)
            assert r.json()["detail"]["code"] == "board_not_found"
            for ok in (theirs_public, mine_private):
                r = await client.get(f"/api/boards/{ok}/{tail}",
                                     headers=_auth(ro))
                assert r.status_code == 200, (tail, r.text)

        # 主持人視角（人類憑證＋明示標頭）的行為不變：看得到別人的私人板
        h = {**_auth(ROOT), "X-Host-View": "1"}
        r = await client.get("/api/boards", headers=h)
        assert theirs_private in {b["id"] for b in r.json()["boards"]}
        assert (await client.get(f"/api/boards/{theirs_private}/cycles",
                                 headers=h)).status_code == 200


# ---------- digest 邊界輸入 ----------

@pytest.mark.parametrize("params", [
    {"date": "2026-12-11", "tz": "+24:00"},
    {"date": "2026-12-11", "tz": "+99:99"},
    {"date": "2026-12-11", "tz": "-08:60"},
    {"date": "9999-12-31"},
    {"date": "0001-01-01", "tz": "+08:00"},
    {"since": "0001-01-01T00:00:00+08:00"},
    {"since": "9999-12-31T23:59:59+00:00", "until": "9999-12-31T23:59:59-08:00"},
])
async def test_digest_edge_inputs_are_422_not_500(tmp_path, params):
    app, client = await _hub(tmp_path, "edge")
    async with client, app.router.lifespan_context(app):
        r = await _digest(client, ROOT, **params)
        assert r.status_code == 422, (params, r.status_code, r.text)
        assert r.json()["detail"]["code"] in ("invalid_tz", "invalid_range",
                                              "range_too_large")
