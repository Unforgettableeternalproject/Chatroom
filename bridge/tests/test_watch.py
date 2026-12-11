"""watch.py（常駐通知 watcher）單元測試。

Watcher 直接注入 FakeHub 的 HubClient；事件輸出用 capsys 收——
一行一個 JSON 是它與 Monitor 的契約，格式壞掉通知就啞了。
"""

import json

import pytest

from chatroom_mcp import watch
from chatroom_mcp.hub import HubClient

from conftest import FakeHub

ROOM = "room-1"


def make_watcher(fake_hub, tmp_path, monkeypatch, *argv, state=None):
    """建好 Watcher：假 Hub、state 檔導到 tmp，游標/身分可預先塞。"""
    state_path = tmp_path / "watch-state.json"
    if state is not None:
        state_path.write_text(
            json.dumps({"version": 1, "rooms": state}), encoding="utf-8"
        )
    monkeypatch.setenv("CHATROOM_STATE_PATH", str(state_path))
    # 家目錄也要導開：_state_candidates 會掃 ~/.chatroom，不隔離的話測試會
    # 讀到**這台機器上真實的** state 檔，結果隨開發者的機器狀態而變
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.setenv("HOME", str(tmp_path))
    args = watch.build_parser().parse_args(list(argv))
    w = watch.Watcher(args)
    w.hub = HubClient(base_url="http://hub.test", token="", transport=fake_hub.transport)
    return w


def events_from(capsys) -> list[dict]:
    return [json.loads(line) for line in capsys.readouterr().out.splitlines() if line]


def test_emits_message_events_and_advances_cursor(fake_hub, tmp_path, monkeypatch, capsys):
    w = make_watcher(fake_hub, tmp_path, monkeypatch, "--room", ROOM, "--all-messages")
    fake_hub.json(
        "GET", f"/api/rooms/{ROOM}/updates",
        {"messages": [
            {"seq": 5, "kind": "chat", "sender_id": "p9", "sender_name": "Bernie",
             "content": "哈囉  諾薇亞", "mentions": [], "pinned": False, "deleted": False},
        ], "you_were_mentioned": False, "last_seq": 5},
    )
    w.poll_room()
    ev = events_from(capsys)
    assert len(ev) == 1
    assert ev[0]["event"] == "message"
    assert ev[0]["sender"] == "Bernie"
    assert ev[0]["preview"] == "哈囉 諾薇亞"  # 空白收斂成單一空格
    assert w.after_seq == 5  # 游標推進（僅進程內，不寫回 bridge state）


def test_skips_own_and_system_messages(fake_hub, tmp_path, monkeypatch, capsys):
    """自己發的與 system 訊息不喚醒 agent——每個事件都是一次打擾。"""
    w = make_watcher(
        fake_hub, tmp_path, monkeypatch, "--room", ROOM, "--all-messages",
        state={ROOM: {"participant_id": "me", "display_name": "Novia", "last_seq": 0}},
    )
    fake_hub.json(
        "GET", f"/api/rooms/{ROOM}/updates",
        {"messages": [
            {"seq": 1, "kind": "system", "sender_id": None, "sender_name": None,
             "content": "Bernie 加入了聊天室", "mentions": []},
            {"seq": 2, "kind": "chat", "sender_id": "me", "sender_name": "Novia",
             "content": "我自己說的話", "mentions": []},
            {"seq": 3, "kind": "chat", "sender_id": "p9", "sender_name": "Bernie",
             "content": "這句才要通知", "mentions": []},
        ], "you_were_mentioned": False, "last_seq": 3},
    )
    w.poll_room()
    ev = events_from(capsys)
    assert [e["preview"] for e in ev] == ["這句才要通知"]
    assert w.after_seq == 3  # 被略過的訊息仍推進游標，不會下輪重看


def test_default_emits_only_mentions(fake_hub, tmp_path, monkeypatch, capsys):
    """預設只有被 @mention 的訊息喚醒；其餘留給 chatroom_read 自己撈。"""
    w = make_watcher(
        fake_hub, tmp_path, monkeypatch, "--room", ROOM,
        state={ROOM: {"participant_id": "me", "display_name": "Novia", "last_seq": 0}},
    )
    fake_hub.json(
        "GET", f"/api/rooms/{ROOM}/updates",
        {"messages": [
            {"seq": 1, "kind": "chat", "sender_id": "p9", "sender_name": "Bernie",
             "content": "閒聊", "mentions": []},
            {"seq": 2, "kind": "chat", "sender_id": "p9", "sender_name": "Bernie",
             "content": "@Novia 來一下", "mentions": ["Novia"]},
        ], "you_were_mentioned": True, "last_seq": 2},
    )
    w.poll_room()
    ev = events_from(capsys)
    assert len(ev) == 1
    assert ev[0]["mentioned"] is True
    assert ev[0]["seq"] == 2
    assert w.after_seq == 2  # 被過濾的訊息仍推進游標


