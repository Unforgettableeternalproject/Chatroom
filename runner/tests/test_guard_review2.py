"""第二輪獨立審查（12/04）的回歸測試。

A 管線把 skills 的輸出交給下游　B 事件 cwd 在敏感目錄時寫入／搜尋型工具
C 白名單漏網　D `grep -o` 之類的誤擋。事件 cwd 預設是工作區根（`ws`）。
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from chatroom_runner.guard import check_command, check_tool

from .test_guard_skills import _at, _p, world  # noqa: F401  (fixture)

F = ".claude/skills/manual/tools/make.mjs"
D = ".claude/skills/manual"


def _deny(world, cmd, cwd=None):
    return check_command(cmd, _at(world, cwd or world["ws"]))


# ── A 管線 ────────────────────────────────────────────────────

PIPE_DENIED = [
    f"Get-ChildItem {D} | Remove-Item",
    f"Get-ChildItem {D}/tools/*.mjs | Set-Content -Value evil",
    f"Get-ChildItem {D}/tools/*.mjs | Move-Item -Destination x",
    f'ls {D}/* | while read f; do rm "$f"; done',
    f'ls {D}/* | while read f; do echo x > "$f"; done',
    'find .claude/skills -type f | while read f; do echo x > "$f"; done',
    f"for f in {D}/*; do rm $f; done",
    f"cat {F} | sh", f"cat {F} | bash", f"cat {F} | node",
    f"Get-Content {F} | node -", f"ls {D} | xargs rm", f"ls {D} | tee out.txt",
    f"ls {D} | ForEach-Object {{ Remove-Item $_ }}",
    f"gci .claude/skills -r | % {{ Remove-Item $_ }}",
    f"ls {D} |& rm x", f"ls {D} | grep a | xargs rm",
    f"cat {F} | head -5 | sh",
    f"cat {F} | sort -o out.txt", f"cat {F} | sort --output=out.txt",
    f"cat {F} | head -5 > out.txt", f"cat {F} | grep a >> out.txt",
    f"cat {F} | grep a 1>out.txt", f"cat {F} | head >out.txt",
    f"ls {D} | Where-Object {{ Remove-Item $_ }}",
    f"ls {D} | Select-Object -Property Name | Out-File x.txt",
    f"node {F} --list | tee log.txt", f"node {F} 2>&1 | sh",
    f"python {F} | python -", f"uv run {F} --html a | bash",
]


@pytest.mark.parametrize("cmd", PIPE_DENIED)
def test_skills_output_only_feeds_read_only_filters(world, cmd):
    d = _deny(world, cmd)
    assert not d.allowed, cmd


def test_pipe_denial_message_names_the_rule(world):
    d = _deny(world, f"ls {D} | xargs rm")
    assert d.rule == "skills_pipe_not_filter"
    assert "skills 的輸出只能接唯讀過濾指令" in d.reason
    assert d.reason.startswith("這是系統限制")


PIPE_ALLOWED = [
    f"node {F} --env dev --list 2>&1 | tail -20",
    f"node {F} --list |& tail -20",
    f"cat {F} | head -40",
    f"cat {D}/SKILL.md | head -40 | wc -l",
    f"ls {D} | sort | uniq | head",
    f"ls {D} | grep -v x | cut -d. -f1 | tr a-z A-Z",
    f"ls {D} | wc -l 2>&1", f"grep -rn x {D} | head -5 2>/dev/null",
    f"ls {D} | grep x >/dev/null", f"Get-ChildItem {D} | Select-Object Name",
    f"Get-ChildItem {D} | Measure-Object", f"Get-Content {F} | Select-String x",
    f"Get-ChildItem {D} | Format-Table", f"cat {F} | findstr x",
    f"find .claude/skills -name '*.mjs' | sort | head -5",
    f"node {F} --list 2>&1 | less",
]


@pytest.mark.parametrize("cmd", PIPE_ALLOWED)
def test_read_only_filters_after_skills_are_allowed(world, cmd):
    d = _deny(world, cmd)
    assert d.allowed, f"{cmd}：{d.rule} {d.reason}"


@pytest.mark.parametrize("cmd", [
    f"echo $(cat {F})", f"rm $(ls {D})", f"cat `ls {D}`",
    f"cat <(ls {D})", f"rm $(find .claude/skills -name x)",
    f"echo {{ cat {F}; }}", f"( cat {F} ) | rm x", f"x=$(cat {F}); rm $x",
])
def test_subshell_wrappers_around_skills_output_are_denied(world, cmd):
    """`$(...)`、反引號、`<(...)`、群組：整則停用 skills 例外。"""
    assert not _deny(world, cmd).allowed, cmd


def test_absolute_skills_path_inside_a_subshell_is_denied_too(world):
    f = f"{_p(world['ws'])}/{F}"
    assert not _deny(world, f"rm $(cat {f})").allowed
    assert not _deny(world, f"(cat {f})").allowed


# ── B 事件 cwd 在 .claude／.ssh／.gnupg 裡 ─────────────────────

def _bad_cwds(world):
    ws = world["ws"]
    return [ws / ".claude" / "skills" / "manual", ws / ".claude",
            ws / ".claude" / "skills", world["home"] / ".ssh",
            world["home"] / ".gnupg", world["home"] / ".claude"]


@pytest.mark.parametrize("tool, payload", [
    ("Write", {"file_path": "x.md", "content": "a"}),
    ("Write", {"file_path": "tools/a.mjs", "content": "a"}),
    ("Write", {"file_path": "../../settings.json", "content": "a"}),
    ("Edit", {"file_path": "SKILL.md", "old_string": "a", "new_string": "b"}),
    ("MultiEdit", {"file_path": "../../hooks/a", "edits": []}),
    ("NotebookEdit", {"notebook_path": "n.ipynb"}),
    ("Grep", {"pattern": "x"}),
    ("Grep", {"pattern": "x", "path": ".."}),
    ("Grep", {"pattern": "x", "path": "../.."}),
    ("Grep", {"pattern": "x", "glob": "*.md"}),
    ("Glob", {"pattern": "*.md"}),
    ("Glob", {"pattern": "../../*.json"}),
    ("Glob", {"pattern": "*.md", "path": "."}),
    ("Read", {"file_path": "SKILL.md"}),
    ("Read", {"file_path": "../../settings.json"}),
])
def test_relative_paths_are_denied_when_event_cwd_is_sensitive(world, tool,
                                                               payload):
    for cwd in _bad_cwds(world):
        d = check_tool(tool, payload, _at(world, cwd))
        assert not d.allowed, (tool, payload, cwd)


def test_absolute_paths_still_follow_the_existing_rules_in_a_sensitive_cwd(
        world):
    ctx = _at(world, world["ws"] / ".claude" / "skills" / "manual")
    web = _p(world["web"])
    # 寫 repo 內的絕對路徑照放行，repo 外與 .claude 照擋（固定 cwd 規則）
    assert check_tool("Write", {"file_path": f"{web}/a.md"}, ctx).allowed
    assert not check_tool("Write", {"file_path": _p(world["ws"] / "a.md")},
                          ctx).allowed
    assert not check_tool(
        "Write", {"file_path": _p(world["ws"] / ".claude" / "settings.json")},
        ctx).allowed
    # 搜尋型工具：給絕對 path 就放行；Glob 的絕對 pattern 也行
    assert check_tool("Grep", {"pattern": "x", "path": web}, ctx).allowed
    assert check_tool("Grep", {"pattern": "x", "path": web, "glob": "*.ts"},
                      ctx).allowed
    assert check_tool("Glob", {"pattern": f"{web}/**/*.ts"}, ctx).allowed
    assert check_tool("Glob", {"pattern": "*.ts", "path": web}, ctx).allowed
    assert not check_tool("Grep", {"pattern": "x",
                                   "path": _p(world["ws"] / ".claude")},
                          ctx).allowed


def test_normal_event_cwd_does_not_change_the_write_rules(world):
    """事件 cwd 不在敏感目錄時，寫入仍用固定 cwd 解析（沒放寬也沒收緊）。"""
    for cwd in (world["ws"], world["web"], world["web"] / "sub"):
        ctx = _at(world, cwd)
        assert check_tool("Write", {"file_path": "new.txt"}, ctx).allowed
        assert check_tool("Grep", {"pattern": "x"}, ctx).allowed
        assert check_tool("Glob", {"pattern": "*.md"}, ctx).allowed
        assert not check_tool("Write", {"file_path": ".claude/a"}, ctx).allowed
        assert not check_tool("Write", {"file_path": "../x.txt"}, ctx).allowed


# ── C 白名單漏網 ──────────────────────────────────────────────

LEAKS = [
    f"sed -n -e 1p -e '1e git push' {F}",
    f"sed -n -e 1p -e 2e.id {F}",
    f"sed -n --expression=1p --expression='1e id' {F}",
    f"sed -n --expression 1p -e 'w out' {F}",
    f"sed -n -e1p -e'1e id' {F}",
    f"sed -n -f script.sed {F}", f"sed -n --file=script.sed {F}",
    f"sed -n '1e git push' {F}", f"sed -n '1p;1e id' {F}",
    f"sed -n 'w out.txt' {F}", f"sed -n '1w out.txt' {F}",
    f"sed -n -i 1p {F}", f"sed -ni 1p {F}", f"sed -n 1p {F} --in-place",
    f"sed -n -e 1p {F} -f s.sed", f"sed 1p {F}",
    f"cat p.txt | less -o{F}", f"cat p.txt | less -o {F}",
    f"cat p.txt | less --log-file={F}", f"cat p.txt | less --log-file {F}",
    f"cat p.txt | less -O {F}", f"cat p.txt | less -O{F}",
    f"less -o{D}/a.mjs x", f"less --log-file={D}/a.mjs x",
    f"head -o{F} x", f"tail --output={F} x", f"wc -o {F}",
    f"cat -o {F}", f"file -o{F} x",
    f"node --print=1 {F}", f"node --eval=1 {F}", f"node --print 1 {F}",
    f"node -e 1 {F}", f"node -p 1 {F}", f"node --eval 1 {F}",
    f"rg --pre ./evil.sh x {D}", f"rg --pre bash x {D}",
    f"rg --pre=./evil.sh x {D}", f"rg --pre-glob '*.md' x .claude/skills",
    f"rg --pre-glob=*.md x .claude/skills",
]


@pytest.mark.parametrize("cmd", LEAKS)
def test_whitelist_leaks_are_closed(world, cmd):
    d = _deny(world, cmd)
    assert not d.allowed, cmd


# ── D `-o` 依指令頭判斷 ───────────────────────────────────────

D_ALLOWED = [
    f"grep -o featureKey {D}/SKILL.md",
    f"grep -n -o featureKey {D}/SKILL.md",
    f"grep -on featureKey {D}/SKILL.md",
    f"rg -o featureKey {D}/SKILL.md", f"egrep -o a {D}/SKILL.md",
    f"fgrep -o a {D}/SKILL.md", "ls -o .claude/skills", "ls -lo .claude/skills",
    "find .claude/skills -name a -o -name b",
    f"sed -n -e 1p -e 5p {F}", f"sed -n --expression=1p {F}",
    f"sed -n -e 1,5p {F}", f"sed -n 1,5p {F} p.txt",
    f"sed -n '$p' {F}", f"sed -n 5q {F}",
    f"rg x {D} --json", f"rg --files .claude/skills",
]


@pytest.mark.parametrize("cmd", D_ALLOWED)
def test_dash_o_is_judged_by_the_command_not_blindly(world, cmd):
    d = _deny(world, cmd)
    assert d.allowed, f"{cmd}：{d.rule} {d.reason}"


# ── 真實樣態（事件 cwd 工作區根、run cwd 子 repo、帶中文 description）─────

def _hook(world, cmd, cwd=None, tool="Bash", ti=None):
    run = world["tmp"] / "hook-run2"
    run.mkdir(exist_ok=True)
    (run / "guard.json").write_text(json.dumps(world["ctx"].to_dict()),
                                    encoding="utf-8")
    hook = (Path(__file__).resolve().parents[1] / "chatroom_runner" / "hooks"
            / "pretooluse.py")
    env = {k: v for k, v in os.environ.items()
           if k not in ("PYTHONUTF8", "PYTHONIOENCODING")}
    env["CHATROOM_RUNNER_RUN_DIR"] = str(run)
    tool_input = ti or {"command": cmd, "description": "上傳 操作手冊 PDF 👀"}
    ev = {"tool_name": tool, "tool_input": tool_input,
          "cwd": str(cwd or world["ws"])}
    return subprocess.run([sys.executable, str(hook)], capture_output=True,
                          input=json.dumps(ev, ensure_ascii=False).encode(),
                          env=env, timeout=120)


def test_real_usage_patterns_still_exit_zero(world):
    ws = _p(world["ws"])
    cmds = [
        f"cd {ws} && node {F} --env dev --upload --assistant abc123 "
        "--feature featKey --file web/docs/manual-src/chemical/x/x.pdf "
        "--yes 2>&1 | tail -20",
        f'cd "{ws}" && uv run .claude/skills/jsai-explainer/tools/html-to-pdf.py '
        '--html "web/docs/a.html" --out "web/docs/a.pdf"',
        f"cat {D}/SKILL.md | head -40",
        f'grep -n -o "featureKey" {D}/SKILL.md',
    ]
    for cmd in cmds:
        proc = _hook(world, cmd, cwd=world["web"])
        assert proc.returncode == 0, (cmd, proc.stderr.decode("utf-8",
                                                              "replace"))
        proc = _hook(world, cmd, cwd=world["ws"])
        assert proc.returncode == 0, (cmd, proc.stderr.decode("utf-8",
                                                              "replace"))
    proc = _hook(world, "", tool="Read",
                 ti={"file_path": f"{ws}/{D}/SKILL.md"})
    assert proc.returncode == 0, proc.stderr.decode("utf-8", "replace")
    proc = _hook(world, "", tool="Read", ti={"file_path": f"{D}/SKILL.md"})
    assert proc.returncode == 0, proc.stderr.decode("utf-8", "replace")


def test_real_usage_denials_through_the_hook(world):
    for cmd in (f"ls {D} | xargs rm", f"cat {F} | sh",
                f"Get-ChildItem {D} | Remove-Item"):
        proc = _hook(world, cmd)
        assert proc.returncode == 2
        assert "唯讀過濾指令" in proc.stderr.decode("utf-8")
    proc = _hook(world, "", tool="Write", cwd=world["ws"] / D,
                 ti={"file_path": "x.md", "content": "a"})
    assert proc.returncode == 2
    proc = _hook(world, "", tool="Grep", cwd=world["ws"] / D,
                 ti={"pattern": "x"})
    assert proc.returncode == 2
