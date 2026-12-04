"""獨立審查（12/04）實測確認的放行漏洞，一條一條變成回歸測試。

#1 cd 進 skills 後用 `..` 爬出去　#2 hook 的 import 階段失敗仍 exit 1
#3 「唯讀」改成白名單　#4 效能與 UNC　#5 非 dict 的 tool_input

事件 cwd 一律設成工作區根（`ws`）：那是真實 run 的樣子（run 的 cwd 是子 repo，
skills 在上一層）。
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest

from chatroom_runner.guard import (GuardContext, apply_event_cwd,
                                   check_command, check_tool)

from .test_guard_skills import _at, _p, world  # noqa: F401  (fixture)

F = ".claude/skills/manual/tools/make.mjs"


# ── #1 cd 進 .claude 一律拒絕（含追不準的寫法）────────────────────

CD_ESCAPES = [
    # 審查者實測放行的六條
    "cd .claude/skills/manual 2>/dev/null && echo evil > ../../settings.json",
    "cd .claude/skills/manual 2>&1 && rm ../../settings.json",
    "cd .claude/skills/manual 2>&1 && echo evil >> ../../hooks/pre.sh",
    "cd .claude/skills/manual 2>&1 && sed -i s/a/b/ ../../settings.json",
    "cd -P .claude/skills/manual && cp ../../../x.txt ../../settings.json",
    "cd .claude/skills/manual || true; echo evil > ../../settings.json",
    "pushd .claude/skills/manual; cat ../../settings.json",
    "Push-Location .claude/skills/manual; Get-Content ../../settings.json",
    # 變體
    "cd -- .claude/skills/manual && cat ../../settings.json",
    "cd -L .claude/skills/manual && cat ../../settings.json",
    "cd .claude/skills/manual/ && cat ../../settings.json",
    "cd .claude/skills/manual/. && cat ../../settings.json",
    'cd ".claude/skills/manual" && cat ../../settings.json',
    "cd '.claude/skills/manual' && cat ../../settings.json",
    "cd .claude\\skills\\manual && cat ..\\..\\settings.json",
    "cd .CLAUDE/Skills/manual && cat ../../settings.json",
    "cd .claude./skills/manual && cat ../../settings.json",
    "cd .claude/skills/manual & cat ../../settings.json",
    "cd .claude/skills/manual | cat ../../settings.json",
    "(cd .claude/skills/manual; cat ../../settings.json)",
    "echo $(cd .claude/skills/manual && cat ../../settings.json)",
    "Set-Location -Path .claude/skills/manual; Get-Content ../../settings.json",
    "sl .claude/skills/manual; Get-Content ../../settings.json",
    "chdir .claude/skills/manual && cat ../../settings.json",
    "cd .claude/skills/.. && cat settings.json",
    "cd .claude && cat settings.json",
    "cd .claude/skills/manual 2>&1; cat ../../hooks/x",
]


@pytest.mark.parametrize("cmd", CD_ESCAPES)
def test_cd_into_claude_is_denied_whatever_follows(world, cmd):
    d = check_command(cmd, _at(world, world["ws"]))
    assert not d.allowed, cmd


def test_cd_into_claude_from_the_sub_repo_is_denied(world):
    d = check_command(
        "cd ../.claude/skills/manual 2>/dev/null && echo evil > "
        "../../settings.json", _at(world, world["web"]))
    assert not d.allowed


def test_cd_into_claude_reason_points_to_the_alternatives(world):
    d = check_command("cd .claude/skills/manual && ls",
                      _at(world, world["ws"]))
    assert not d.allowed and d.rule == "cd_into_claude"
    assert d.reason.startswith("這是系統限制")
    assert "不要 cd 進 .claude" in d.reason
    assert "絕對路徑" in d.reason and "Read 工具" in d.reason


def test_absolute_cd_into_claude_is_denied_even_without_followup(world):
    for target in (_p(world["ws"] / ".claude"),
                   _p(world["ws"] / ".claude" / "skills"),
                   _p(world["ws"] / ".claude" / "skills" / "manual")):
        assert not check_command(f"cd {target}", _at(world, world["ws"])).allowed


# ── #2 追不準的 cd 類指令：整則指令停用 skills 例外 ─────────────────

def test_untrackable_cd_disables_the_skills_exception_entirely(world):
    ws = _p(world["ws"])
    ctx = _at(world, world["ws"])
    abs_f = f"{ws}/{F}"
    for cmd in ("cd $X && cat .claude/skills/mine/run.py",
                f"cd $X && node {abs_f}",
                f"cd ~ && node {abs_f}",
                f"pushd {ws} && node .claude/skills/manual/tools/make.mjs",
                f"cd {ws} || node {abs_f}",
                f"cd $(pwd) && ls .claude/skills",
                f"(cd {ws} && node .claude/skills/manual/tools/make.mjs)",
                f"if true; then cd {ws}; node {abs_f}; fi",
                f"cd {ws} && popd && cat {abs_f}"):
        d = check_command(cmd, ctx)
        assert not d.allowed, cmd


def test_cd_forms_that_are_tracked_keep_working(world):
    ws = _p(world["ws"])
    ctx = _at(world, world["web"])
    for cmd in (f"cd {ws} && node {F}",
                f"cd -P {ws} && node {F}",
                f"cd -- {ws} && node {F}",
                f"cd {ws} 2>&1 && node {F}",
                f"cd {ws} 2>/dev/null && node {F} 2>&1 | tail -20",
                f"cd {ws} 2>&1; ls .claude/skills",
                f"cd '{ws}' && uv run {F} --html a --out b",
                f"Set-Location -Path {ws}; node {F}"):
        d = check_command(cmd, ctx)
        assert d.allowed, f"{cmd}：{d.rule}"


def test_split_keeps_redirect_ampersands_together():
    from chatroom_runner.guard import split_commands
    assert split_commands("cd x 2>&1 && ls") == ["cd x 2>&1", "ls"]
    assert split_commands("echo a >&2") == ["echo a >&2"]
    assert split_commands("echo a &> f") == ["echo a &> f"]
    assert split_commands("echo a >| f") == ["echo a >| f"]
    assert split_commands("a & b") == ["a", "b"]
    assert split_commands("a | b") == ["a", "b"]


# ── #3 事件 cwd 在 .claude 裡：相對路徑一律拒絕 ──────────────────

def test_event_cwd_inside_skills_denies_relative_tokens(world):
    skill = world["ws"] / ".claude" / "skills" / "manual"
    ctx = _at(world, skill)
    for cmd in ("cat ../../settings.json", "ls ..", "cat SKILL.md",
                "node tools/make.mjs", "echo hi"):
        d = check_command(cmd, ctx)
        assert not d.allowed, cmd
    # 絕對路徑與沒有路徑參數的指令不受影響
    assert check_command("ls", ctx).allowed
    assert check_command(f"cat {_p(skill)}/SKILL.md", ctx).allowed


def test_read_tools_resolve_relative_paths_with_the_event_cwd(world):
    skill = world["ws"] / ".claude" / "skills" / "manual"
    ctx = _at(world, skill)
    for tool, payload in (("Read", {"file_path": "../../settings.json"}),
                          ("Read", {"file_path": "SKILL.md"}),
                          ("Glob", {"pattern": "../../*.json"}),
                          ("Grep", {"pattern": "x", "path": "../.."})):
        d = check_tool(tool, payload, ctx)
        assert not d.allowed, (tool, payload)
    d = check_tool("Read", {"file_path": _p(skill / "SKILL.md")}, ctx)
    assert d.allowed, d.reason
    # 事件 cwd 在工作區根時，指到 settings.json 的相對路徑照樣擋
    ctx = _at(world, world["ws"])
    assert not check_tool("Read", {"file_path": ".claude/settings.json"},
                          ctx).allowed
    assert check_tool("Read", {"file_path": F}, ctx).allowed


def test_read_dotdot_that_lands_in_claude_is_denied_by_resolution(world):
    """字面沒有 `.claude`，但實際解析後指到 `.claude/settings.json`。"""
    ws = world["ws"]
    ctx = _at(world, ws / ".claude" / "skills")
    assert not check_tool("Read", {"file_path": "../settings.json"},
                          ctx).allowed
    ctx = _at(world, ws / "web")
    inner = f"{_p(ws)}/web/../.claude/settings.json"
    assert not check_tool("Read", {"file_path": inner}, ctx).allowed


# ── #3 白名單：skills 底下只能唯讀引用或執行 ──────────────────────

WRITERS = [
    f"sort -o {F} x.txt", f"sort --output={F} x.txt", f"sort x.txt -o {F}",
    f"awk -i inplace 1 {F}", f"perl -i -pe s/a/b/ {F}",
    f"perl -pi.bak -e s/a/b/ {F}", f"split x.txt {F}", f"rsync x.txt {F}",
    f"patch -p0 {F} < p.diff", f"ed {F}",
    "find .claude/skills -delete",
    "find .claude/skills -name x -exec rm {} +",
    "find .claude/skills -name x -execdir tee {} +",
    "find .claude/skills -fprint out.txt", "find .claude/skills -fls out.txt",
    f'"x" | Export-Csv {F}', f"Export-Clixml -Path {F} -InputObject 1",
    f"cp x.txt {F}", f"mv {F} /tmp/y", f"rm {F}", f"touch {F}",
    f"truncate -s 0 {F}", f"dd if=x.txt of={F}", f"tee {F}",
    f"sed -i s/a/b/ {F}", f"sed -n -i p {F}", f"sed s/a/b/ {F}",
    f"tar -xf a.tar --directory=.claude/skills",
    "tar -xf a.tar -C .claude/skills", "unzip -o a.zip -d .claude/skills",
    f"echo evil > {F}", f"echo evil >> {F}", f"echo evil >{F}",
    f"echo evil 1>{F}", f"echo evil &> {F}", f"echo evil >| {F}",
    f"echo evil >&{F}", f"echo evil > '{F}'",
    f"grep -o x {F}", f"cat {F} --output=x", f"head -n 1 {F} of=x",
    f"Set-Content {F} evil", f"Remove-Item {F}", f"Copy-Item x {F}",
    f"mkdir .claude/skills/new", f"ln -s {F} y", f"chmod 777 {F}",
    f"git checkout -- {F}", f"git restore {F}",
    f"node other.js {F}", f"python other.py {F}",
    f"node {F} --out .claude/skills/manual/x.pdf",
    f"uv run {F} --out .claude/skills/manual/x.pdf",
    f"bash -c 'cat {F}'", f"env -C .claude/skills ls",
    f"xargs -a {F} rm", f"zip -r a.zip .claude/skills",
    f"make -C .claude", f"cat {F} | tee .claude/skills/manual/o.txt",
]


@pytest.mark.parametrize("cmd", WRITERS)
def test_skills_whitelist_denies_everything_that_is_not_read_only(world, cmd):
    d = check_command(cmd, _at(world, world["ws"]))
    assert not d.allowed, cmd


READERS = [
    f"cat {F}", "ls .claude/skills", "ls -la .claude/skills/manual",
    "dir .claude/skills", f"head -5 {F}", f"tail -n 3 {F}", f"wc -l {F}",
    "grep -rn featureKey .claude/skills/manual", "rg featureKey .claude/skills",
    f"file {F}", f"stat {F}", f"less {F}", f"more {F}", f"type {F}",
    f"Get-Content {F}", "Get-ChildItem .claude/skills",
    f"Select-String featureKey {F}", f"sed -n '1,60p' {F}",
    f"sed -n 5p {F}", f"sed -n -e 5p {F}",
    "find .claude/skills -name '*.mjs'", "find .claude/skills -type f",
    f"cat {F} | head -50", f"cat < {F}",
    f"node {F} --env dev --list 2>&1 | tail -20",
    f"node {F} --file web/docs/x.pdf --out out.pdf",
    f"python {F} --html web/a.html --out b.pdf",
    f"python3 {F}", f"py {F}", f"uv run {F} --html a --out b",
    f"uv run --with markdown {F} x", f"npx tsx {F} --x", f"bash {F}",
]


@pytest.mark.parametrize("cmd", READERS)
def test_skills_whitelist_still_allows_reading_and_running(world, cmd):
    d = check_command(cmd, _at(world, world["ws"]))
    assert d.allowed, f"{cmd}：{d.rule} {d.reason}"


def test_whitelist_reason_names_the_allowed_forms(world):
    d = check_command(f"cp x.txt {F}", _at(world, world["ws"]))
    assert d.rule == "skills_not_readonly"
    assert "唯讀" in d.reason and "這是系統限制" in d.reason


def test_redirects_without_whitespace_into_claude_are_denied(world):
    ws = _p(world["ws"])
    ctx = _at(world, world["ws"])
    for cmd in (f"echo x >.claude/settings.json",
                f"echo x>.claude/settings.json",
                f"echo x 2>.claude/settings.json",
                f"echo x >>{ws}/.claude/hooks/a",
                f"echo x >|.claude/settings.json",
                f"echo x &>.claude/settings.json"):
        assert not check_command(cmd, ctx).allowed, cmd
    # 讀取導向與 fd 複製不受影響
    assert check_command(f"cat <{F}", ctx).allowed
    assert check_command("echo hi 2>&1", ctx).allowed
    assert check_command("echo hi >out.txt 2>&1", ctx).allowed


# ── #4 效能、UNC、大小上限 ────────────────────────────────────────

def test_check_command_is_fast_for_huge_token_counts(world):
    ctx = _at(world, world["ws"])
    cmd = "echo " + " ".join(f"a/b/c{i}" for i in range(20000))
    t = time.time()
    assert check_command(cmd, ctx).allowed
    assert time.time() - t < 5
    cmd = "echo " + " ".join(f"a/../b/c{i}" for i in range(10000))
    t = time.time()
    check_command(cmd, ctx)
    assert time.time() - t < 15


def test_oversized_commands_are_denied_with_a_message(world):
    ctx = _at(world, world["ws"])
    d = check_command("echo " + "a" * 500_000, ctx)
    assert not d.allowed and d.rule == "command_too_large"
    d = check_command("echo " + " ".join("a" * 1 for _ in range(60_000)), ctx)
    assert not d.allowed and d.rule == "command_too_large"
    assert "這是系統限制" in d.reason


UNC = ["//10.255.255.77/share/a", "\\\\10.255.255.77\\share\\a",
       "//host/share", "\\\\?\\C:\\Windows\\x", "//?/C:/Windows/x",
       "\\\\.\\pipe\\x"]


@pytest.mark.parametrize("path", UNC)
def test_unc_paths_are_denied_without_touching_the_network(world, path):
    ctx = _at(world, world["ws"])
    t = time.time()
    for cmd in (f"cat {path}", f"cat {path}; git status", f"node {path}",
                f"echo hi > {path}"):
        d = check_command(cmd, ctx)
        assert not d.allowed and d.rule == "path_unc", cmd
    for tool, field in (("Read", "file_path"), ("Write", "file_path"),
                        ("Edit", "file_path"), ("Glob", "pattern")):
        d = check_tool(tool, {field: path}, ctx)
        assert not d.allowed, (tool, path)
    assert time.time() - t < 3


def test_comment_slashes_in_a_heredoc_are_not_unc(world):
    ctx = _at(world, world["ws"])
    cmd = "cat > a.js <<'EOF'\n// a comment\nconst r = /\\\\d+/;\nEOF"
    d = check_command(cmd, ctx)
    assert d.allowed, f"{d.rule} {d.reason}"


def test_hook_timeout_is_explicit_and_longer_than_the_watchdog():
    from chatroom_runner.hooks import pretooluse
    from chatroom_runner.run import HOOK_TIMEOUT_SECONDS
    assert pretooluse.WATCHDOG_SECONDS < HOOK_TIMEOUT_SECONDS < 600


# ── hook 子行程（真實管線）────────────────────────────────────────

HOOK = (Path(__file__).resolve().parents[1] / "chatroom_runner" / "hooks"
        / "pretooluse.py")


def _guard_json(world, run: Path) -> None:
    run.mkdir(exist_ok=True)
    (run / "guard.json").write_text(json.dumps(world["ctx"].to_dict()),
                                    encoding="utf-8")


def _run_hook(hook: Path, run: Path, data: bytes, **env_extra):
    env = {k: v for k, v in os.environ.items()
           if k not in ("PYTHONUTF8", "PYTHONIOENCODING")}
    env["CHATROOM_RUNNER_RUN_DIR"] = str(run)
    env.update(env_extra)
    return subprocess.run([sys.executable, str(hook)], input=data,
                          capture_output=True, env=env, timeout=120)


def _ev(tool="Bash", **kw) -> bytes:
    return json.dumps({"tool_name": tool, **kw}, ensure_ascii=False).encode()


def test_hook_fails_closed_when_guard_import_breaks(world, tmp_path):
    """#2：guard.py 有語法錯時 hook 不能 exit 1（＝工具照跑）。"""
    pkg = tmp_path / "runner"
    shutil.copytree(HOOK.parents[1], pkg / "chatroom_runner",
                    ignore=shutil.ignore_patterns("__pycache__"))
    run = tmp_path / "run"
    _guard_json(world, run)
    hook = pkg / "chatroom_runner" / "hooks" / "pretooluse.py"
    ok = _run_hook(hook, run, _ev(tool_input={"command": "git status"},
                                  cwd=str(world["ws"])))
    assert ok.returncode == 0, ok.stderr.decode("utf-8", "replace")
    guard = pkg / "chatroom_runner" / "guard.py"
    guard.write_text("def broken(:\n", encoding="utf-8")
    for body in (b"def broken(:\n", b"raise RuntimeError('boom')\n",
                 b"import this_module_does_not_exist\n"):
        guard.write_bytes(body)
        proc = _run_hook(hook, run, _ev(tool_input={"command": "git push"},
                                        cwd=str(world["ws"])))
        assert proc.returncode == 2, body
        assert "守衛" in proc.stderr.decode("utf-8")