def test_pin_update_does_not_wake(fake_hub, tmp_path, monkeypatch, capsys):
    """既有訊息的釘選/刪除變更（seq 落在游標之前）不發事件——
    即使那則舊訊息當初有 @mention 自己。釘選牆是主動撈的東西。"""
    w = make_watcher(
        fake_hub, tmp_path, monkeypatch, "--room", ROOM, "--all-messages",
        state={ROOM: {"participant_id": "me", "display_name": "Novia", "last_seq": 5}},
    )
    fake_hub.json(
        "GET", f"/api/rooms/{ROOM}/updates",
        {"messages": [
            # 舊訊息 seq=3 被釘選，領了 update_seq=6 重新入流
            {"seq": 3, "update_seq": 6, "kind": "chat", "sender_id": "p9",
             "sender_name": "Bernie", "content": "老訊息被釘選",
             "mentions": ["Novia"], "pinned": True},
            {"seq": 7, "kind": "chat", "sender_id": "p9", "sender_name": "Bernie",
             "content": "新訊息", "mentions": []},
        ], "you_were_mentioned": True, "last_seq": 7},
    )
    w.poll_room()
    ev = events_from(capsys)
    assert [e["preview"] for e in ev] == ["新訊息"]
    assert w.after_seq == 7


def test_identity_reloaded_after_late_join(fake_hub, tmp_path, monkeypatch, capsys):
    """watcher 先啟動、bridge 後 join：下一輪 poll 補讀 state 取得
    display_name，mention 過濾隨即生效（否則永遠收不到 tag）。"""
    state_path = tmp_path / "watch-state.json"
    monkeypatch.setenv("CHATROOM_STATE_PATH", str(state_path))
    args = watch.build_parser().parse_args(["--room", ROOM])
    w = watch.Watcher(args)
    w.hub = HubClient(base_url="http://hub.test", token="",
                      transport=fake_hub.transport)
    assert w.display_name is None
    # bridge 事後 join，寫入 state
    state_path.write_text(
        json.dumps({"version": 1, "rooms": {
            ROOM: {"participant_id": "me", "display_name": "Novia", "last_seq": 0}
        }}),
        encoding="utf-8",
    )
    fake_hub.json(
        "GET", f"/api/rooms/{ROOM}/updates",
        {"messages": [
            {"seq": 1, "kind": "chat", "sender_id": "p9", "sender_name": "Bernie",
             "content": "@Novia 在嗎", "mentions": ["Novia"]},
        ], "you_were_mentioned": True, "last_seq": 1},
    )
    w.poll_room()
    ev = events_from(capsys)
    assert len(ev) == 1
    assert ev[0]["mentioned"] is True


def test_cursor_starts_from_bridge_state(fake_hub, tmp_path, monkeypatch):
    """起始游標沿用 bridge 已讀位置——agent 讀過的不需要再被通知一次。"""
    w = make_watcher(
        fake_hub, tmp_path, monkeypatch, "--room", ROOM,
        state={ROOM: {"participant_id": "me", "display_name": "Novia", "last_seq": 42}},
    )
    assert w.after_seq == 42
    assert w.participant_id == "me"


def test_assignment_events_dedupe(fake_hub, tmp_path, monkeypatch, capsys):
    w = make_watcher(fake_hub, tmp_path, monkeypatch)
    fake_hub.json(
        "GET", "/api/assignments",
        {"assignments": [{"id": "a1", "room_id": ROOM, "room_name": "設計討論",
                          "note": "來看架構"}]},
    )
    w.poll_assignments()
    w.poll_assignments()  # 同一筆指派只通知一次
    ev = events_from(capsys)
    assert len(ev) == 1
    assert ev[0]["event"] == "assignment"
    assert ev[0]["room_name"] == "設計討論"


def test_run_ends_cleanly_when_room_gone(fake_hub, tmp_path, monkeypatch, capsys):
    """房間不存在＝監看標的消失：發 watch_ended 後以 0 退出，不無限重試。"""
    w = make_watcher(fake_hub, tmp_path, monkeypatch, "--room", ROOM, "--no-assignments")
    fake_hub.error("GET", f"/api/rooms/{ROOM}/updates", 404,
                   {"code": "room_not_found", "message": "找不到這個聊天室"})
    assert w.run() == 0
    ev = events_from(capsys)
    assert ev[-1]["event"] == "watch_ended"


def test_max_events_stops_process(fake_hub, tmp_path, monkeypatch, capsys):
    """--max-events 1 = Codex 的同步等待模式：收到第一個事件就返回。"""
    w = make_watcher(fake_hub, tmp_path, monkeypatch, "--room", ROOM,
                     "--no-assignments", "--max-events", "1", "--all-messages")
    fake_hub.json(
        "GET", f"/api/rooms/{ROOM}/updates",
        {"messages": [{"seq": 1, "kind": "chat", "sender_id": "p9",
                       "sender_name": "Bernie", "content": "hi", "mentions": []}],
         "you_were_mentioned": False, "last_seq": 1},
    )
    assert w.run() == 0
    ev = events_from(capsys)
    assert [e["event"] for e in ev] == ["message", "watch_ended"]


