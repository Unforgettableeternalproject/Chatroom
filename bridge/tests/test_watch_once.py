"""watch.py --once：等到第一批事件就印出並結束，游標印出後才前進。

互動介面的 Gemini 把它當背景任務跑，行程 exit 才會喚醒 agent；所以
「印出前不得前進游標、跨行程持久化、逾時要有標記」都是契約。
"""

import json

import httpx
import pytest

from chatroom_mcp import watch
from chatroom_mcp.hub import HubClient

ROOM = "room-1"
ME = {ROOM: {"participant_id": "me", "display_name": "Novia", "last_seq": 0}}


def _msg(seq, text, mentions=None, kind="chat", **extra):
    return {"seq": seq, "kind": kind, "sender_id": "p9", "sender_name": "Bernie",
            "content": text, "mentions": mentions or [], **extra}


class Hub:
    def __init__(self):
        self.messages = []
        self.assignments = []
        self.notices = []
        self.polls = 0
        self.on_poll = None  # 每次房間輪詢前呼叫，可用來「等待中才來事件」

    def updates(self, request):
        self.polls += 1
        if self.on_poll:
            self.on_poll(self.polls)
        after = int(request.url.params.get("after_seq", 0))
        msgs = [m for m in self.messages if m["seq"] > after]
        return httpx.Response(200, json={
            "messages": msgs, "last_seq": max([after] + [m["seq"] for m in msgs])})


