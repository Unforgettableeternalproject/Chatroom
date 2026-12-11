"""watch.py --gemini-agentapi：互動介面內的常駐 watcher，以 agentapi 注入同一對話。"""

import json
import subprocess

import pytest

from chatroom_mcp import watch
from test_watch import _Done, make_watcher

ENV = {
    "ANTIGRAVITY_CONVERSATION_ID": "conv-xyz",
    "ANTIGRAVITY_LS_ADDRESS": "127.0.0.1:1234",
    "ANTIGRAVITY_CSRF_TOKEN": "tok",
}


def _env(monkeypatch, tmp_path, drop=()):
    exe = tmp_path / "agy.exe"
    exe.write_text("")
    for k, v in {**ENV, "ANTIGRAVITY_AGENTAPI_EXE": str(exe)}.items():
        if k in drop:
            monkeypatch.delenv(k, raising=False)
        else:
            monkeypatch.setenv(k, v)
    return str(exe)


def test_argv_shape_no_shell(fake_hub, tmp_path, monkeypatch):
    exe = _env(monkeypatch, tmp_path)
    w = make_watcher(fake_hub, tmp_path, monkeypatch, "--kind", "gemini",
                     "--gemini-agentapi")
    calls = []

    def fake_run(argv, **kw):
        calls.append((argv, kw))
        return _Done()

    monkeypatch.setattr(watch.subprocess, "run", fake_run)
    assert w.run_gemini([{"event": "assignment", "note": "a & b | c"},
                         {"event": "reaction"}]) is True
    argv, kw = calls[0]
    assert argv[:5] == [exe, "agentapi", "send-message", "--title=Chatroom",
                        "conv-xyz"]
    lines = argv[5].split("\n")
    assert len(lines) == 2 and all(x.startswith("[chatroom 通知] ") for x in lines)
    assert json.loads(lines[0][len("[chatroom 通知] "):])["note"] == "a & b | c"
    assert "-p" not in argv  # 不經 agy -p
    assert not kw.get("shell")


@pytest.mark.parametrize("missing", [
    "ANTIGRAVITY_AGENTAPI_EXE", "ANTIGRAVITY_CONVERSATION_ID",
    "ANTIGRAVITY_LS_ADDRESS", "ANTIGRAVITY_CSRF_TOKEN"])
def test_missing_env_exits_with_clear_message(fake_hub, tmp_path, monkeypatch, missing):
    _env(monkeypatch, tmp_path, drop=(missing,))
    with pytest.raises(SystemExit) as exc:
        make_watcher(fake_hub, tmp_path, monkeypatch, "--kind", "gemini",
                     "--gemini-agentapi")
    assert missing in str(exc.value) and "背景任務" in str(exc.value)


def test_session_key_comes_from_conversation_id(fake_hub, tmp_path, monkeypatch):
    _env(monkeypatch, tmp_path)
    monkeypatch.delenv("CHATROOM_SESSION_KEY", raising=False)
    monkeypatch.setenv("CHATROOM_AGENT_KIND", "gemini")  # main() 由 --kind 設定
    w = make_watcher(fake_hub, tmp_path, monkeypatch, "--kind", "gemini",
                     "--gemini-agentapi")
    assert w.session_key == "gemini-conv-xyz"


def test_failure_backs_off_requeues_and_drops_after_limit(
        fake_hub, tmp_path, monkeypatch):
    _env(monkeypatch, tmp_path)
    w = make_watcher(fake_hub, tmp_path, monkeypatch, "--kind", "gemini",
                     "--gemini-agentapi")
    runs = []
    monkeypatch.setattr(
        watch.subprocess, "run",
        lambda argv, **kw: runs.append(argv) or _Done("", 1, "boom"))
    monkeypatch.setattr(w, "kick_gemini", lambda: None)
    w.emit({"event": "assignment"})
    for n in range(1, watch._GEMINI_MAX_FAILURES):
        w._gemini_running = True
        w._gemini_worker()
        assert w._gemini_pending == [{"event": "assignment"}]
        assert w._gemini_failures == n
        assert w._gemini_next_try > 0
    w._gemini_running = True
    w._gemini_worker()  # 第 5 次：丟棄該批
    assert w._gemini_pending == [] and w._gemini_failures == 0
    assert len(runs) == watch._GEMINI_MAX_FAILURES


def test_oserror_and_timeout_count_as_failure(fake_hub, tmp_path, monkeypatch):
    _env(monkeypatch, tmp_path)
    w = make_watcher(fake_hub, tmp_path, monkeypatch, "--kind", "gemini",
                     "--gemini-agentapi")

    def boom(argv, **kw):
        raise subprocess.TimeoutExpired(argv, 1)

    monkeypatch.setattr(watch.subprocess, "run", boom)
    assert w.run_gemini([{"event": "x"}]) is False
    monkeypatch.setattr(watch.subprocess, "run",
                        lambda a, **k: (_ for _ in ()).throw(OSError("nope")))
    assert w.run_gemini([{"event": "x"}]) is False