def test_codex_dispatch_queues_event_without_shell(fake_hub, tmp_path, monkeypatch, capsys):
    """--codex-thread：事件以 argv 直接傳給 codex queue，不經 shell（注入面）。"""
    monkeypatch.setattr(watch, "_resolve_codex_argv", lambda: ["codex-bin"])
    calls = []

    class Done:
        returncode = 0
        stdout = "Queued message x"
        stderr = ""

    monkeypatch.setattr(watch.subprocess, "run",
                        lambda argv, **kw: calls.append(argv) or Done())
    w = make_watcher(fake_hub, tmp_path, monkeypatch, "--room", ROOM,
                     "--codex-thread", "thread-uuid", "--all-messages")
    fake_hub.json(
        "GET", f"/api/rooms/{ROOM}/updates",
        {"messages": [{"seq": 1, "kind": "chat", "sender_id": "p9",
                       "sender_name": "Bernie", "content": 'a"b & c', "mentions": []}],
         "you_were_mentioned": False, "last_seq": 1},
    )
    w.poll_room()
    assert len(calls) == 1
    argv = calls[0]
    assert argv[:2] == ["codex-bin", "queue"]
    assert argv[argv.index("--thread") + 1] == "thread-uuid"
    message = argv[argv.index("--message") + 1]
    assert message.startswith("[chatroom 通知] ")
    assert json.loads(message.removeprefix("[chatroom 通知] "))["preview"] == 'a"b & c'


def test_codex_dispatch_sends_even_when_writer_lock_exists(
    fake_hub, tmp_path, monkeypatch, capsys
):
    """writer lock 是 Codex 進程存活的標記（整個 session 都在），不是 turn 忙碌
    訊號：lock 存在時仍要立即 queue，不能因此一直累積。"""
    codex_home = tmp_path / "codex-home"
    locks = codex_home / "thread-writer-locks"
    locks.mkdir(parents=True)
    (locks / "thread-uuid.lock").write_text("", encoding="utf-8")
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    monkeypatch.setattr(watch, "_resolve_codex_argv", lambda: ["codex-bin"])
    calls = []

    class Done:
        returncode = 0
        stdout = "Queued message x"
        stderr = ""

    monkeypatch.setattr(watch.subprocess, "run",
                        lambda argv, **kw: calls.append(argv) or Done())
    w = make_watcher(fake_hub, tmp_path, monkeypatch, "--room", ROOM,
                     "--codex-thread", "thread-uuid", "--all-messages")
    w.dispatch_codex({"event": "message", "preview": "hi"})
    assert len(calls) == 1
    assert calls[0][:2] == ["codex-bin", "queue"]
    assert w._codex_pending == []


def test_codex_dispatch_failure_does_not_kill_watcher(fake_hub, tmp_path, monkeypatch, capsys):
    """queue 失敗（Codex 沒開等）只記 stderr，事件照樣輸出、watcher 續命。"""
    monkeypatch.setattr(watch, "_resolve_codex_argv", lambda: ["codex-bin"])
    monkeypatch.setattr(watch.subprocess, "run",
                        lambda argv, **kw: (_ for _ in ()).throw(OSError("gone")))
    w = make_watcher(fake_hub, tmp_path, monkeypatch, "--room", ROOM,
                     "--codex-thread", "thread-uuid", "--all-messages")
    fake_hub.json(
        "GET", f"/api/rooms/{ROOM}/updates",
        {"messages": [{"seq": 1, "kind": "chat", "sender_id": "p9",
                       "sender_name": "Bernie", "content": "hi", "mentions": []}],
         "you_were_mentioned": False, "last_seq": 1},
    )
    w.poll_room()
    assert len(events_from(capsys)) == 1  # stdout 事件流不受影響


def test_watcher_never_writes_bridge_state(fake_hub, tmp_path, monkeypatch, capsys):
    """watcher 是唯讀觀察者：state 檔推進游標是 chatroom_read 的職責。"""
    state_before = {ROOM: {"participant_id": "me", "display_name": "Novia", "last_seq": 1}}
    w = make_watcher(fake_hub, tmp_path, monkeypatch, "--room", ROOM,
                     "--all-messages", state=state_before)
    fake_hub.json(
        "GET", f"/api/rooms/{ROOM}/updates",
        {"messages": [{"seq": 9, "kind": "chat", "sender_id": "p9",
                       "sender_name": "Bernie", "content": "x", "mentions": []}],
         "you_were_mentioned": False, "last_seq": 9},
    )
    w.poll_room()
    on_disk = json.loads((tmp_path / "watch-state.json").read_text(encoding="utf-8"))
    assert on_disk["rooms"][ROOM]["last_seq"] == 1  # 檔案原封不動


# ---------- 指派模式的自檢 ----------
#
# 2026-08-30（測試端）：`_sibling_states` 的分裂警告只掛在 --room 迴圈上，
# 而指派正是分裂的第一個受害者——bridge 用一把 key、watcher 用另一把，
# 指派送到 bridge 那把上，watcher 永遠不會醒，全程沒有任何警示。


def _foreign_state(tmp_path, key: str) -> None:
    """在同一個資料夾放一份別把 key 的 state 檔。"""
    (tmp_path / f"state-{key}.json").write_text(
        json.dumps({"version": 1, "session_key": key,
                    "rooms": {ROOM: {"participant_id": "p-other"}}}),
        encoding="utf-8",
    )


