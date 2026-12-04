"""`.claude/skills/` 的唯讀例外（guard 的三處敏感目錄檢查共用一個 helper）。

放行：允許根目錄（repo 與 skill 目錄）底下 `.claude/skills/` 的**讀取**與
**在 shell 指令中引用**。維持封鎖：任何 `.claude` 的寫入、`.claude` 的其餘
一切、家目錄的 `~/.claude`、執行器自己的目錄，以及 `.ssh`／`.gnupg`。
"""

from __future__ import annotations

import os

import pytest

from chatroom_runner.guard import (GuardContext, apply_event_cwd,
                                   check_command, check_tool)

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
    ex = ws / ".claude" / "skills" / "jsai-explainer" / "tools"
    ex.mkdir(parents=True)
    (ex / "h.py").write_text("print(1)\n", encoding="utf-8")
    (ws / ".claude" / "skills" / "jsai-explainer" / "SKILL.md").write_text(
        "# s\n", encoding="utf-8")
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
    assert d.rule in ("path_sensitive_dir", "skills_not_readonly")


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


# ── 指令裡的 `cd <字面路徑>`（真實 run 的寫法，樣態 a～d）──────────
# 事件 cwd＝「呼叫當下」shell 的目錄（官方文件：cwd follows Claude，cd 之後
# 就是新目錄），所以 c、d 靠事件 cwd 解析。guard.json 的固定 cwd 只管寫入範圍

def _at(world, cwd):
    """模擬 hook：事件 cwd 設成 ``cwd``。"""
    ctx = world["ctx"]
    apply_event_cwd(ctx, str(cwd))
    return ctx


def _tool(world, name):
    return _p(world["ws"] / ".claude" / "skills" / name)


def test_pattern_a_cd_to_skill_root_then_relative_node(world):
    """a. `cd <根> && node .claude/skills/... --list 2>&1 | tail -20`"""
    ws = _p(world["ws"])
    ctx = _at(world, world["web"])
    msys = (("/" + ws[0].lower() + ws[2:]) if os.name == "nt" else ws)
    for root in (msys, ws, f'"{ws}"', ws.replace("/", "\\")):
        cmd = (f"cd {root} && node .claude/skills/manual/tools/make.mjs "
               "--env dev --list 2>&1 | tail -20")
        d = check_command(cmd, ctx)
        assert d.allowed, f"{cmd}：{d.rule} {d.reason}"
    d = check_command(f"cd {ws}; node .claude/skills/manual/tools/make.mjs",
                      ctx)
    assert d.allowed, d.reason


def test_pattern_b_cd_then_uv_run_with_relative_args(world):
    """b. `cd "<根>" && uv run .claude/skills/x/tools/a.py --html "web/docs/.."`"""
    ws = _p(world["ws"])
    d = check_command(
        f'cd "{ws}" && uv run .claude/skills/jsai-explainer/tools/h.py '
        '--html "web/docs/a.html" --out "out/b.pdf"', _at(world, world["web"]))
    assert d.allowed, d.reason


def test_pattern_c_no_cd_uses_event_cwd(world):
    """c. 前一次呼叫已 cd 過：事件 cwd 是 skill 根，指令裡沒有 cd。"""
    ctx = _at(world, world["ws"])
    d = check_command(
        "node .claude/skills/manual/tools/make.mjs --env dev --list", ctx)
    assert d.allowed, d.reason
    # 同一個相對路徑，事件 cwd 在 repo 裡時指的是 web/.claude/skills（也在根下）
    ctx = _at(world, world["web"])
    assert check_command("python .claude/skills/mine/run.py", ctx).allowed
    # 事件 cwd 不能放寬寫入：固定 cwd 之外照樣寫不進去
    _at(world, world["ws"])
    d = check_tool("Write", {"file_path": _p(world["ws"] / "new.txt")},
                   world["ctx"])
    assert not d.allowed and d.rule == "path_outside_cwd"
    d = check_tool("Write", {"file_path": ".claude/skills/manual/x.md"},
                   world["ctx"])
    assert not d.allowed


