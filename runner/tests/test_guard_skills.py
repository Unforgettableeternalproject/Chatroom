"""`.claude/skills/` 的唯讀例外（guard 的三處敏感目錄檢查共用一個 helper）。

放行：允許根目錄（repo 與 skill 目錄）底下 `.claude/skills/` 的**讀取**與
**在 shell 指令中引用**。維持封鎖：任何 `.claude` 的寫入、`.claude` 的其餘
一切、家目錄的 `~/.claude`、執行器自己的目錄，以及 `.ssh`／`.gnupg`。
"""

from __future__ import annotations

import os

import pytest

from chatroom_runner.guard import GuardContext, check_command, check_tool

SKILLS_REASON_HINT = ".claude/skills/"


@pytest.fixture
def world(tmp_path):
    """工作區 `ws/`（放 skill 目錄）底下有一個子 repo `ws/web`（cwd）。"""
    ws = tmp_path / "ws"
    web = ws / "web"
    tool = ws / ".claude" / "skills" / "manual" / "tools"
    tool.mkdir(parents=True)
    web.mkdir(parents=True)
    (tool / "make.mjs").write_text("// tool\n", encoding="utf-8")
    (ws / ".claude" / "settings.json").write_text("{}", encoding="utf-8")
    (ws / ".claude" / "hooks").mkdir()
    # repo 自己的 skills
    own = web / ".claude" / "skills" / "mine"
    own.mkdir(parents=True)
    (own / "run.py").write_text("print(1)\n", encoding="utf-8")
    home = tmp_path / "home"
    (home / ".claude" / "skills" / "g").mkdir(parents=True)
    (home / ".ssh").mkdir()
    (home / ".gnupg").mkdir()
    state = tmp_path / "runner-state"
    (state / "claude-config" / "skills").mkdir(parents=True)
    ctx = GuardContext(cwd=web, repo_roots=[web], skill_dirs=[ws],
                       allowed_branches=["feature/*"],
                       allowed_domains=["github.com"],
                       protected_paths=[state, state / "claude-config"])
    return {"ctx": ctx, "ws": ws, "web": web, "home": home, "state": state,
            "tmp": tmp_path}


def _p(path) -> str:
    return str(path).replace("\\", "/")


# ── 放行 ────────────────────────────────────────────────────────

def test_read_skill_tool_under_skill_dir(world):
    f = world["ws"] / ".claude" / "skills" / "manual" / "tools" / "make.mjs"
    for tool, payload in (("Read", {"file_path": _p(f)}),
                          ("Glob", {"path": _p(f.parent), "pattern": "*"}),
                          ("Grep", {"pattern": "x", "path": _p(f.parent)})):
        assert check_tool(tool, payload, world["ctx"]).allowed, tool


def test_read_skill_under_repo_relative_to_cwd(world):
    d = check_tool("Read", {"file_path": ".claude/skills/mine/run.py"},
                   world["ctx"])
    assert d.allowed, d.reason


def test_glob_pattern_inside_skills_is_allowed(world):
    d = check_tool("Glob", {"path": _p(world["ws"] / ".claude" / "skills"),
                            "pattern": "*/tools/*.mjs"}, world["ctx"])
    assert d.allowed, d.reason
    d = check_tool("Glob", {"pattern": ".claude/skills/*/run.py"},
                   world["ctx"])
    assert d.allowed, d.reason


@pytest.mark.parametrize("command", [
    "node {ws}/.claude/skills/manual/tools/make.mjs --out out.pdf",
    "node {ws}\\.claude\\skills\\manual\\tools\\make.mjs",
    "node {ws}/.CLAUDE/Skills/manual/tools/make.mjs",
    "python .claude/skills/mine/run.py",
    "node ../.claude/skills/manual/tools/make.mjs",
    "node ../.claude/skills/manual/tools/make.mjs 2>",
    "Get-Content {ws}/.claude/skills/manual/tools/make.mjs",
    "cat .claude/skills/mine/run.py",
    "ls .claude/skills",
])
def test_shell_may_reference_skills_under_allowed_roots(world, command):
    cmd = command.format(ws=_p(world["ws"]))
    d = check_command(cmd, world["ctx"])
    assert d.allowed, f"{cmd}：{d.rule} {d.reason}"