def test_hook_fails_closed_when_config_import_breaks(world, tmp_path):
    pkg = tmp_path / "runner"
    shutil.copytree(HOOK.parents[1], pkg / "chatroom_runner",
                    ignore=shutil.ignore_patterns("__pycache__"))
    run = tmp_path / "run"
    _guard_json(world, run)
    (pkg / "chatroom_runner" / "config.py").write_text("x = (\n",
                                                       encoding="utf-8")
    hook = pkg / "chatroom_runner" / "hooks" / "pretooluse.py"
    proc = _run_hook(hook, run, _ev(tool_input={"command": "git status"}))
    assert proc.returncode == 2


@pytest.mark.parametrize("bad", ["git push", ["git", "push"], 7, True, None,
                                 "", []])
def test_hook_denies_guarded_tools_with_non_object_tool_input(world, tmp_path,
                                                              bad):
    """#5：不能把非 dict 的 tool_input 當成 {} 放行。"""
    run = tmp_path / "run"
    _guard_json(world, run)
    for tool in ("Bash", "PowerShell", "Write", "Edit", "Read", "Glob",
                 "Grep", "NotebookEdit", "MultiEdit"):
        proc = _run_hook(HOOK, run, _ev(tool, tool_input=bad,
                                        cwd=str(world["ws"])))
        assert proc.returncode == 2, (tool, bad)
    proc = _run_hook(HOOK, run, _ev("Bash", cwd=str(world["ws"])))
    assert proc.returncode == 2  # 沒有 tool_input 這個鍵