def test_pattern_d_cd_into_skill_dir_is_denied_with_guidance(world):
    """d. `cd <根>/.claude/skills/x && ls && grep …`：cd 進 .claude 一律拒絕。

    cd 之後的相對路徑（`../../settings.json`）字面沒有 .claude，後面沒人查得到，
    所以入口直接關掉。改用絕對路徑、從工作區根的相對路徑，或 Read 工具。
    """
    skill = _tool(world, "jsai-explainer")
    ctx = _at(world, world["web"])
    d = check_command(f'cd {skill} && ls && grep -n "x" SKILL.md', ctx)
    assert not d.allowed and d.rule == "cd_into_claude"
    assert "不要 cd 進 .claude" in d.reason
    assert "絕對路徑" in d.reason and "Read" in d.reason
    assert not check_command(f"cd {skill}/tools; cat h.py", ctx).allowed
    # 替代寫法放行：絕對路徑、從根的相對路徑、Read 工具
    ctx = _at(world, world["ws"])
    for cmd in (f'ls {skill}', f'grep -n "x" {skill}/SKILL.md',
                f"head -5 {skill}/tools/h.py", f"tail -3 {skill}/tools/h.py",
                f"cat {skill}/SKILL.md",
                f"sed -n '1,60p' {skill}/tools/h.py",
                "ls .claude/skills", "cat .claude/skills/jsai-explainer/SKILL.md",
                "sed -n '1,60p' .claude/skills/jsai-explainer/tools/h.py",
                "find .claude/skills -name '*.py'"):
        d = check_command(cmd, ctx)
        assert d.allowed, f"{cmd}：{d.rule} {d.reason}"
    assert check_tool("Read", {"file_path": f"{skill}/SKILL.md"}, ctx).allowed
    assert check_tool("Read", {"file_path": ".claude/skills/jsai-explainer/"
                                            "SKILL.md"}, ctx).allowed


def test_write_commands_inside_skills_stay_denied_after_cd(world):
    skill = _tool(world, "jsai-explainer")
    ctx = _at(world, world["web"])
    for cmd in (f"cd {skill} && rm SKILL.md",
                f"cd {skill} && cp SKILL.md y.md",
                f"cd {skill} && echo hi > SKILL.md",
                f"cd {skill} && sed -i s/a/b/ SKILL.md",
                f"cd {skill} && sed -n -i s/a/b/ SKILL.md",
                f"cd {skill} && tee SKILL.md"):
        d = check_command(cmd, ctx)
        assert not d.allowed, cmd


def test_event_cwd_unknown_keeps_relative_skills_denied_with_guidance(world):
    ctx = world["ctx"]
    ctx.event_cwd = None
    ctx.shell_cwd_known = False
    for cmd in ("node .claude/skills/manual/tools/make.mjs",
                "cat .claude/skills/mine/run.py"):
        d = check_command(cmd, ctx)
        assert not d.allowed, cmd
        assert "絕對路徑" in d.reason and "同一行" in d.reason
    # 絕對路徑與「同一行的 cd」不受影響
    f = _p(world["ws"] / ".claude" / "skills" / "manual" / "tools" / "make.mjs")
    assert check_command(f"node {f}", ctx).allowed
    assert check_command(f"cd {_p(world['ws'])} && node .claude/skills/"
                         "manual/tools/make.mjs", ctx).allowed


def test_apply_event_cwd_rejects_unusable_values(world):
    ctx = world["ctx"]
    for bad in (None, "", "relative/dir", "~/x", "$HOME", 12):
        apply_event_cwd(ctx, bad)
        assert ctx.shell_cwd_known is False and ctx.event_cwd is None, bad
    apply_event_cwd(ctx, str(world["ws"]))
    assert ctx.shell_cwd_known and ctx.event_cwd == world["ws"].resolve()


def test_cd_outside_allowed_roots_then_relative_skills_is_denied(world):
    elsewhere = world["tmp"] / "elsewhere"
    (elsewhere / ".claude" / "skills" / "z").mkdir(parents=True)
    for target in (elsewhere, world["tmp"]):
        d = check_command(
            f"cd {_p(target)} && node .claude/skills/z/t.mjs",
            _at(world, world["web"]))
        assert not d.allowed, target
    # 事件 cwd 本身就在允許根之外
    assert not check_command("node .claude/skills/z/t.mjs",
                             _at(world, elsewhere)).allowed


def test_cd_into_dot_claude_then_bare_names_is_denied(world):
    ctx = _at(world, world["web"])
    ws = _p(world["ws"])
    for cmd in (f"cd {ws}/.claude && cat settings.json",
                "cd ../.claude && cat settings.json",
                f"cd {ws}/.claude; ls"):
        d = check_command(cmd, ctx)
        assert not d.allowed, cmd
        assert d.rule in ("path_sensitive_dir", "cd_into_claude")


def test_cd_into_skill_dir_then_dotdot_escape_is_denied(world):
    skill = _tool(world, "manual")
    ctx = _at(world, world["web"])
    for cmd in (f"cd {skill} && cat ../../settings.json",
                f"cd {skill}/tools && cat ../../../settings.json",
                f"cd {skill} && cat ../../hooks/x.py",
                f"cd {skill} && node ../../settings.json",
                f"cd {skill} && cat ../../../.claude/settings.json",
                f"cd {skill} && ls .."):
        d = check_command(cmd, ctx)
        assert not d.allowed and d.rule == "cd_into_claude", cmd
    assert not check_command(f"cd {skill} && ls ../..", ctx).allowed


def test_cd_to_unresolvable_target_is_denied(world):
    ctx = _at(world, world["web"])
    for target in ("$HOME", "~", "~/proj", "$(pwd)/..", "%USERPROFILE%",
                   "`pwd`", "$env:USERPROFILE", ".claude/sk*", "/nonexistent/x",
                   "-", ""):
        d = check_command(f"cd {target} && node .claude/skills/x/t.mjs", ctx)
        assert not d.allowed, target