def _boot(fake_hub, hub, tmp_path, monkeypatch, *extra, room=True):
    state_path = tmp_path / "watch-state.json"
    if not state_path.exists():
        state_path.write_text(json.dumps({"version": 1, "rooms": ME}),
                              encoding="utf-8")
    monkeypatch.setenv("CHATROOM_STATE_PATH", str(state_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.setenv("HOME", str(tmp_path))
    fake_hub.on("GET", f"/api/rooms/{ROOM}/updates", hub.updates)
    fake_hub.on("GET", "/api/assignments",
                lambda r: httpx.Response(200, json={"assignments": hub.assignments}))
    fake_hub.on("GET", "/api/board/notices",
                lambda r: httpx.Response(200, json={"notices": hub.notices}))
    argv = ["--once", "--idle-interval", "0.05", "--poll-timeout", "0.05", *extra]
    if room:
        argv += ["--room", ROOM]
    w = watch.Watcher(watch.build_parser().parse_args(argv))
    w.hub = HubClient(base_url="http://hub.test", token="",
                      transport=fake_hub.transport)
    return w


def _events(capsys):
    return [json.loads(x) for x in capsys.readouterr().out.splitlines() if x]


def test_pending_event_exits_immediately(fake_hub, tmp_path, monkeypatch, capsys):
    hub = Hub()
    hub.messages = [_msg(10, "@Novia 先看這個", ["Novia"]),
                    _msg(11, "@Novia 還有這個", ["Novia"])]
    w = _boot(fake_hub, hub, tmp_path, monkeypatch)
    assert w._loop_once() == 0
    evs = _events(capsys)
    assert [e["seq"] for e in evs] == [10, 11]  # 同批多筆一次印出
    assert hub.polls == 1
    assert watch._read_watch_cursor(w.session_key, ROOM) == 11


def test_event_arriving_while_waiting(fake_hub, tmp_path, monkeypatch, capsys):
    hub = Hub()
    hub.on_poll = lambda n: (hub.messages.append(_msg(5, "@Novia 來了", ["Novia"]))
                             if n == 3 else None)
    w = _boot(fake_hub, hub, tmp_path, monkeypatch)
    assert w._loop_once() == 0
    assert [e["seq"] for e in _events(capsys)] == [5]
    assert hub.polls == 3


def test_cursor_persists_across_runs_no_gap_no_dup(fake_hub, tmp_path, monkeypatch, capsys):
    hub = Hub()
    hub.messages = [_msg(10, "@Novia 一", ["Novia"])]
    w1 = _boot(fake_hub, hub, tmp_path, monkeypatch)
    w1._loop_once()
    assert [e["seq"] for e in _events(capsys)] == [10]

    # agent 處理期間來了新事件（含進出），之後重掛
    hub.messages += [
        _msg(11, "Bob 加入了房間", kind="system", system_event="join",
             sender_id=None, sender_name="Bob"),
        _msg(12, "@Novia 二", ["Novia"]),
    ]
    w2 = _boot(fake_hub, hub, tmp_path, monkeypatch)
    w2._loop_once()
    evs = _events(capsys)
    assert [(e["event"], e["seq"]) for e in evs] == [
        ("member_joined", 11), ("message", 12)]

    # 第三次：沒有新事件 → 不重推，靠 timeout 結束
    w3 = _boot(fake_hub, hub, tmp_path, monkeypatch, "--timeout", "0.2")
    w3._loop_once()
    assert _events(capsys) == [{"event": "timeout"}]


def test_cursor_not_advanced_if_print_fails(fake_hub, tmp_path, monkeypatch, capsys):
    hub = Hub()
    hub.messages = [_msg(10, "@Novia 一", ["Novia"])]
    w = _boot(fake_hub, hub, tmp_path, monkeypatch)

    def boom(_ev):
        raise OSError("stdout 斷了")

    monkeypatch.setattr(watch, "_emit", boom)
    with pytest.raises(OSError):
        w._loop_once()
    assert watch._read_watch_cursor(w.session_key, ROOM) == 0


def test_timeout_without_events(fake_hub, tmp_path, monkeypatch, capsys):
    hub = Hub()
    w = _boot(fake_hub, hub, tmp_path, monkeypatch, "--timeout", "0.2")
    assert w._loop_once() == 0
    assert _events(capsys) == [{"event": "timeout"}]


def test_timeout_still_persists_scanned_cursor(fake_hub, tmp_path, monkeypatch, capsys):
    hub = Hub()
    hub.messages = [_msg(7, "閒聊", [])]  # 沒點名：不發事件，但已掃過
    w = _boot(fake_hub, hub, tmp_path, monkeypatch, "--timeout", "0.2")
    w._loop_once()
    assert _events(capsys) == [{"event": "timeout"}]
    assert watch._read_watch_cursor(w.session_key, ROOM) == 7


def test_assignment_event_and_not_repeated_on_remount(fake_hub, tmp_path, monkeypatch, capsys):
    hub = Hub()
    hub.assignments = [{"id": "a1", "room_id": ROOM, "room_name": "R", "note": "去做"}]
    w1 = _boot(fake_hub, hub, tmp_path, monkeypatch, room=False)
    assert w1._loop_once() == 0
    assert [e["event"] for e in _events(capsys)] == ["assignment"]

    # agent 還沒 resolve，Hub 仍回同一筆：重掛不得再推
    w2 = _boot(fake_hub, hub, tmp_path, monkeypatch, "--timeout", "0.2", room=False)
    w2._loop_once()
    assert _events(capsys) == [{"event": "timeout"}]


def test_task_notice_between_runs_is_not_lost(fake_hub, tmp_path, monkeypatch, capsys):
    hub = Hub()
    w1 = _boot(fake_hub, hub, tmp_path, monkeypatch, "--timeout", "0.2", room=False)
    w1._loop_once()  # 基準：此刻既有的不推
    assert _events(capsys) == [{"event": "timeout"}]

    hub.notices = [{"id": "n1", "event_type": "task_notice", "updated_at": "2026-12-11T10:00:00",
                    "task_id": "t1", "item_title": "任務", "actor_name": "Bernie",
                    "text": "看一下"}]
    w2 = _boot(fake_hub, hub, tmp_path, monkeypatch, room=False)
    w2._loop_once()
    assert [e["event"] for e in _events(capsys)] == ["task_notice"]


def test_once_disables_queue_injection(fake_hub, tmp_path, monkeypatch):
    monkeypatch.setenv("CHATROOM_GEMINI_CONVERSATION", "conv-1")
    hub = Hub()
    w = _boot(fake_hub, hub, tmp_path, monkeypatch,
              "--codex-thread", "t1", "--gemini-queue",
              "--gemini-conversation", "conv-2")
    assert w.codex_argv is None
    assert w.gemini_argv is None
    assert w.gemini_conversation == ""
