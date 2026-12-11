"""Codex 技能的安裝，以及 watch_hint 對 Codex 不再建議掛 watcher。

Codex 由桌面 App 內建轉送（codex queue）喚醒並代送 heartbeat；agent 自己掛
watcher 只會重複送事件。樣板與 watch_hint 都要明說這件事。
"""

import importlib.util
from pathlib import Path

import chatroom_mcp.server as srv

_INSTALL = Path(__file__).resolve().parents[2] / "install-kit" / "install.py"
_spec = importlib.util.spec_from_file_location("chatroom_install_codex", _INSTALL)
inst = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(inst)


def _install(tmp_path, py=Path("python-unused")):
    inst.setup_skill(py, "Novia", kind="codex", tmpl=inst.CODEX_SKILL_TMPL,
                     skill_dir=tmp_path / "chatroom", label="Codex")
    return tmp_path / "chatroom" / "SKILL.md"


def test_codex_template_is_clean_and_tells_codex_not_to_watch():
    text = inst.CODEX_SKILL_TMPL.read_text(encoding="utf-8")
    assert "@@" not in text
    assert text.startswith("---\nname: chatroom\ndescription: ")
    head = text.split("---", 2)[1]
    assert {ln.split(":", 1)[0] for ln in head.strip().splitlines()} == {"name", "description"}
    assert "不要自己掛 watcher" in text
    assert "assignment_id" in text and "[chatroom 通知]" in text
    assert "watch.py --kind" not in text  # 不貼任何可執行的 watcher 指令


def test_install_codex_skill_writes_file(tmp_path, capsys):
    target = _install(tmp_path)
    assert target.is_file()
    assert target.read_text(encoding="utf-8") == inst.CODEX_SKILL_TMPL.read_text(encoding="utf-8")
    assert "@@" not in target.read_text(encoding="utf-8")


def test_install_codex_skill_is_idempotent(tmp_path, capsys):
    target = _install(tmp_path)
    mtime = target.stat().st_mtime_ns
    _install(tmp_path)
    assert target.stat().st_mtime_ns == mtime
    assert not list(target.parent.glob("SKILL.md.bak-*"))
    assert "未變更" in capsys.readouterr().out


def test_install_codex_skill_backs_up_changed_file(tmp_path, capsys):
    target = _install(tmp_path)
    target.write_text("舊內容", encoding="utf-8")
    _install(tmp_path)
    backups = list(target.parent.glob("SKILL.md.bak-*"))
    assert len(backups) == 1 and backups[0].read_text(encoding="utf-8") == "舊內容"
    assert "不要自己掛 watcher" in target.read_text(encoding="utf-8")


def _join_hint(fake_hub, monkeypatch, kind):
    room = f"room-{kind}"
    fake_hub.json("POST", f"/api/rooms/{room}/join",
                  {"participant_id": "pid-1", "display_name": "Aster", "rejoined": False})
    monkeypatch.setenv("CHATROOM_AGENT_KIND", kind)
    return room, srv.chatroom_join(room)["watch_hint"]


def test_watch_hint_for_codex_gives_no_watcher_command(fake_hub, monkeypatch):
    _, hint = _join_hint(fake_hub, monkeypatch, "codex")
    assert hint["kind"] == "codex"
    assert not hint["command"]
    assert "不需要" in hint["note"] and "App" in hint["note"]


def test_watch_hint_for_other_kinds_is_unchanged(fake_hub, monkeypatch):
    room, hint = _join_hint(fake_hub, monkeypatch, "claude")
    assert f"--room {room}" in hint["command"] and "watch.py" in hint["command"]
    room, hint = _join_hint(fake_hub, monkeypatch, "gemini")
    assert f"--room {room} --gemini-agentapi" in hint["command"]


def test_watcher_setup_for_codex_has_no_watcher_commands(monkeypatch):
    from chatroom_mcp.guide import watcher_setup
    monkeypatch.setenv("CHATROOM_AGENT_KIND", "codex")
    info = watcher_setup("r-1")
    assert info["room_watcher"] == "" and info["session_watcher"] == ""
    assert "不需要" in info["note"]
