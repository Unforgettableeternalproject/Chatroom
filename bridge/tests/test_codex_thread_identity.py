"""Codex 底下以 tool call 的 ``_meta`` thread id 當 session 身分。

Codex 拉起的 MCP 子進程環境沒有 ``CODEX_THREAD_ID``（只注入 shell 工具），
thread id 只出現在每次 ``tools/call`` 請求的 ``params._meta``。這裡走
in-memory ``Client``，讓 ``_meta`` 經過框架真正的請求路徑到達 bridge。

Hub 側以裸 thread UUID 比對（App 報到、指派 canonical key 皆同），
所以對外的 session_key 不得加 ``codex-`` 前綴。
"""

import json

import pytest
from mcp.client import Client

from chatroom_mcp import identity, server as srv

ROOM = "room-1"
THREAD = "019d0000-0000-7000-8000-00000000aaaa"
OTHER = "019d0000-0000-7000-8000-00000000bbbb"


@pytest.fixture(autouse=True)
def _codex_env(monkeypatch, fake_hub):
    monkeypatch.delenv("CHATROOM_SESSION_KEY", raising=False)
    monkeypatch.setattr(srv, "AGENT_KIND", "codex")
    monkeypatch.setattr(srv, "_codex_thread_key", None, raising=False)
    fake_hub.json(
        "POST",
        f"/api/rooms/{ROOM}/join",
        {"participant_id": "pid-1", "display_name": "Codex", "rejoined": False},
    )


async def _join(meta):
    async with Client(srv.mcp) as client:
        result = await client.call_tool("chatroom_join", {"room_id": ROOM}, meta=meta)
    assert not result.is_error, result
    return result


def _sent_key(fake_hub) -> str:
    return json.loads(fake_hub.calls[-1].content)["session_key"]


async def test_thread_id_from_meta_is_used_bare(fake_hub):
    await _join({"threadId": THREAD})
    assert _sent_key(fake_hub) == THREAD


async def test_thread_id_from_turn_metadata_fallback(fake_hub):
    await _join({"x-codex-turn-metadata": {"thread_id": THREAD}})
    assert _sent_key(fake_hub) == THREAD


async def test_thread_id_beats_turn_metadata(fake_hub):
    await _join({"threadId": THREAD, "x-codex-turn-metadata": {"thread_id": OTHER}})
    assert _sent_key(fake_hub) == THREAD


async def test_explicit_session_key_not_overridden(fake_hub, monkeypatch):
    monkeypatch.setenv("CHATROOM_SESSION_KEY", "codex-main")
    monkeypatch.setattr(srv, "_current_session_key", lambda: "codex-main")
    await _join({"threadId": THREAD})
    assert _sent_key(fake_hub) == "codex-main"


async def test_state_canonical_key_not_overridden(fake_hub):
    srv.state().set_identity(ROOM, "pid-0", "Codex", "canonical-from-hub")
    await _join({"threadId": THREAD})
    assert _sent_key(fake_hub) == "canonical-from-hub"


async def test_claude_kind_ignores_meta(fake_hub, monkeypatch):
    monkeypatch.setattr(srv, "AGENT_KIND", "claude")
    await _join({"threadId": THREAD, "x-codex-turn-metadata": {"thread_id": THREAD}})
    assert _sent_key(fake_hub) == srv._current_session_key()
    assert _sent_key(fake_hub) != THREAD


@pytest.mark.parametrize(
    "meta",
    [
        {"threadId": "not-a-uuid"},
        {"threadId": "codex-" + THREAD},
        {"threadId": 123},
        {"x-codex-turn-metadata": {"thread_id": "../../etc"}},
        {"x-codex-turn-metadata": "oops"},
        {},
    ],
)
async def test_non_uuid_thread_id_rejected(fake_hub, meta):
    await _join(meta)
    assert _sent_key(fake_hub) == srv._current_session_key()


async def test_identity_frozen_after_first_thread_id(fake_hub, capsys):
    """用不寫 state 的工具呼叫，才分得出「固定」與「join 寫進 state」。"""
    fake_hub.json("GET", "/api/rooms", {"rooms": []})
    fake_hub.json("GET", "/api/assignments", {"assignments": []})
    async with Client(srv.mcp) as client:
        await client.call_tool("chatroom_list_rooms", {}, meta={"threadId": THREAD})
        await client.call_tool("chatroom_list_rooms", {}, meta={"threadId": OTHER})
    assert srv._my_session_key() == THREAD
    assert fake_hub.calls[-1].url.params["session_key"] == THREAD
    assert OTHER in capsys.readouterr().err


def _fresh_state(monkeypatch, tmp_path):
    """讓 state() 走「依 key 定位」那條路（conftest 預設用 CHATROOM_STATE_PATH）。"""
    monkeypatch.delenv("CHATROOM_STATE_PATH", raising=False)
    monkeypatch.setattr(identity.Path, "home", lambda: tmp_path)
    monkeypatch.setattr(srv, "_state", None)


async def test_state_file_located_by_thread_id(fake_hub, monkeypatch, tmp_path):
    _fresh_state(monkeypatch, tmp_path)
    await _join({"threadId": THREAD})
    assert srv.state().path == identity.state_path(THREAD)
    assert srv.state().session_key(ROOM) == THREAD


async def test_old_randomly_named_state_still_found(fake_hub, monkeypatch, tmp_path):
    """以隨機 key 命名、內容自報 canonical key 的舊檔不得失聯。"""
    _fresh_state(monkeypatch, tmp_path)
    old = identity.state_path("codex-abcdef123456")
    old.parent.mkdir(parents=True)
    old.write_text(json.dumps({"session_key": THREAD, "rooms": {}}), encoding="utf-8")
    await _join({"threadId": THREAD})
    assert srv.state().path == old
