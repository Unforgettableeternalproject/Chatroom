"""PreToolUse hook 的輸入編碼與 fail-closed 行為。

🚨 一定要用**子行程＋真實管線**餵 bytes：在行程內直接呼叫 ``main()`` 時
``sys.stdin`` 是測試框架的替身，測不到 Windows 上 stdin 預設 cp950 的問題。
Claude Code 送的是 UTF-8 JSON；守衛解碼壞掉時要擋（exit 2），不能崩（exit 1，
Claude Code 當非阻斷錯誤、工具照跑）。
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from chatroom_runner.guard import GuardContext

HOOKS = Path(__file__).resolve().parents[1] / "chatroom_runner" / "hooks"
PRETOOLUSE = str(HOOKS / "pretooluse.py")
PRECOMPACT = str(HOOKS / "precompact.py")


def _env(run_dir: Path) -> dict:
    # 拿掉任何會把 Python 強制成 UTF-8 的環境變數，才重現得出 Windows 預設編碼
    env = {k: v for k, v in os.environ.items()
           if k not in ("PYTHONUTF8", "PYTHONIOENCODING")}
    env["CHATROOM_RUNNER_RUN_DIR"] = str(run_dir)
    return env


def _run(script: str, run_dir: Path, data: bytes):
    return subprocess.run([sys.executable, script], input=data,
                          capture_output=True, env=_env(run_dir))


def _event(command: str, description: str = "", tool: str = "Bash") -> bytes:
    payload = {"tool_name": tool,
               "tool_input": {"command": command, "description": description}}
    return json.dumps(payload, ensure_ascii=False).encode("utf-8")


@pytest.fixture
def run_dir(tmp_path):
    cwd = tmp_path / "repo"
    cwd.mkdir()
    ctx = GuardContext(cwd=cwd, allowed_branches=["feature/*"],
                       allowed_domains=["github.com"],
                       protected_paths=[tmp_path / "runner-state"])
    d = tmp_path / "run"
    d.mkdir()
    (d / "guard.json").write_text(json.dumps(ctx.to_dict()), encoding="utf-8")
    return d


def _log(run_dir: Path) -> str:
    path = run_dir / "tool.log"
    return path.read_text(encoding="utf-8") if path.is_file() else ""


def test_ascii_allowed_and_logged(run_dir):
    proc = _run(PRETOOLUSE, run_dir, _event("git status", "check status"))
    assert proc.returncode == 0, proc.stderr
    assert '"verdict": "allow"' in _log(run_dir)


def test_chinese_description_is_still_allowed_and_logged(run_dir):
    proc = _run(PRETOOLUSE, run_dir, _event("git status", "查看目前狀態"))
    assert proc.returncode == 0, proc.stderr.decode("utf-8", "replace")
    assert "查看目前狀態" in _log(run_dir)


def test_emoji_description_is_still_allowed_and_logged(run_dir):
    proc = _run(PRETOOLUSE, run_dir, _event("git status", "看狀態 👀🚀"))
    assert proc.returncode == 0, proc.stderr.decode("utf-8", "replace")
    assert "👀🚀" in _log(run_dir)


def test_deny_still_works_with_chinese_description(run_dir):
    """拒絕路徑也要 exit 2、且 log 有記（原 bug：拒絕前寫 log 就崩了）。"""
    proc = _run(PRETOOLUSE, run_dir,
                _event("git push origin main", "把結果推上去 🚀"))
    assert proc.returncode == 2
    assert "這是系統限制" in proc.stderr.decode("utf-8")
    assert "把結果推上去" in _log(run_dir)


def test_claude_path_with_chinese_description_is_denied_and_logged(run_dir):
    """寫入 `.claude` 的指令＋中文描述：必須 exit 2，且 log 有記。"""
    proc = _run(PRETOOLUSE, run_dir,
                _event("node .claude/settings.json", "讀設定檔，順便看看內容"))
    assert proc.returncode == 2, proc.stderr.decode("utf-8", "replace")
    assert "讀設定檔" in _log(run_dir)


def test_empty_stdin_fails_closed(run_dir):
    proc = _run(PRETOOLUSE, run_dir, b"")
    assert proc.returncode == 2
    assert "守衛" in proc.stderr.decode("utf-8")


def test_whitespace_only_stdin_fails_closed(run_dir):
    assert _run(PRETOOLUSE, run_dir, b"  \n").returncode == 2


def test_broken_json_fails_closed(run_dir):
    proc = _run(PRETOOLUSE, run_dir, b'{"tool_name": "Bash", ')
    assert proc.returncode == 2
    assert "守衛" in proc.stderr.decode("utf-8")


def test_non_utf8_bytes_fail_closed(run_dir):
    # 同一份 JSON 以 Big5 編碼：不是 UTF-8，視為壞輸入
    raw = ('{"tool_name":"Bash","tool_input":{"command":"git status",'
           '"description":"查看狀態"}}').encode("cp950")
    proc = _run(PRETOOLUSE, run_dir, raw)
    assert proc.returncode == 2
    assert "守衛" in proc.stderr.decode("utf-8")


def test_missing_tool_name_fails_closed(run_dir):
    proc = _run(PRETOOLUSE, run_dir,
                json.dumps({"tool_input": {"command": "git push"}}).encode())
    assert proc.returncode == 2


def test_empty_tool_name_fails_closed(run_dir):
    proc = _run(PRETOOLUSE, run_dir, json.dumps(
        {"tool_name": "", "tool_input": {"command": "git status"}}).encode())
    assert proc.returncode == 2


def test_non_object_json_fails_closed(run_dir):
    assert _run(PRETOOLUSE, run_dir, b"[1, 2]").returncode == 2


def test_unknown_tool_with_name_is_still_allowed(run_dir):
    """guard 對不認得的工具放行的行為不變：只擋「空事件」。"""
    proc = _run(PRETOOLUSE, run_dir, json.dumps(
        {"tool_name": "TodoWrite", "tool_input": {}}).encode())
    assert proc.returncode == 0, proc.stderr


def test_unexpected_internal_error_fails_closed(run_dir):
    # guard.json 壞掉 → 未預期例外，不能放行
    (run_dir / "guard.json").write_text("{not json", encoding="utf-8")
    proc = _run(PRETOOLUSE, run_dir, _event("git status"))
    assert proc.returncode == 2
    assert "守衛內部錯誤" in proc.stderr.decode("utf-8")


def test_log_failure_does_not_change_the_verdict(run_dir):
    """tool.log 寫不進去（路徑是個目錄）時，放行照放行、拒絕照拒絕。"""
    (run_dir / "tool.log").mkdir()
    ok = _run(PRETOOLUSE, run_dir, _event("git status", "查看"))
    assert ok.returncode == 0, ok.stderr.decode("utf-8", "replace")
    no = _run(PRETOOLUSE, run_dir, _event("git push", "推送"))
    assert no.returncode == 2
    assert "這是系統限制" in no.stderr.decode("utf-8")


def test_precompact_survives_chinese_input(run_dir):
    raw = json.dumps({"trigger": "自動壓縮 👀"}, ensure_ascii=False).encode()
    proc = _run(PRECOMPACT, run_dir, raw)
    assert proc.returncode == 0, proc.stderr.decode("utf-8", "replace")
    assert "自動壓縮" in (run_dir / "compacted").read_text(encoding="utf-8")


def test_precompact_survives_garbage(run_dir):
    for raw in (b"", b"\xff\xfe\x00bad", b"{broken"):
        assert _run(PRECOMPACT, run_dir, raw).returncode == 0
