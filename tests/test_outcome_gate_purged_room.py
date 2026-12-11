"""房被硬刪之後，板仍可宣告結局（掛過房的歷史不因房消失而消失）。

`_purge_room` 硬刪 `room` 列，`board_room` 歷史列仍在（只標 `detached_at`）。
gate 若用 INNER JOIN room，這些列被濾掉，「掛過、房已刪」被誤判成
`never_attached`，板永遠收不了尾。
"""

import pytest
from httpx import ASGITransport, AsyncClient

from chatroom_server.app import create_app
from chatroom_server.config import Config

pytestmark = pytest.mark.asyncio

ROOT = "root-token"
OWNER = {"X-Session-Key": "human-1"}


async def _client(tmp_path, name):
    cfg = Config(db_path=str(tmp_path / f"{name}.db"), api_token=ROOT)
    app = create_app(cfg)
    return app, AsyncClient(transport=ASGITransport(app=app),
                            base_url="http://test",
                            headers={"Authorization": f"Bearer {ROOT}"})


async def test_a_purged_room_still_counts_as_history(tmp_path):
    app, client = await _client(tmp_path, "gate-purged")
    async with app.router.lifespan_context(app), client:
        rid = (await client.post("/api/rooms", json={
            "name": "工作房", "session_key": "human-1"})).json()["id"]
        pid = (await client.post(f"/api/rooms/{rid}/join", json={
            "kind": "human", "role": "human", "session_key": "human-1",
            "preferred_name": "Bernie"})).json()["participant_id"]
        me = {**OWNER, "X-Participant-Id": pid}
        bid = (await client.post("/api/boards", headers=OWNER,
                                 json={"name": "板"})).json()["id"]
        r = await client.post(f"/api/boards/{bid}/rooms/{rid}", headers=OWNER)
        assert r.status_code == 200, r.text

        # 封存 → 硬刪（_purge_room）
        r = await client.post(f"/api/rooms/{rid}/archive", headers=me)
        assert r.status_code == 200, r.text
        r = await client.delete(f"/api/rooms/{rid}", headers=me)
        assert r.status_code == 200, r.text
        gone = await (await app.state.db.execute(
            "SELECT 1 FROM room WHERE id=?", (rid,))).fetchone()
        assert gone is None
        hist = await (await app.state.db.execute(
            "SELECT COUNT(*) AS n FROM board_room WHERE board_id=?",
            (bid,))).fetchone()
        assert hist["n"] == 1  # 前提：歷史列確實還在

        d = (await client.get(f"/api/boards/{bid}", headers=OWNER)).json()
        assert d["outcome_eligible"] is True, d["outcome_block_reason"]
        assert d["outcome_block_reason"] == ""

        r = await client.post(f"/api/boards/{bid}/outcome", headers=OWNER,
                              json={"outcome": "completed"})
        assert r.status_code == 200, r.text
        assert r.json()["outcome"] == "completed"