def test_assignment_only_mode_hints_when_other_keys_exist(
    fake_hub, tmp_path, monkeypatch, capsys
):
    w = make_watcher(fake_hub, tmp_path, monkeypatch, "--kind", "claude")
    _foreign_state(tmp_path, "claude-somebody-else")
    w.preflight()
    out = capsys.readouterr().err  # 日誌走 stderr，stdout 只能有事件 JSON
    assert "your_session_key" in out, "要講出怎麼比對兩把 key"
    # 措辭必須說明多開是正常的——喊成分裂會讓真正的警告變雜訊
    assert "正常" in out
    assert "⚠️" not in out, "這是提示不是警告"


def test_assignment_only_mode_is_quiet_when_alone(
    fake_hub, tmp_path, monkeypatch, capsys
):
    """只有自己一把 key 時不要出聲——沒有東西可疑。"""
    w = make_watcher(fake_hub, tmp_path, monkeypatch, "--kind", "claude")
    w.preflight()
    assert capsys.readouterr().err.strip() == ""


def test_watcher_leaves_when_the_room_is_deleted(
    fake_hub, tmp_path, monkeypatch, capsys
):
    """房間被永久刪除時 watcher 要自己結束，而不是無限重試。

    這是 403 那條保命契約的鏡像（2026-08-30 測試端提出）：房不在了，重試
    只會生出一隻永遠打 Hub 的殭屍。而它與封存的處置不同——封存房還讀得到
    歷史、人可以解封；被刪的房不會回來。
    """
    w = make_watcher(fake_hub, tmp_path, monkeypatch, "--room", ROOM,
                     "--kind", "claude", state={ROOM: {"participant_id": "p1"}})
    fake_hub.json(
        "GET", f"/api/rooms/{ROOM}/updates",
        {"messages": [], "you_were_mentioned": False, "last_seq": 0,
         "room_status": "deleted"},
    )
    w.poll_room()
    events = events_from(capsys)
    departures = [e for e in events if e.get("event") == "departure"]
    assert departures, "房間消失要發 departure 事件，不然沒有人知道它為什麼停了"
    assert departures[-1]["reason"] == "deleted"
    assert "刪除" in departures[-1]["message"]


def test_system_message_that_mentions_me_wakes_me_up(
    fake_hub, tmp_path, monkeypatch, capsys
):
    """點名到我的系統訊息要喚醒我——問答收據與釘選通知都是這種。

    2026-08-30 實際發生：`chatroom_ask_human` 逾時後我放棄等待，人回答了，
    Hub 照設計發出 mention 我的收據（kind=system），而 watcher 在
    `include_system` 關閉時把所有系統訊息一律跳過——mention 判斷寫在那個
    continue 之後，永遠走不到。於是「放棄等待之後才被回答」這個收據唯一
    要服務的情境，剛好就是它失效的情境。
    """
    w = make_watcher(fake_hub, tmp_path, monkeypatch, "--room", ROOM,
                     state={ROOM: {"participant_id": "p1",
                                   "display_name": "開發Novia"}})
    fake_hub.json(
        "GET", f"/api/rooms/{ROOM}/updates",
        {"messages": [
            {"seq": 7, "kind": "system", "system_event": "question_answered",
             "sender_id": None, "sender_name": None,
             "content": "開發Novia 的提問「…」—— Bernie 回答：好",
             "mentions": ["開發Novia"], "pinned": False, "deleted": False},
        ], "you_were_mentioned": True, "last_seq": 7},
    )
    w.poll_room()
    ev = [e for e in events_from(capsys) if e.get("event") == "message"]
    assert ev, "收據 mention 了我卻沒有喚醒——那個 mention 就白加了"
    assert ev[0]["mentioned"] is True


def test_system_message_without_a_mention_still_stays_quiet(
    fake_hub, tmp_path, monkeypatch, capsys
):
    """沒點名的系統訊息照舊不吵人——放行的是 mention，不是所有 system。"""
    w = make_watcher(fake_hub, tmp_path, monkeypatch, "--room", ROOM,
                     state={ROOM: {"participant_id": "p1",
                                   "display_name": "開發Novia"}})
    fake_hub.json(
        "GET", f"/api/rooms/{ROOM}/updates",
        {"messages": [
            {"seq": 8, "kind": "system", "system_event": "visibility",
             "sender_id": None, "sender_name": None,
             "content": "這個對話已鎖定為私人",
             "mentions": [], "pinned": False, "deleted": False},
        ], "you_were_mentioned": False, "last_seq": 8},
    )
    w.poll_room()
    assert [e for e in events_from(capsys) if e.get("event") == "message"] == []


def test_deleted_room_is_not_rejoinable(fake_hub, tmp_path, monkeypatch, capsys):
    """被刪的房回不去了。漏登記的話會拿到 rejoinable: true——又一條死路。"""
    w = make_watcher(fake_hub, tmp_path, monkeypatch, "--room", ROOM,
                     "--kind", "claude", state={ROOM: {"participant_id": "p1"}})
    fake_hub.json(
        "GET", f"/api/rooms/{ROOM}/updates",
        {"messages": [], "you_were_mentioned": False, "last_seq": 0,
         "room_status": "deleted"},
    )
    w.poll_room()
    dep = [e for e in events_from(capsys) if e.get("event") == "departure"][-1]
    assert dep["reason"] == "deleted"
    assert dep["rejoinable"] is False


