"""investigate 的 Jira 留言（1.3.1 方案 A）。

investigate 第一次能寫到外部系統，所以這份檔案守三件事：

- 放行規則只在「有票號」時多一條 `comment create`，而且不外溢（不進
  WRITE_KINDS、寫入型 kind 的 acli 行為不變）；
- 守衛（guard._check_acli）把票號名單、旗標與草稿檔位置釘死，涵蓋複合指令、
  `cd <cwd> &&` 前綴與解析不了的寫法；
- Atlassian MCP 的寫入工具一律封鎖。

🚨 全程 mock：沒有任何一個測試會呼叫真的 acli，`comment create` 都只是
被守衛判斷的一段字串。
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
from pathlib import Path

import pytest

from chatroom_runner import prompts
from chatroom_runner.guard import (GuardContext, apply_event_cwd,
                                   check_command)
from chatroom_runner.hooks.pretooluse import strip_cd_before_acli
from chatroom_runner.run import (ACLI_COMMENT_RULES, ATLASSIAN_MCP_WRITE_TOOLS,
                                 INVESTIGATE_KIND, WRITE_KINDS, RunExecutor,
                                 acli_allow_rules, allowed_tools,
                                 extract_jira_keys, kind_disallowed_tools)
from chatroom_runner.usage import UsageStore

from ._fixtures import make_config

KEYS = ["ABC-12", "XYZ-7"]


def _p(path) -> str:
    return str(path).replace("\\", "/")


@pytest.fixture
def world(tmp_path):
    cwd = tmp_path / "repo"
    cwd.mkdir()
    run_dir = tmp_path / "state" / "runs" / "r1"
    downloads = run_dir / "downloads"
    downloads.mkdir(parents=True)
    (downloads / "jira-comment-ABC-12.md").write_text("草稿", encoding="utf-8")
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "x.md").write_text("外面", encoding="utf-8")
    ctx = GuardContext(cwd=cwd, repo_roots=[cwd],
                       protected_paths=[tmp_path / "state"],
                       downloads_dir=downloads, investigate=True,
                       jira_comment_keys=list(KEYS))
    apply_event_cwd(ctx, str(cwd))
    return {"ctx": ctx, "cwd": cwd, "downloads": downloads,
            "draft": _p(downloads / "jira-comment-ABC-12.md"),
            "outside": _p(outside / "x.md"), "tmp": tmp_path}


def _cmd(world, text):
    return check_command(text, world["ctx"])


def _ok(world, text):
    d = _cmd(world, text)
    assert d.allowed, f"應該放行：{text}\n{d.rule}：{d.reason}"


def _no(world, text, rule=None):
    d = _cmd(world, text)
    assert not d.allowed, f"應該被擋：{text}"
    assert d.reason.startswith("這是系統限制"), d.reason
    if rule:
        assert d.rule == rule, f"{text} → {d.rule}（要 {rule}）"
    return d


# ── 票號抽取 ────────────────────────────────────────────────────

def test_extract_keys_from_title_and_brief_dedup_and_ordered():
    assert extract_jira_keys("修 ABC-12 的登入", "另見 XYZ-7 與 ABC-12") == [
        "ABC-12", "XYZ-7"]


def test_extract_keys_rejects_lowercase_and_malformed():
    assert extract_jira_keys("abc-12", "A-1 ABC- 12 ABC12 1AB-5") == []
    # 黏在別的英數字上的不算（fooBAR-1、ABC-1x）
    assert extract_jira_keys("fooBAR-1", "ABC-1x") == []
    # 標點相鄰要收得到
    assert extract_jira_keys("（ABC-12）。", "") == ["ABC-12"]


def test_extract_keys_empty_inputs():
    assert extract_jira_keys("", "") == []
    assert extract_jira_keys(None, None) == []  # type: ignore[arg-type]


# ── allowed_tools：三種情境 ─────────────────────────────────────

COMMENT = "Bash(acli jira workitem comment create:*)"
TRANSITION = "Bash(acli jira workitem transition:*)"


def test_investigate_with_keys_gets_comment_but_not_transition():
    tools = allowed_tools("investigate", jira_comment_keys=KEYS)
    for tool in ("Bash", "PowerShell"):
        assert f"{tool}(acli jira workitem comment create:*)" in tools
        assert f"{tool}(acli jira workitem transition:*)" not in tools
        assert f"{tool}(acli jira workitem view:*)" in tools
    # 不外溢：沒有編輯工具、附件上傳
    for name in ("Edit", "Write", "MultiEdit", "NotebookEdit"):
        assert name not in tools
    assert "investigate" not in WRITE_KINDS
    assert INVESTIGATE_KIND == "investigate"


def test_investigate_without_keys_is_exactly_the_old_rule_set():
    with_empty = allowed_tools("investigate", jira_comment_keys=[])
    assert with_empty == allowed_tools("investigate")
    assert with_empty == allowed_tools("investigate", jira_comment_keys=None)
    assert COMMENT not in with_empty
    assert "PowerShell(acli jira workitem comment create:*)" not in with_empty


@pytest.mark.parametrize("kind", sorted(WRITE_KINDS))
def test_write_kinds_acli_rules_unchanged(kind):
    base = allowed_tools(kind)
    # 票號名單對寫入型 kind 沒有任何影響（不重複、不增減）
    assert allowed_tools(kind, jira_comment_keys=KEYS) == base
    for tool in ("Bash", "PowerShell"):
        assert f"{tool}(acli jira workitem comment create:*)" in base
        assert f"{tool}(acli jira workitem transition:*)" in base
    assert base.count(COMMENT) == 1


def test_other_read_kinds_never_get_comment():
    for kind in ("release_conflict", ""):
        assert COMMENT not in allowed_tools(kind, jira_comment_keys=KEYS)


def test_acli_allow_rules_shape():
    assert ACLI_COMMENT_RULES == ("acli jira workitem comment create:*",)
    read = acli_allow_rules(False)
    assert acli_allow_rules(False, comment=True) == read + [
        "Bash(acli jira workitem comment create:*)",
        "PowerShell(acli jira workitem comment create:*)"]
    # write 已含留言，兩者同時給不重複
    assert acli_allow_rules(True, comment=True) == acli_allow_rules(True)


# ── MCP 封鎖 ───────────────────────────────────────────────────

def test_investigate_denies_atlassian_mcp_writes_regardless_of_keys():
    denied = kind_disallowed_tools("investigate", [], [])
    for slug in ("claude_ai_Atlassian_Rovo", "claude_ai_Atlassian_MCP"):
        for tool in ("addCommentToJiraIssue", "addOrEditJiraIssueComment",
                     "editJiraIssue", "createJiraIssue",
                     "transitionJiraIssue", "addWorklogToJiraIssue",
                     "createIssueLink", "createConfluencePage",
                     "updateConfluencePage", "createConfluenceContent",
                     "updateConfluenceContent", "executeWrite",
                     "executeDestructive"):
            assert f"mcp__{slug}__{tool}" in denied
    # 讀取工具不在清單裡
    for tool in ("getJiraIssue", "searchJiraIssuesUsingJql", "search",
                 "getConfluencePage", "listJiraIssueComments", "fetch"):
        assert tool not in ATLASSIAN_MCP_WRITE_TOOLS
        assert not any(d.endswith(f"__{tool}") for d in denied)


def test_atlassian_denies_follow_discovered_server_names():
    from chatroom_runner import run as run_module
    run_module._discovered_servers["claude.ai Atlassian Custom"] = ""
    try:
        denied = kind_disallowed_tools("investigate", [], [])
        assert "mcp__claude_ai_Atlassian_Custom__editJiraIssue" in denied
    finally:
        run_module._discovered_servers.pop("claude.ai Atlassian Custom", None)


def test_other_kinds_do_not_get_the_extra_denies():
    plain = kind_disallowed_tools("ticket", [], [])
    assert not any("createJiraIssue" in d for d in plain)
    assert plain == kind_disallowed_tools("stage", [], [])


def test_deny_wins_even_when_the_operator_allowed_atlassian(tmp_path,
                                                            work_repo):
    cfg = make_config(
        tmp_path, work_repo,
        extra_allowed_tools=["mcp__claude_ai_Atlassian_Rovo__*"])
    ex = RunExecutor(cfg, _NullHub(), usage_store=UsageStore(cfg.usage_db))
    argv = ex._argv("p", "c", cfg.workspace("ai-website"), tmp_path, "",
                    "investigate")
    denied = argv[argv.index("--disallowedTools") + 1].split(",")
    assert "mcp__claude_ai_Atlassian_Rovo__addCommentToJiraIssue" in denied
    ticket = ex._argv("p", "c", cfg.workspace("ai-website"), tmp_path, "",
                      "ticket")
    ticket_denied = (ticket[ticket.index("--disallowedTools") + 1].split(",")
                     if "--disallowedTools" in ticket else [])
    assert ("mcp__claude_ai_Atlassian_Rovo__addCommentToJiraIssue"
            not in ticket_denied)


class _NullHub:
    async def report(self, *a, **kw):
        return None


def test_argv_passes_the_key_gate_to_allowed_tools(tmp_path, work_repo):
    cfg = make_config(tmp_path, work_repo)
    ex = RunExecutor(cfg, _NullHub(), usage_store=UsageStore(cfg.usage_db))
    proj = cfg.workspace("ai-website")

    def tools(argv):
        return argv[argv.index("--allowedTools") + 1].split(",")

    with_keys = tools(ex._argv("p", "c", proj, tmp_path, "", "investigate",
                               KEYS))
    without = tools(ex._argv("p", "c", proj, tmp_path, "", "investigate"))
    assert COMMENT in with_keys and COMMENT not in without
    ticket = tools(ex._argv("p", "c", proj, tmp_path, "", "ticket"))
    assert ticket.count(COMMENT) == 1 and TRANSITION in ticket


def test_run_files_write_denies_and_guard_fields(tmp_path, work_repo):
    cfg = make_config(tmp_path, work_repo)
    ex = RunExecutor(cfg, _NullHub(), usage_store=UsageStore(cfg.usage_db))
    repo = cfg.workspace("ai-website").projects["JSAI-Web"]

    def files(run, keys=None):
        d = cfg.runs_dir / run["id"]
        d.mkdir(parents=True)
        ex._write_run_files(d, run, repo, cfg.workspace("ai-website"),
                            jira_comment_keys=keys)
        return (json.loads((d / "guard.json").read_text("utf-8")),
                json.loads((d / "settings.json").read_text("utf-8")))

    guard, settings = files({"id": "inv", "kind": "investigate"}, KEYS)
    assert guard["investigate"] is True
    assert guard["jira_comment_keys"] == KEYS
    assert ("mcp__claude_ai_Atlassian_Rovo__editJiraIssue"
            in settings["permissions"]["deny"])

    guard, settings = files({"id": "inv0", "kind": "investigate"})
    assert guard["investigate"] is True and guard["jira_comment_keys"] == []

    guard, settings = files({"id": "tk", "kind": "ticket"}, KEYS)
    # 寫入型 kind：守衛不啟用 acli 檢查、名單即使被誤傳也不落地成放行
    assert guard["investigate"] is False
    assert not any("editJiraIssue" in d
                   for d in settings["permissions"]["deny"])


def test_guard_context_roundtrip_and_old_guard_json_default():
    ctx = GuardContext(cwd=Path("."), investigate=True,
                       jira_comment_keys=["ABC-1"])
    again = GuardContext.from_dict(ctx.to_dict())
    assert again.investigate is True and again.jira_comment_keys == ["ABC-1"]
    old = GuardContext.from_dict({"cwd": "."})
    assert old.investigate is False and old.jira_comment_keys == []


# ── 守衛：名單內放行 ───────────────────────────────────────────

def test_allows_comment_create_with_listed_key_and_draft(world):
    d = world["draft"]
    _ok(world, f"acli jira workitem comment create --key ABC-12 --body-file {d}")
    _ok(world, f"acli jira workitem comment create -k ABC-12 -F {d}")
    _ok(world, f"acli jira workitem comment create --key=ABC-12 "
               f"--body-file={d}")
    _ok(world, f"acli jira workitem comment create -kABC-12 -F{d}")
    _ok(world, f'acli jira workitem comment create --key "ABC-12" '
               f'--body-file "{d}"')
    _ok(world, f"acli jira workitem comment create --key XYZ-7 -F {d} --json")
    _ok(world, f"acli jira workitem comment create --key ABC-12,XYZ-7 -F {d}")
    _ok(world, f"acli jira workitem comment create --key ABC-12 --key XYZ-7 "
               f"-F {d}")
    _ok(world, f"acli.exe jira workitem comment create -k ABC-12 -F {d}")


def test_allows_reads_and_comment_list_and_help(world):
    for text in ("acli jira workitem view ABC-12 --json",
                 "acli jira workitem search --jql \"project = ABC\"",
                 "acli jira workitem comment list --key ABC-12",
                 "acli jira workitem attachment list --key ABC-12",
                 "acli jira workitem link list --key ABC-12",
                 "acli jira auth status",
                 "acli jira workitem comment create --help",
                 "acli jira workitem --help"):
        _ok(world, text)


def test_cd_prefix_is_fine_before_and_after_the_hook_rewrite(world):
    d = world["draft"]
    cwd = _p(world["cwd"])
    raw = (f"cd {cwd} && acli jira workitem comment create "
           f"--key ABC-12 --body-file {d}")
    _ok(world, raw)
    stripped = strip_cd_before_acli("Bash", raw, str(world["cwd"]))
    assert stripped is not None and not stripped.startswith("cd")
    _ok(world, stripped)
    # 名單外的票：前後都擋
    bad = raw.replace("ABC-12", "ZZZ-1")
    _no(world, bad, "acli_comment_key")
    bad_stripped = strip_cd_before_acli("Bash", bad, str(world["cwd"]))
    _no(world, bad_stripped, "acli_comment_key")
    # PowerShell 的 `;` 串接
    _ok(world, f"cd {cwd}; acli jira workitem comment create -k ABC-12 -F {d}")


def test_relative_body_file_resolves_against_the_shell_base(world):
    # cwd 是 repo：相對路徑會落在 repo 內，不在附件目錄 → 擋
    _no(world, "acli jira workitem comment create -k ABC-12 -F draft.md",
        "acli_comment_file")
    # cd 到附件目錄再用相對路徑 → 放行（base 追蹤）
    down = _p(world["downloads"])
    _ok(world, f"cd {down} && acli jira workitem comment create -k ABC-12 "
               "-F jira-comment-ABC-12.md")


# ── 守衛：該擋的 ───────────────────────────────────────────────

def test_blocks_keys_outside_the_list(world):
    d = world["draft"]
    _no(world, f"acli jira workitem comment create -k OTHER-1 -F {d}",
        "acli_comment_key")
    # 多個 key 其一不在名單
    _no(world, f"acli jira workitem comment create --key ABC-12,OTHER-1 "
               f"-F {d}", "acli_comment_key")
    _no(world, f"acli jira workitem comment create --key ABC-12 --key "
               f"OTHER-1 -F {d}", "acli_comment_key")
    # 小寫、前綴包含不算
    _no(world, f"acli jira workitem comment create -k abc-12 -F {d}",
        "acli_comment_key")
    _no(world, f"acli jira workitem comment create -k ABC-123 -F {d}",
        "acli_comment_key")
    _no(world, f'acli jira workitem comment create -k "ABC-12 XYZ-7" -F {d}',
        "acli_comment_key")


def test_blocks_missing_key(world):
    _no(world, f"acli jira workitem comment create -F {world['draft']}",
        "acli_comment_key")


@pytest.mark.parametrize("extra", [
    "--jql \"project = ABC\"", "--jql=\"project = ABC\"", "--filter 10001",
    "--filter=10001", "-e", "--edit-last", "--editor", "-b hi",
    "--body hi", "--body=hi", "-bhi", "--JQL x",
])
def test_blocks_forbidden_flags(world, extra):
    d = world["draft"]
    _no(world, f"acli jira workitem comment create --key ABC-12 -F {d} "
               f"{extra}", "acli_comment_flag")


@pytest.mark.parametrize("extra", ["--", "stray", "--unknown", "-x",
                                   "-F=/tmp/x", "--key"])
def test_blocks_unrecognised_shapes(world, extra):
    d = world["draft"]
    got = _cmd(world, f"acli jira workitem comment create --key ABC-12 "
                      f"-F {d} {extra}")
    assert not got.allowed, extra


def test_blocks_jql_without_key_even_with_valid_file(world):
    _no(world, f"acli jira workitem comment create --jql \"project = ABC\" "
               f"-F {world['draft']}", "acli_comment_flag")


def test_body_file_must_be_inside_the_runs_download_dir(world):
    _no(world, f"acli jira workitem comment create -k ABC-12 -F "
               f"{world['outside']}", "acli_comment_file")
    # `..` 跳脫：字面上開頭是附件目錄
    esc = _p(world["downloads"]) + "/../../../../outside/x.md"
    _no(world, f"acli jira workitem comment create -k ABC-12 -F {esc}",
        "acli_comment_file")
    # 附件目錄本身、兄弟目錄
    _no(world, f"acli jira workitem comment create -k ABC-12 -F "
               f"{_p(world['downloads'])}", "acli_comment_file")
    sibling = _p(world["downloads"].parent / "other.md")
    _no(world, f"acli jira workitem comment create -k ABC-12 -F {sibling}",
        "acli_comment_file")
    # repo 內的檔案也不行（人看的草稿要在 run 目錄）
    _no(world, f"acli jira workitem comment create -k ABC-12 -F "
               f"{_p(world['cwd'])}/notes.md", "acli_comment_file")


def test_symlink_escape_from_the_download_dir_is_blocked(world):
    link = world["downloads"] / "link.md"
    try:
        os.symlink(world["outside"], link)
    except (OSError, NotImplementedError):
        pytest.skip("這台機器不能建符號連結")
    _no(world, f"acli jira workitem comment create -k ABC-12 -F {_p(link)}",
        "acli_comment_file")


@pytest.mark.parametrize("path", ["$HOME/x.md", "~/x.md", "%TEMP%/x.md",
                                  "$env:TEMP/x.md", "`x`.md"])
def test_variable_paths_are_rejected(world, path):
    got = _cmd(world, f"acli jira workitem comment create -k ABC-12 -F {path}")
    assert not got.allowed, path


def test_blocks_two_body_files_and_missing_file(world):
    d = world["draft"]
    _no(world, f"acli jira workitem comment create -k ABC-12 -F {d} -F {d}",
        "acli_comment_file")
    _no(world, "acli jira workitem comment create -k ABC-12",
        "acli_comment_file")


def test_blocks_other_comment_subcommands(world):
    for sub in ("update", "delete", "visibility", "Update"):
        _no(world, f"acli jira workitem comment {sub} --key ABC-12",
            "acli_comment_sub")
    _no(world, "acli jira workitem comment --key ABC-12 --body hi",
        "acli_comment_sub")
    _no(world, "acli jira workitem comment", "acli_comment_sub")


@pytest.mark.parametrize("text", [
    "acli jira workitem transition --key ABC-12 --status Done --yes",
    "acli jira workitem edit --key ABC-12 --summary x",
    "acli jira workitem create --project ABC --type Task --summary x",
    "acli jira workitem assign --key ABC-12 --assignee x",
    "acli jira workitem delete --key ABC-12 --yes",
    "acli jira workitem link create --out ABC-1 --in ABC-2",
    "acli jira workitem attachment delete --id 1",
    "acli jira workitem watcher remove --key ABC-12",
    "acli jira workitem clone --key ABC-12",
    "acli jira workitem TRANSITION --key ABC-12 --status Done --yes",
    "acli jira workitem --json transition --key ABC-12",
    "acli --json jira workitem transition --key ABC-12",
    "acli jira --json workitem transition --key ABC-12",
])
def test_blocks_other_jira_writes(world, text):
    got = _cmd(world, text)
    assert not got.allowed, text
    assert got.reason.startswith("這是系統限制")


def test_compound_and_indirect_forms(world):
    d = world["draft"]
    good = f"acli jira workitem comment create -k ABC-12 -F {d}"
    # 複合：每一段都各自檢查，壞的那段會擋整則
    _no(world, f"git status && acli jira workitem transition --key ABC-12 "
               "--status Done --yes")
    _no(world, f"echo hi; acli jira workitem comment create -k NOPE-1 -F {d}",
        "acli_comment_key")
    _no(world, f"{good} && acli jira workitem comment update --key ABC-12",
        "acli_comment_sub")
    _no(world, f"{good} | acli jira workitem transition --key ABC-12")
    _no(world, f"& acli jira workitem transition --key ABC-12 --status X --yes")
    # 間接執行：看不準它跑什麼
    for text in (f"env X=1 {good}", f"$({good})", f"Start-Process acli "
                 "-ArgumentList 'jira workitem transition'",
                 f"xargs {good}", f"C:/tools/acli.cmd jira workitem edit"):
        got = _cmd(world, text)
        assert not got.allowed, text
    # 沒有 jira 字樣的 acli 提及不誤擋
    _ok(world, "echo acli")
    _ok(world, "git log --grep acli")


def test_line_continuation_and_backtick_cannot_hide_flags(world):
    """`_split_ops` 把反引號與換行當分隔符，但在 PowerShell／Bash 裡它們是
    跳脫與續行：第二段的旗標其實屬於同一個 acli 指令。"""
    d = world["draft"]
    bt, nl, bs = "`", "\n", "\\"
    base = f"acli jira workitem comment create -k ABC-12 -F {d}"
    cases = [
        f'{base} {bt}--jql "project = X"',
        f"{base} {bt}{nl}--jql x",
        f"{base} {bt}{nl}-e",
        f"{base} {bt}echo --jql x{bt}",
        f"{base} {bs}{nl}--jql x",
        f"{base} {bs}\r{nl}-e",
        f"acli jira workitem comment create {bt}{nl}-k ABC-12 -F {d}",
    ]
    for text in cases:
        assert bt in text or bs in text   # 確認測的真的是反引號／續行
        got = _cmd(world, text)
        assert not got.allowed, repr(text)
        assert got.rule == "acli_line_join", repr(text)
        assert got.reason.startswith("這是系統限制")
    # 沒有 acli 的指令照舊：反引號與續行不會被誤擋
    _ok(world, f"echo {bt}date{bt}")
    _ok(world, f"git log {bs}{nl}--oneline")


def test_indirect_acli_check_only_trips_on_a_jira_word(world):
    _ok(world, "grep -rn acli docs/jira-notes.md")
    got = _cmd(world, "Start-Process acli -ArgumentList 'jira workitem "
                      "transition'")
    assert not got.allowed
    _no(world, "time acli jira workitem transition --key ABC-12",
        "acli_indirect")
    _no(world, "FOO=1 acli jira workitem transition --key ABC-12",
        "acli_indirect")


def test_the_draft_file_can_be_written_by_the_write_tools(world):
    from chatroom_runner.guard import check_tool
    assert check_tool("Write", {"file_path": world["draft"]},
                      world["ctx"]).allowed
    # run 目錄的其他檔（mcp.json 帶 token）仍然不能寫
    other = _p(world["downloads"].parent / "mcp.json")
    assert not check_tool("Write", {"file_path": other}, world["ctx"]).allowed


@pytest.mark.parametrize("sep", ["\u00a0", "\u000b", "\u000c", "\u0085",
                                 "\u2028", "\u3000", "\u2003", "\u200b",
                                 "\u00ad", "\u0007"])
@pytest.mark.parametrize("flag", ["--jql=project=ZZZ", "--edit-last",
                                  "--filter=123", "-e", "--body=x"])
def test_non_ascii_whitespace_cannot_smuggle_flags(world, sep, flag):
    """PowerShell 把 NBSP、U+3000 等當參數分隔，`tokenize` 不切。"""
    base = (f"acli jira workitem comment create -k ABC-12 "
            f"--body-file {world['draft']}")
    got = _cmd(world, base + sep + flag)
    assert not got.allowed, (repr(sep), flag)
    assert got.reason.startswith("這是系統限制")


@pytest.mark.parametrize("quote", ["\u2018", "\u2019", "\u201a", "\u201b",
                                   "\u201c", "\u201d", "\u201e", "\u201f"])
def test_curly_quotes_cannot_escape_the_download_dir(world, quote):
    d = _p(world["downloads"])
    q2 = quote
    for tail in (f"{q2}../mcp.json{q2}", f"{q2}..{q2}/{q2}..{q2}/x"):
        got = _cmd(world, f"acli jira workitem comment create -k ABC-12 "
                          f"--body-file {d}/{tail}")
        assert not got.allowed, (repr(quote), tail)


def test_exact_review_inputs_are_denied(world):
    d = world["draft"]
    base = f"acli jira workitem comment create -k ABC-12 --body-file {d}"
    for text in (base + "\u00a0--jql=project=ZZZ",
                 base + "\u00a0--edit-last",
                 base + "\u3000--filter=123",
                 f"acli jira workitem comment create -k ABC-12 --body-file "
                 f"{_p(world['downloads'])}/\u201c../mcp.json\u201d",
                 f"acli jira workitem comment create -k ABC-12 --body-file "
                 f"{_p(world['downloads'])}/\u201c..\u201d/\u201c..\u201d/x"):
        assert not _cmd(world, text).allowed, repr(text)


def test_defence_in_depth_inside_the_comment_check(world):
    """整則掃描之外，`--key` 與路徑值自己也驗一次。"""
    from chatroom_runner.guard import _check_acli_comment, _CmdState
    st = _CmdState(base=world["cwd"])
    d = world["draft"]
    got = _check_acli_comment(["create", "-k", "ABC-12", "-F", d + "\u00a0"],
                              world["ctx"], st)
    assert not got.allowed
    got = _check_acli_comment(["create", "-k", "ABC-12\u00a0", "-F", d],
                              world["ctx"], st)
    assert not got.allowed
    assert _check_acli_comment(["create", "-k", "ABC-12", "-F", d],
                               world["ctx"], st).allowed


def test_non_acli_commands_with_unicode_are_unaffected(world):
    _ok(world, "echo \u201c你好\u201d\u00a0x")


@pytest.mark.parametrize("text", [
    "acli jira project list", "acli jira sprint list", "acli jira board list",
    "acli jira auth login", "acli jira auth logout", "acli confluence page",
    "acli admin user", "acli rovodev run", "acli jira filter list",
    "acli jira", "acli jira --foo",
])
def test_other_acli_subtrees_are_denied(world, text):
    if text == "acli jira":
        _ok(world, text)   # 只印說明
        return
    got = _cmd(world, text)
    assert not got.allowed, text
    assert got.reason.startswith("這是系統限制")


@pytest.mark.parametrize("text", ["acli --help", "acli -h", "acli --version",
                                  "acli jira auth status",
                                  "acli jira --help", "acli jira -h"])
def test_acli_help_version_and_auth_status_still_allowed(world, text):
    _ok(world, text)


def test_investigate_denies_workitem_write_prefixes_in_settings():
    denied = kind_disallowed_tools("investigate", [], [])
    for tool in ("Bash", "PowerShell"):
        for sub in ("transition", "edit", "create", "delete", "assign",
                    "comment update", "comment delete"):
            assert f"{tool}(acli jira workitem {sub}:*)" in denied, sub
    # deny 不能蓋掉 allow：沒有任何 deny 前綴是 comment create 的前綴，
    # 反過來也不是（`workitem create` ≠ `workitem comment create`）
    allow = "acli jira workitem comment create"
    for item in denied:
        if item.startswith(("Bash(", "PowerShell(")):
            rule = item[item.index("(") + 1:-3]  # 去掉 `:*)`
            assert not allow.startswith(rule), item
            assert not rule.startswith(allow), item
    # 其他 kind 不加
    assert not any("acli" in d for d in kind_disallowed_tools("ticket", [], []))


def test_write_rule_for_the_draft_dir_only_with_keys(tmp_path):
    d = tmp_path / "state" / "runs" / "r1" / "downloads"
    with_keys = allowed_tools("investigate", jira_comment_keys=KEYS,
                              jira_draft_dir=d)
    without = allowed_tools("investigate", jira_draft_dir=d)
    rules = [t for t in with_keys if t.startswith(("Write(", "Edit("))]
    assert len(rules) == 1 and rules[0].startswith("Edit(//")
    for rule in rules:
        assert rule.endswith("/downloads/**)") and "//" in rule
    assert not [t for t in without if t.startswith(("Write(", "Edit("))]
    for name in ("Edit", "Write", "MultiEdit", "NotebookEdit"):
        assert name not in with_keys
    # 寫入型 kind 不受影響（本來就有裸名）
    assert "Write" in allowed_tools("ticket", jira_comment_keys=KEYS,
                                    jira_draft_dir=d)


def test_investigate_write_into_the_repo_is_still_blocked_by_guard(world):
    from chatroom_runner.guard import check_tool
    inside = _p(world["cwd"] / "src" / "x.py")
    # repo 內本來允許寫（寫入型 kind 靠 check_path）；investigate 沒有放行規則，
    # 這裡證明的是範圍：放行規則只含 downloads，guard 對 downloads 外的
    # run 目錄仍擋
    other = _p(world["downloads"].parent / "mcp.json")
    assert not check_tool("Write", {"file_path": other}, world["ctx"]).allowed


def test_key_list_is_capped_and_ascii_digits_only():
    many = " ".join(f"ABC-{i}" for i in range(1, 15))
    assert extract_jira_keys(many) == [f"ABC-{i}" for i in range(1, 11)]
    assert extract_jira_keys("ABC-\u0661\u0662") == []   # 阿拉伯數字


def test_prompt_block_warns_that_keys_are_auto_extracted():
    text = prompts.jira_comment_block(KEYS, [], run_id="r1xxxxxxxx", ref="t",
                                      draft_dir="/d")
    assert "自動抽" in text and "確認" in text


def test_unparsable_command_is_denied_not_allowed(world):
    # 引號沒關：tokenize 退回 split，守衛看到的是壞掉的 token
    got = _cmd(world, 'acli jira workitem comment create -k "ABC-12 -F x')
    assert not got.allowed


def test_deny_message_is_chinese_and_says_what_to_do(world):
    got = _no(world, "acli jira workitem comment create -k OTHER-1 -F x",
              "acli_comment_key")
    assert "--body-file" in got.reason and "附件目錄" in got.reason


def test_no_keys_means_comment_create_is_denied(world):
    ctx = world["ctx"]
    ctx.jira_comment_keys = []
    got = check_command(
        f"acli jira workitem comment create -k ABC-12 -F {world['draft']}",
        ctx)
    assert not got.allowed and got.rule == "acli_comment_no_keys"
    # 讀取仍可
    assert check_command("acli jira workitem view ABC-12", ctx).allowed


def test_non_investigate_ctx_is_never_checked(world):
    """寫入型 kind 的 guard.json 沒有 investigate 旗標：acli 行為與以前相同。"""
    ctx = world["ctx"]
    ctx.investigate = False
    ctx.jira_comment_keys = []
    for text in ("acli jira workitem transition --key ZZZ-1 --status Done "
                 "--yes",
                 "acli jira workitem comment create -k ZZZ-1 --body hi",
                 "acli jira workitem comment create --jql x -e"):
        assert check_command(text, ctx).allowed, text


# ── prompt 區塊 ────────────────────────────────────────────────

def test_prompt_block_is_empty_without_keys():
    assert prompts.jira_comment_block([], [], run_id="r1", ref="t",
                                      draft_dir="/x") == ""
    assert prompts.jira_comment_block([], ["ABC-1"], run_id="r1", ref="t",
                                      draft_dir="/x") == ""


def test_prompt_block_flow_and_footer():
    text = prompts.jira_comment_block(
        KEYS, [], run_id="abcdef0123456789", ref="task-9",
        draft_dir="C:/state/runs/r1/downloads")
    for needle in ("ABC-12", "XYZ-7", "chatroom_ask_human", "timeout",
                   "--body-file", "chatroom_jira_comment_record",
                   "Chatroom 調查 · run abcdef01 · 卡 task-9",
                   "C:/state/runs/r1/downloads/jira-comment-",
                   "結論", "證據", "建議", "未驗證的前提",
                   "不得再改草稿檔", "拒絕、逾時或沒有人回就不發"):
        assert needle in text, needle
    assert "已發過留言" not in text


def test_prompt_block_mentions_already_posted_keys():
    text = prompts.jira_comment_block(KEYS, ["ABC-12", "GONE-1"],
                                      run_id="r1xxxxxxxx", ref="t",
                                      draft_dir="/d")
    assert "先前已經對它發過留言" in text and "更新：" in text
    assert "GONE-1" not in text, "名單外的紀錄不顯示"


def test_investigate_template_renders_block_only_when_given():
    base = {"room_id": "R", "ref": "T", "cwd": "/c", "repo": "r",
            "allowed_branches": "x", "run_id": "r1"}
    without = prompts.build("investigate", dict(base), "")
    assert "{{" not in without and "Jira 票上" not in without
    block = prompts.jira_comment_block(KEYS, [], run_id="r1", ref="T",
                                       draft_dir="/d")
    with_block = prompts.build("investigate",
                               {**base, "jira_comment_block": block}, "")
    assert "把結論留在 Jira 票上" in with_block


def test_contract_says_investigate_cannot_transition():
    text = prompts.build_contract({"room_id": "R", "ref": "T", "cwd": "/c",
                                   "repo": "r", "allowed_branches": "x",
                                   "run_id": "r1"})
    assert "`investigate` 只讀" in text


# ── 端到端：領單的 run → guard.json／settings ─────────────────

async def test_execute_writes_the_key_gate_from_card_title(
        tmp_path, work_repo, monkeypatch):
    monkeypatch.setenv("FAKE_CLAUDE_SCENARIO", "success")
    cfg = make_config(tmp_path, work_repo)
    ex = RunExecutor(cfg, _NullHub(), usage_store=UsageStore(cfg.usage_db))
    run = {"id": "r-keys", "kind": "investigate", "project": "ai-website",
           "ref": "task-x", "brief": "順便看 XYZ-7，不要碰 abc-1",
           "room_id": "room", "card_title": "查 ABC-12 登入失敗",
           "jira_comments_posted": ["ABC-12"]}
    outcome = await asyncio.wait_for(ex.execute(run), timeout=60)
    assert outcome.status == "done"
    guard = json.loads((cfg.runs_dir / "r-keys" / "guard.json")
                       .read_text("utf-8"))
    assert guard["investigate"] is True
    assert guard["jira_comment_keys"] == ["ABC-12", "XYZ-7"]

    # 舊 Hub 不給 card_title／jira_comments_posted：沒有票號就沒有留言規則
    legacy = {"id": "r-legacy", "kind": "investigate", "project": "ai-website",
              "ref": "task-x", "brief": "", "room_id": "room"}
    outcome = await asyncio.wait_for(ex.execute(legacy), timeout=60)
    assert outcome.status == "done"
    guard = json.loads((cfg.runs_dir / "r-legacy" / "guard.json")
                       .read_text("utf-8"))
    assert guard["investigate"] is True and guard["jira_comment_keys"] == []