@pytest.mark.skipif(os.name != "nt", reason="Git Bash 的 /c/ 寫法只在 Windows")
def test_git_bash_drive_form_is_understood(world):
    p = _p(world["ws"] / ".claude" / "skills" / "manual" / "tools"
           / "make.mjs")
    msys = "/" + p[0].lower() + p[2:]
    assert check_command(f"node {msys}", world["ctx"]).allowed
    assert check_tool("Read", {"file_path": msys}, world["ctx"]).allowed
    # 同樣的寫法指到 settings.json 仍然擋
    s = "/" + p[0].lower() + _p(world["ws"] / ".claude" / "settings.json")[2:]
    assert not check_command(f"cat {s}", world["ctx"]).allowed
    assert not check_tool("Read", {"file_path": s}, world["ctx"]).allowed


# ── 封鎖：寫入 ──────────────────────────────────────────────────

@pytest.mark.parametrize("tool, field", [
    ("Write", "file_path"), ("Edit", "file_path"),
    ("MultiEdit", "file_path"), ("NotebookEdit", "notebook_path")])
def test_writes_into_skills_are_still_denied(world, tool, field):
    for target in (world["web"] / ".claude" / "skills" / "mine" / "new.py",
                   world["ws"] / ".claude" / "skills" / "manual" / "x.md"):
        d = check_tool(tool, {field: _p(target)}, world["ctx"])
        assert not d.allowed, f"{tool} {target}"
        assert d.rule in ("path_sensitive_dir", "path_outside_cwd")
    d = check_tool(tool, {field: ".claude/skills/mine/new.py"}, world["ctx"])
    assert not d.allowed and d.rule == "path_sensitive_dir"
    assert "唯讀" in d.reason and "這是系統限制" in d.reason


@pytest.mark.parametrize("command", [
    "cp x.txt .claude/skills/mine/x.txt",
    "Remove-Item .claude/skills/mine/run.py",
    "Set-Content .claude/skills/mine/run.py hi",
    "echo hi > .claude/skills/mine/run.py",
    "echo hi >> .claude/skills/mine/run.py",
    "mv .claude/skills/mine/run.py ..",
    "mkdir .claude/skills/new",
    "tee .claude/skills/mine/run.py",
])
def test_shell_writes_into_skills_are_denied(world, command):
    d = check_command(command, world["ctx"])
    assert not d.allowed, command
    assert d.rule == "path_sensitive_dir"


# ── 封鎖：skills 以外的 .claude、穿越、家目錄 ──────────────────

def test_other_claude_content_is_denied(world):
    ws = _p(world["ws"])
    for raw in (f"{ws}/.claude/settings.json", f"{ws}/.claude/settings.local.json",
                f"{ws}/.claude/hooks/x.py", f"{ws}/.claude",
                ".claude/settings.json", ".claude"):
        d = check_tool("Read", {"file_path": raw}, world["ctx"])
        assert not d.allowed and d.rule == "read_sensitive_dir", raw
        d = check_command(f"cat {raw}", world["ctx"])
        assert not d.allowed and d.rule == "path_sensitive_dir", raw
        d = check_command(f"node {raw}", world["ctx"])
        assert not d.allowed, raw


@pytest.mark.parametrize("raw", [
    ".claude/skills/../settings.json",
    ".claude/skills/mine/../../settings.json",
    ".claude\\skills\\..\\settings.json",
    ".claude/SKILLS/../Settings.json",
    "../.claude/skills/../settings.json",
    ".claude/skills/*/../../settings.json",
])
def test_dotdot_traversal_out_of_skills_is_denied(world, raw):
    d = check_tool("Read", {"file_path": raw}, world["ctx"])
    assert not d.allowed, raw
    d = check_command(f"cat {raw}", world["ctx"])
    assert not d.allowed, raw
    d = check_command(f"node {raw}", world["ctx"])
    assert not d.allowed, raw


def test_nested_sensitive_dirs_inside_skills_are_denied(world):
    for raw in (".claude/skills/mine/.ssh/id", ".claude/skills/x/.claude/a",
                ".claude/skills/x/.gnupg/a"):
        assert not check_tool("Read", {"file_path": raw}, world["ctx"]).allowed
        assert not check_command(f"cat {raw}", world["ctx"]).allowed