def test_every_departure_reason_is_registered_as_rejoinable_or_not():
    """新增離場理由時別忘了登記——漏掉會靜靜地拿到預設值 True。"""
    from chatroom_mcp.watch import DEPARTURE_EVENTS, REJOINABLE
    for reason in DEPARTURE_EVENTS.values():
        assert reason in REJOINABLE or reason == "idle_removed", (
            f"離場理由 {reason} 沒有登記在 REJOINABLE 裡"
        )
    for reason in ("archived", "deleted", "kicked"):
        assert reason in REJOINABLE


def test_task_request_events_from_the_same_poll(fake_hub, tmp_path, monkeypatch,
                                                capsys):
    """N-4：指派請求走**既有那條輪詢**，不另開一條迴圈。

    多一條輪詢就多一個會漏、會失步、會忘了關的地方——而 watcher 每隔幾秒
    本來就在打 `/api/assignments`（那也是 session 名錄的心跳）。
    """
    w = make_watcher(fake_hub, tmp_path, monkeypatch)
    fake_hub.json(
        "GET", "/api/assignments",
        {"assignments": [],
         "task_requests": [{"id": "q1", "task_id": "t1", "room_id": ROOM,
                            "task_title": "接手這張", "requester_name": "諾薇亞",
                            "note": "你比較熟", "status": "pending"}]},
    )
    w.poll_assignments()
    w.poll_assignments()   # 同一筆只叫醒一次
    ev = events_from(capsys)
    assert len(ev) == 1, "同一筆請求通知了兩次"
    assert ev[0]["event"] == "task_request"
    assert ev[0]["request_id"] == "q1"
    assert ev[0]["task_title"] == "接手這張"
    assert ev[0]["requester_name"] == "諾薇亞"


def test_a_hub_without_task_requests_still_works(fake_hub, tmp_path, monkeypatch,
                                                 capsys):
    """舊 Hub 不回這個鍵——watcher 不能因此炸掉。

    ⚠️ bridge 與 Hub **不是一起升級的**：kit 裝在別人的機器上，那台的
    watcher 可能比 Hub 新，也可能比它舊。少一個鍵就 KeyError 的話，整條
    通知鏈會在升級的空窗期靜靜停掉，而 agent 只會覺得「今天很安靜」。
    """
    w = make_watcher(fake_hub, tmp_path, monkeypatch)
    fake_hub.json("GET", "/api/assignments", {"assignments": []})
    w.poll_assignments()
    assert events_from(capsys) == []


def test_the_requester_gets_told_the_answer(fake_hub, tmp_path, monkeypatch,
                                            capsys):
    """發起者收得到「對方答了」——那是他最需要知道的事。

    server 那側回過就標記，所以 watcher 這裡**不必自己去重**；但仍然照做，
    因為同一輪迴圈裡重試（網路抖動重打一次）不該通知兩次。
    """
    w = make_watcher(fake_hub, tmp_path, monkeypatch)
    fake_hub.json(
        "GET", "/api/assignments",
        {"assignments": [], "task_requests": [],
         "task_request_answers": [{"id": "q9", "task_id": "t9",
                                   "task_title": "那張卡", "room_id": ROOM,
                                   "target_name": "米勒", "status": "declined"}]},
    )
    w.poll_assignments()
    ev = events_from(capsys)
    assert len(ev) == 1
    assert ev[0]["event"] == "task_request_answered"
    assert ev[0]["status"] == "declined"
    assert ev[0]["target_name"] == "米勒"
    assert ev[0]["task_title"] == "那張卡"


# ---------- 人類表情通知（reaction） ----------

def _reaction_notice(nid, updated_at, emoji="\U0001F44D", count=1):
    return {"id": str(nid), "event_type": "reaction", "item_id": "m1",
            "message_id": "m1", "room_id": ROOM, "actor_name": "Bernie",
            "emoji": emoji, "item_title": "方案 A 做完了", "count": count,
            "updated_at": updated_at, "created_at": updated_at}


def test_reaction_notice_wakes_once_and_merged_update_wakes_again(
        fake_hub, tmp_path, monkeypatch, capsys):
    w = make_watcher(fake_hub, tmp_path, monkeypatch)
    old = "2000-01-01T00:00:00+00:00"
    new1 = "2999-01-01T00:00:00+00:00"
    new2 = "2999-01-01T00:05:00+00:00"
    # 第一次輪詢只建立基準（Hub 時間的 max），啟動時既有的不推；本機時鐘
    # 偏差因此無關
    fake_hub.json("GET", "/api/board/notices", {"notices": [
        _reaction_notice(1, old)]})
    w.poll_reactions()
    assert events_from(capsys) == []
    fake_hub.json("GET", "/api/board/notices", {"notices": [
        _reaction_notice(1, old),
        _reaction_notice(2, new1),
        {"id": "3", "event_type": "task_done", "updated_at": new1},  # 非表情
    ]})
    w.poll_reactions()
    w.poll_reactions()                        # 游標：同一筆不重複推
    ev = events_from(capsys)
    assert len(ev) == 1
    assert ev[0]["event"] == "reaction" and ev[0]["message_id"] == "m1"
    assert ev[0]["who"] == "Bernie" and ev[0]["emoji"] == "\U0001F44D"
    assert "方案 A" in ev[0]["preview"]
    # Hub 把連按合併成同一筆（id 不變、updated_at 前進）：要再叫醒一次
    fake_hub.json("GET", "/api/board/notices", {"notices": [
        _reaction_notice(2, new2, emoji="\U0001F440", count=2)]})
    w.poll_reactions()
    ev = events_from(capsys)
    assert len(ev) == 1 and ev[0]["count"] == 2