def test_chained_cd_is_tracked_accurately(world):
    ws = _p(world["ws"])
    ctx = _at(world, world["web"])
    # 追蹤得準：回到 skill 根再 cd 到上一層（tmp，不在任何允許根）→ 拒絕
    d = check_command(f"cd {ws} && cd .. && node .claude/skills/x/t.mjs", ctx)
    assert not d.allowed
    # 追蹤得準：cd 兩次後仍在允許根 → 放行
    d = check_command(f"cd {ws}/web && cd .. && node .claude/skills/manual/"
                      "tools/make.mjs", ctx)
    assert d.allowed, d.reason


def test_untrackable_cd_forms_keep_relative_skills_denied(world):
    ws = _p(world["ws"])
    ctx = _at(world, world["web"])
    for cmd in (f"pushd {ws} && node .claude/skills/manual/tools/make.mjs",
                f"cd {ws} || node .claude/skills/manual/tools/make.mjs",
                f"cd {ws} | node .claude/skills/manual/tools/make.mjs",
                f"cd {ws} & node .claude/skills/manual/tools/make.mjs",
                f"(cd {ws} && node .claude/skills/manual/tools/make.mjs)",
                f"true || cd {ws} && node .claude/skills/manual/tools/make.mjs",
                f"cd {ws} ||\nnode .claude/skills/manual/tools/make.mjs",
                f"cd {ws} && popd && node .claude/skills/manual/tools/"
                "make.mjs"):
        d = check_command(cmd, ctx)
        assert not d.allowed, cmd


def test_powershell_cd_forms(world):
    ws = _p(world["ws"])
    ctx = _at(world, world["web"])
    for cmd in (f"Set-Location {ws}; node .claude/skills/manual/tools/make.mjs",
                f"sl '{ws}'; node .claude/skills/manual/tools/make.mjs",
                f"Set-Location -Path {ws} && node .claude/skills/manual/tools/"
                "make.mjs",
                f"cd -LiteralPath \"{ws}\"; node .claude/skills/manual/tools/"
                "make.mjs"):
        d = check_command(cmd, ctx)
        assert d.allowed, f"{cmd}：{d.rule}"
    assert not check_command("Set-Location ..; Get-Content .claude/settings.json",
                             _at(world, world["web"])).allowed


def test_other_rules_still_apply_after_cd(world):
    ws = _p(world["ws"])
    ctx = _at(world, world["web"])
    for cmd in (f"cd {ws} && git push", f"cd {ws} && node -e 'x'",
                f"cd {ws} && cat .claude/skills/mine/.env",
                f"cd {ws} && cat .ssh/id_x"):
        assert not check_command(cmd, ctx).allowed, cmd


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


# ── 真實管線：hook 子行程把事件 cwd 交給 guard ──────────────────

def _hook(world, event: dict):
    import json
    import subprocess
    import sys
    from pathlib import Path
    run = world["tmp"] / "hook-run"
    run.mkdir(exist_ok=True)
    (run / "guard.json").write_text(json.dumps(world["ctx"].to_dict()),
                                    encoding="utf-8")
    hook = (Path(__file__).resolve().parents[1] / "chatroom_runner" / "hooks"
            / "pretooluse.py")
    env = {k: v for k, v in os.environ.items()
           if k not in ("PYTHONUTF8", "PYTHONIOENCODING")}
    env["CHATROOM_RUNNER_RUN_DIR"] = str(run)
    proc = subprocess.run([sys.executable, str(hook)], capture_output=True,
                          input=json.dumps(event, ensure_ascii=False).encode(),
                          env=env)
    return proc, run


def test_hook_passes_event_cwd_to_the_guard(world):
    cmd = "node .claude/skills/manual/tools/make.mjs --list"
    proc, run = _hook(world, {"tool_name": "Bash", "cwd": str(world["ws"]),
                              "tool_input": {"command": cmd,
                                             "description": "列出 手冊"}})
    assert proc.returncode == 0, proc.stderr.decode("utf-8", "replace")
    assert '"cwd"' in (run / "tool.log").read_text(encoding="utf-8")


def test_hook_without_event_cwd_denies_relative_skills_with_guidance(world):
    cmd = "node .claude/skills/manual/tools/make.mjs --list"
    proc, _ = _hook(world, {"tool_name": "Bash",
                            "tool_input": {"command": cmd}})
    assert proc.returncode == 2
    err = proc.stderr.decode("utf-8")
    assert "絕對路徑" in err and "同一行" in err


def test_hook_event_cwd_outside_roots_is_denied(world):
    cmd = "node .claude/skills/manual/tools/make.mjs --list"
    proc, _ = _hook(world, {"tool_name": "Bash", "cwd": str(world["tmp"]),
                            "tool_input": {"command": cmd}})
    assert proc.returncode == 2