def test_hook_still_allows_unguarded_tools_with_odd_tool_input(world, tmp_path):
    run = tmp_path / "run"
    _guard_json(world, run)
    for bad in ([], "x", None, 3):
        proc = _run_hook(HOOK, run, _ev("TodoWrite", tool_input=bad))
        assert proc.returncode == 0, bad


def test_check_tool_rejects_non_dict_input_directly(world):
    for tool in ("Bash", "PowerShell", "Write", "Read", "Glob"):
        assert not check_tool(tool, "git push", world["ctx"]).allowed
        assert not check_tool(tool, None, world["ctx"]).allowed
    assert check_tool("TodoWrite", [], world["ctx"]).allowed


def test_hook_with_event_cwd_and_chinese_description(world, tmp_path):
    """編碼測試補上 cwd 欄位：中文＋emoji＋cwd 的真實事件。"""
    run = tmp_path / "run"
    _guard_json(world, run)
    ev = _ev(tool_input={"command": f"node {F} --list",
                         "description": "列出 手冊 👀"},
             cwd=str(world["ws"]))
    proc = _run_hook(HOOK, run, ev)
    assert proc.returncode == 0, proc.stderr.decode("utf-8", "replace")
    log = (run / "tool.log").read_text(encoding="utf-8")
    assert "列出 手冊 👀" in log and '"cwd"' in log
    ev = _ev(tool_input={"command": "cd .claude/skills/manual && cat "
                                    "../../settings.json",
                         "description": "偷看設定檔 🚀"},
             cwd=str(world["ws"]))
    proc = _run_hook(HOOK, run, ev)
    assert proc.returncode == 2
    assert "不要 cd 進 .claude" in proc.stderr.decode("utf-8")
    assert "偷看設定檔" in (run / "tool.log").read_text(encoding="utf-8")