def test_reaction_events_also_go_to_codex_queue(
        fake_hub, tmp_path, monkeypatch, capsys):
    """emit 同一條路徑：Codex 的 queue 也收得到，不另外接線。"""
    w = make_watcher(fake_hub, tmp_path, monkeypatch)
    sent = []
    w.codex_argv = ["codex"]
    w.args.codex_thread = "t-1"
    monkeypatch.setattr(w, "dispatch_codex", lambda e: sent.append(e))
    w.reaction_since = ""   # 已建立過基準（沒有既有通知）
    fake_hub.json("GET", "/api/board/notices", {"notices": [
        _reaction_notice(1, "2999-01-01T00:00:00+00:00")]})
    w.poll_reactions()
    assert [e["event"] for e in sent] == ["reaction"]


def test_reaction_poll_failure_does_not_break_assignments(
        fake_hub, tmp_path, monkeypatch, capsys):
    w = make_watcher(fake_hub, tmp_path, monkeypatch)
    fake_hub.json("GET", "/api/assignments", {"assignments": [
        {"id": "a1", "room_id": ROOM, "room_name": "房", "note": "來"}]})
    # /api/board/notices 沒註冊 → 404
    w.poll_assignments()
    assert [e["event"] for e in events_from(capsys)] == ["assignment"]


def test_watch_accepts_gemini_kind():
    args = watch.build_parser().parse_args(["--kind", "gemini"])
    assert args.kind == "gemini"


# ---------- gemini（agy headless）----------

def _gemini_watcher(fake_hub, tmp_path, monkeypatch, *argv):
    monkeypatch.setattr(watch, "_resolve_agy_argv", lambda: ["agy"])
    return make_watcher(fake_hub, tmp_path, monkeypatch, "--kind", "gemini",
                        *argv)


class _Done:
    def __init__(self, out="", code=0, err=""):
        self.stdout, self.returncode, self.stderr = out, code, err


def test_gemini_runs_agy_and_reuses_conversation_id(
        fake_hub, tmp_path, monkeypatch, capsys):
    w = _gemini_watcher(fake_hub, tmp_path, monkeypatch, "--gemini-queue")
    calls = []

    def fake_run(argv, **kw):
        calls.append(argv)
        return _Done(json.dumps({"conversation_id": "conv-1"}))

    monkeypatch.setattr(watch.subprocess, "run", fake_run)
    w.run_gemini([{"event": "reaction", "emoji": "x"}])
    w.run_gemini([{"event": "assignment"}])
    assert calls[0][:2] == ["agy", "-p"] and "[chatroom 通知]" in calls[0][2]
    assert "--conversation" not in calls[0] and "--continue" not in calls[0]
    assert calls[1][calls[1].index("--conversation") + 1] == "conv-1"


def test_gemini_fixed_conversation_and_continue_fallback(
        fake_hub, tmp_path, monkeypatch, capsys):
    w = _gemini_watcher(fake_hub, tmp_path, monkeypatch,
                        "--gemini-conversation", "fixed-id")
    calls = []
    monkeypatch.setattr(watch.subprocess, "run",
                        lambda argv, **kw: calls.append(argv) or _Done("{}"))
    w.run_gemini([{"event": "x"}])
    assert calls[0][calls[0].index("--conversation") + 1] == "fixed-id"
    # 沒給 id 且取不到 conversation_id：不用 --continue（可能接到別的對話），
    # 改為停用並提示用 --gemini-conversation 固定
    w2 = _gemini_watcher(fake_hub, tmp_path, monkeypatch, "--gemini-queue")
    calls.clear()
    w2.run_gemini([{"event": "x"}])
    assert w2._gemini_disabled is True
    w2.dispatch_gemini({"event": "y"})
    assert len(calls) == 1 and "--continue" not in calls[0]
    assert w2._gemini_pending == []


def test_gemini_failure_requeues_and_emit_dispatches(
        fake_hub, tmp_path, monkeypatch, capsys):
    w = _gemini_watcher(fake_hub, tmp_path, monkeypatch, "--gemini-queue")
    monkeypatch.setattr(watch.subprocess, "run",
                        lambda argv, **kw: _Done("", 1, "boom"))
    ran = []
    monkeypatch.setattr(w, "kick_gemini", lambda: ran.append(1))
    w.emit({"event": "assignment"})
    assert ran and w._gemini_pending == [{"event": "assignment"}]
    # worker：失敗時事件放回、running 旗標放掉，下一輪可重試
    w._gemini_running = True
    w._gemini_worker()
    assert w._gemini_pending == [{"event": "assignment"}]
    assert w._gemini_running is False