def test_home_claude_skills_are_denied(world):
    home = world["home"]
    for raw in (_p(home / ".claude" / "skills" / "g" / "SKILL.md"),
                _p(home / ".claude" / "skills"),
                "~/.claude/skills", "~/.claude/skills/g/SKILL.md",
                "$HOME/.claude/skills/g", "%USERPROFILE%\\.claude\\skills",
                "$env:USERPROFILE/.claude/skills"):
        d = check_tool("Read", {"file_path": raw}, world["ctx"])
        assert not d.allowed, raw
        d = check_command(f"cat {raw}", world["ctx"])
        assert not d.allowed, raw
        d = check_command(f"node {raw}", world["ctx"])
        assert not d.allowed, raw


def test_runner_own_claude_config_is_denied(world):
    cfg = world["state"] / "claude-config" / "skills"
    assert not check_tool("Read", {"file_path": _p(cfg)}, world["ctx"]).allowed
    # （shell 指令從來不比對 protected_paths，這次沒動；Read 工具那一層照擋）
    # 就算設定目錄剛好被當成 skill 目錄，也不能因此放行
    ctx = GuardContext(cwd=world["web"], repo_roots=[world["web"]],
                       skill_dirs=[world["state"]],
                       protected_paths=[world["state"]])
    # claude-config 底下沒有 `.claude` 這一段，所以例外根本不成立
    assert not check_tool("Read", {"file_path": _p(cfg)}, ctx).allowed


def test_skills_outside_every_allowed_root_are_denied(world):
    other = world["tmp"] / "elsewhere" / ".claude" / "skills" / "z"
    other.mkdir(parents=True)
    raw = _p(other / "t.py")
    assert not check_tool("Read", {"file_path": raw}, world["ctx"]).allowed
    assert not check_command(f"python {raw}", world["ctx"]).allowed


def test_without_skill_dirs_the_parent_skills_are_not_readable(world):
    ctx = GuardContext(cwd=world["web"], repo_roots=[world["web"]])
    f = _p(world["ws"] / ".claude" / "skills" / "manual" / "tools" / "make.mjs")
    assert not check_tool("Read", {"file_path": f}, ctx).allowed
    assert not check_command(f"node {f}", ctx).allowed


# ── 指令裡有 cd：相對路徑無法可靠判定，寧可拒絕 ────────────────

def test_relative_skills_path_after_cd_is_denied(world):
    for cmd in ("cd .. && node .claude/skills/manual/tools/make.mjs",
                "Set-Location ..; python .claude/skills/mine/run.py",
                "cd src && cat .claude/skills/mine/run.py"):
        d = check_command(cmd, world["ctx"])
        assert not d.allowed, cmd
        assert "唯讀" in d.reason


def test_absolute_skills_path_after_cd_is_allowed(world):
    f = _p(world["ws"] / ".claude" / "skills" / "manual" / "tools" / "make.mjs")
    d = check_command(f"cd {_p(world['web'])} && node {f}", world["ctx"])
    assert d.allowed, d.reason


# ── .ssh／.gnupg 完全不變 ───────────────────────────────────────

def test_ssh_and_gnupg_are_unchanged(world):
    ws = _p(world["ws"])
    for raw in (f"{ws}/.ssh/id_x", f"{ws}/.gnupg/pubring.kbx",
                ".ssh/config", ".gnupg/x", "~/.ssh/known_hosts",
                f"{ws}/.claude/skills/.ssh/x"):
        d = check_tool("Read", {"file_path": raw}, world["ctx"])
        assert not d.allowed, raw
        d = check_command(f"cat {raw}", world["ctx"])
        assert not d.allowed, raw
        d = check_tool("Write", {"file_path": raw}, world["ctx"])
        assert not d.allowed, raw


def test_dotenv_inside_skills_is_still_denied(world):
    d = check_tool("Read", {"file_path": ".claude/skills/mine/.env"},
                   world["ctx"])
    assert not d.allowed and d.rule == "read_sensitive"
    d = check_command("cat .claude/skills/mine/.env", world["ctx"])
    assert not d.allowed and d.rule == "path_sensitive"


def test_guard_context_roundtrips_skill_dirs(world):
    ctx = GuardContext.from_dict(world["ctx"].to_dict())
    assert ctx.skill_dirs == world["ctx"].skill_dirs
    assert GuardContext.from_dict({"cwd": "."}).skill_dirs == []