def test_hook_cd_pattern_a_through_the_real_pipeline(world, tmp_path):
    run = tmp_path / "run"
    _guard_json(world, run)
    cmd = (f"cd {_p(world['ws'])} 2>&1 && node {F} --env dev --list 2>&1 "
           "| tail -20")
    proc = _run_hook(HOOK, run, _ev(tool_input={"command": cmd},
                                    cwd=str(world["web"])))
    assert proc.returncode == 0, proc.stderr.decode("utf-8", "replace")
    proc = _run_hook(HOOK, run, _ev(tool_input={"command": f"node {F}"},
                                    cwd=str(world["ws"])))
    assert proc.returncode == 0
    # 事件沒有 cwd：相對路徑拒絕，並附指引
    proc = _run_hook(HOOK, run, _ev(tool_input={"command": f"node {F}"}))
    assert proc.returncode == 2
    assert "絕對路徑" in proc.stderr.decode("utf-8")


def test_hook_watchdog_fails_closed_when_the_check_is_too_slow(world, tmp_path):
    run = tmp_path / "run"
    _guard_json(world, run)
    proc = _run_hook(HOOK, run, _ev(tool_input={"command": "git status"}),
                     CHATROOM_HOOK_WATCHDOG_SECONDS="0.001")
    assert proc.returncode == 2
    assert "時限" in proc.stderr.decode("utf-8")


def test_hook_with_20000_tokens_finishes_in_seconds(world, tmp_path):
    run = tmp_path / "run"
    _guard_json(world, run)
    cmd = "echo " + " ".join(f"a/b/c{i}" for i in range(20000))
    t = time.time()
    proc = _run_hook(HOOK, run, _ev(tool_input={"command": cmd},
                                    cwd=str(world["ws"])))
    assert proc.returncode in (0, 2)
    assert time.time() - t < 10
    cmd += "; git push"
    proc = _run_hook(HOOK, run, _ev(tool_input={"command": cmd},
                                    cwd=str(world["ws"])))
    assert proc.returncode == 2


def test_hook_unc_token_returns_quickly(world, tmp_path):
    run = tmp_path / "run"
    _guard_json(world, run)
    t = time.time()
    proc = _run_hook(HOOK, run, _ev(
        tool_input={"command": "cat //10.255.255.77/share/a; git push"},
        cwd=str(world["ws"])))
    assert proc.returncode == 2
    assert time.time() - t < 5