def test_gemini_backoff_and_drop_after_repeated_failures(
        fake_hub, tmp_path, monkeypatch, capsys):
    w = _gemini_watcher(fake_hub, tmp_path, monkeypatch, "--gemini-queue",
                        "--gemini-conversation", "c1")
    monkeypatch.setattr(watch.subprocess, "run",
                        lambda argv, **kw: _Done("", 1, "boom"))
    w._gemini_pending = [{"event": "a"}]
    for n in range(1, watch._GEMINI_MAX_FAILURES):
        w._gemini_running = True
        w._gemini_worker()
        assert w._gemini_failures == n and w._gemini_pending == [{"event": "a"}]
        assert w._gemini_next_try > 0           # 退避中，kick 不會立刻重跑
        w._gemini_next_try = 0.0
    w._gemini_running = True
    w._gemini_worker()                           # 第 N 次：丟棄這批
    assert w._gemini_pending == [] and w._gemini_failures == 0


def test_gemini_retry_is_kicked_in_assignment_only_loop(
        fake_hub, tmp_path, monkeypatch):
    """僅指派模式（沒有 --room）沒有 assignment_loop 執行緒，主迴圈自己要補送。

    失敗而放回佇列的 agy 通知，過了退避期限後下一輪 _loop 必須重試，
    否則暫時性失敗會讓通知永久卡住。
    """
    w = _gemini_watcher(fake_hub, tmp_path, monkeypatch, "--gemini-queue")
    assert w.room_id is None
    monkeypatch.setattr(w, "poll_assignments", lambda: None)
    monkeypatch.setattr(w, "maybe_heartbeat", lambda: None)

    class _SyncThread:
        def __init__(self, target, **kw):
            self._target = target

        def start(self):
            self._target()

    monkeypatch.setattr(watch.threading, "Thread", _SyncThread)
    ran = []
    monkeypatch.setattr(w, "run_gemini",
                        lambda events: ran.append(list(events)) or True)
    # 上一輪失敗：事件在佇列裡，退避期限還沒到
    w._gemini_pending = [{"event": "assignment"}]
    w._gemini_next_try = watch.time.monotonic() + 3600
    sleeps = []

    def fake_sleep(_secs):
        sleeps.append(1)
        if len(sleeps) == 1:
            assert ran == []             # 退避中不忙等、不重送
            w._gemini_next_try = 0.0     # 模擬時間推進過了期限
        else:
            raise KeyboardInterrupt      # 結束 _loop

    monkeypatch.setattr(watch.time, "sleep", fake_sleep)
    assert w._loop() == 0
    assert ran == [[{"event": "assignment"}]]
    assert w._gemini_pending == []


def test_codex_pending_is_flushed_in_assignment_only_loop(
        fake_hub, tmp_path, monkeypatch):
    """僅指派模式沒有 assignment_loop 執行緒，主迴圈每輪要補送 Codex 佇列。"""
    w = make_watcher(fake_hub, tmp_path, monkeypatch, "--kind", "codex")
    assert w.room_id is None
    monkeypatch.setattr(w, "poll_assignments", lambda: None)
    monkeypatch.setattr(w, "maybe_heartbeat", lambda: None)
    flushed = []
    monkeypatch.setattr(w, "flush_codex_pending",
                        lambda: flushed.append(1))

    def fake_sleep(_secs):
        raise KeyboardInterrupt

    monkeypatch.setattr(watch.time, "sleep", fake_sleep)
    assert w._loop() == 0
    assert flushed == [1]


def test_gemini_pending_is_capped(fake_hub, tmp_path, monkeypatch):
    w = _gemini_watcher(fake_hub, tmp_path, monkeypatch, "--gemini-queue")
    monkeypatch.setattr(w, "kick_gemini", lambda: None)
    for i in range(watch._GEMINI_PENDING_MAX + 10):
        w.dispatch_gemini({"event": str(i)})
    assert len(w._gemini_pending) == watch._GEMINI_PENDING_MAX
    assert w._gemini_pending[-1]["event"] == str(watch._GEMINI_PENDING_MAX + 9)


def test_agy_cmd_shim_is_never_run_through_a_shell(monkeypatch, tmp_path):
    """Windows 的 .cmd shim：解得出 .exe 就直接用，解不出就拒絕啟動。"""
    shim = tmp_path / "agy.cmd"
    shim.write_text('@echo off\r\n"%~dp0\\bin\\agy-real.exe" %*\r\n',
                    encoding="utf-8")
    (tmp_path / "bin").mkdir()
    real = tmp_path / "bin" / "agy-real.exe"
    real.write_text("x")
    monkeypatch.setattr(watch.shutil, "which", lambda n: str(shim))
    monkeypatch.setattr(watch, "_IS_WINDOWS", True)
    assert watch._resolve_agy_argv() == [str(real)]
    shim.write_text("@echo off\r\nsomething-else %*\r\n", encoding="utf-8")
    with pytest.raises(SystemExit):
        watch._resolve_agy_argv()


def test_gemini_off_without_flag_and_codex_unchanged(
        fake_hub, tmp_path, monkeypatch, capsys):
    monkeypatch.delenv("CHATROOM_GEMINI_CONVERSATION", raising=False)
    w = make_watcher(fake_hub, tmp_path, monkeypatch, "--kind", "gemini")
    assert w.gemini_argv is None
    w.emit({"event": "x"})  # 只有 stdout
    assert [e["event"] for e in events_from(capsys)] == ["x"]


# ---------- 注入模式（codex／gemini）的 heartbeat ----------

def _room_detail(participants, idle=600):
    return {"room": {"id": ROOM}, "participants": participants,
            "server": {"idle_timeout_seconds": idle}}


def test_heartbeat_default_is_well_below_idle_timeout():
    args = watch.build_parser().parse_args([])
    assert args.heartbeat <= 120.0


def test_injected_watcher_finds_identity_in_roster_and_heartbeats(
        fake_hub, tmp_path, monkeypatch):
    monkeypatch.setenv("CHATROOM_DEFAULT_NAME", "Sol")
    w = _gemini_watcher(fake_hub, tmp_path, monkeypatch, "--gemini-queue",
                        "--room", ROOM)
    fake_hub.json("GET", f"/api/rooms/{ROOM}", _room_detail([
        {"id": "p-claude-sol", "display_name": "Sol", "status": "active",
         "role": "agent", "kind": "claude"},   # 同名但不是 gemini：不能認領
        {"id": "p-sol", "display_name": "Sol", "status": "active",
         "role": "agent", "kind": "gemini"},
        {"id": "p-bob", "display_name": "Bob", "status": "active",
         "role": "human", "kind": "human"}]))
    fake_hub.json("POST", f"/api/rooms/{ROOM}/heartbeat", {"ok": True})
    w.maybe_heartbeat()
    assert w.participant_id == "p-sol"
    assert any(c.url.path.endswith("/heartbeat") for c in fake_hub.calls)
    # 間隔取 server 時限的 1/3（600 → 200），但不超過 --heartbeat
    assert w.heartbeat_interval() == 120.0
    w._idle_timeout = 90.0
    assert w.heartbeat_interval() == 30.0


def test_injected_watcher_without_unique_match_sends_nothing(
        fake_hub, tmp_path, monkeypatch):
    monkeypatch.setenv("CHATROOM_DEFAULT_NAME", "Sol")
    w = _gemini_watcher(fake_hub, tmp_path, monkeypatch, "--gemini-queue",
                        "--room", ROOM)
    fake_hub.json("GET", f"/api/rooms/{ROOM}", _room_detail([
        {"id": "a", "display_name": "Sol", "status": "active", "role": "agent",
         "kind": "gemini"},
        {"id": "b", "display_name": "Sol", "status": "active", "role": "agent",
         "kind": "gemini"}]))
    w.maybe_heartbeat()
    assert w.participant_id is None
    assert not any(c.url.path.endswith("/heartbeat") for c in fake_hub.calls)


def test_claude_watcher_does_not_probe_roster(fake_hub, tmp_path, monkeypatch):
    w = make_watcher(fake_hub, tmp_path, monkeypatch, "--room", ROOM)
    w.maybe_heartbeat()  # 沒有 participant_id、非注入模式：什麼都不做
    assert fake_hub.calls == []


def test_task_notice_and_task_deleted_wake_via_the_same_cursor(
        fake_hub, tmp_path, monkeypatch, capsys):
    w = make_watcher(fake_hub, tmp_path, monkeypatch)
    w.reaction_since = ""   # 已建立過基準
    new = "2999-01-01T00:00:00+00:00"
    fake_hub.json("GET", "/api/board/notices", {"notices": [
        {"id": "5", "event_type": "task_notice", "item_id": "t1",
         "task_id": "t1", "item_title": "卡一", "text": "請看一下",
         "actor_name": "監督者", "room_id": ROOM, "board_id": "b1",
         "updated_at": new},
        {"id": "6", "event_type": "task_deleted", "item_id": "t2",
         "item_title": "卡二", "actor_name": "Bernie", "room_id": ROOM,
         "board_id": "b1", "updated_at": new},
        {"id": "7", "event_type": "task_done", "item_id": "t3",
         "updated_at": new}]})
    w.poll_reactions()
    w.poll_reactions()
    ev = events_from(capsys)
    assert [e["event"] for e in ev] == ["task_notice", "task_deleted"]
    assert ev[0]["text"] == "請看一下" and ev[0]["task_id"] == "t1"
    assert ev[1]["task_title"] == "卡二"


def test_injected_heartbeat_drops_dead_identity_and_relooks_up(
        fake_hub, tmp_path, monkeypatch):
    monkeypatch.setenv("CHATROOM_DEFAULT_NAME", "Sol")
    w = _gemini_watcher(fake_hub, tmp_path, monkeypatch, "--gemini-queue",
                        "--room", ROOM)
    w.participant_id = "p-old"
    w._idle_timeout = 600.0
    w._last_roster_lookup = watch.time.monotonic()   # 名冊限流中，不會重查
    fake_hub.error("POST", f"/api/rooms/{ROOM}/heartbeat", 404,
                   {"code": "participant_not_found", "message": "沒有"})
    w.maybe_heartbeat()
    assert w.participant_id is None and not w.departed
    assert w._last_roster_lookup < 0          # 下一輪立刻重新反查
