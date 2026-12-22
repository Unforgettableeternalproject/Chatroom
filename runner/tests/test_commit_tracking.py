"""每顆 commit 的追蹤（1.3.1 規格 5a）：Runner 端。

只多記資料——取清單失敗不能讓 run 失敗，也不能改動回報的其餘欄位。
臨時 repo 一律設 user.name／user.email 與 commit.gpgsign=false：CI 上沒有
git 身分，也沒有簽章金鑰（`_fixtures.git` 以 -c 帶了這三項）。
"""

from __future__ import annotations

import json
import logging
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from chatroom_runner import gitops
from chatroom_runner.guard import (CARD_TRAILER_HINT, GuardContext,
                                   commit_card_hint)
from chatroom_runner.run import RunExecutor

from ._fixtures import git

HOOK = str(Path(__file__).resolve().parents[1]
           / "chatroom_runner" / "hooks" / "pretooluse.py")
CARD_A = "a1b2c3d4"
CARD_B = "0f0e0d0c0b0a"


def _repo(tmp_path, name="repo") -> Path:
    repo = tmp_path / name
    repo.mkdir()
    git(repo, "init", "-b", "main")
    (repo / "base.txt").write_text("base\n", encoding="utf-8")
    git(repo, "add", "base.txt")
    git(repo, "commit", "-m", "init")
    return repo


def _commit(repo: Path, filename: str, *messages: str) -> str:
    (repo / filename).write_text(filename, encoding="utf-8")
    git(repo, "add", filename)
    args = ["commit"]
    for m in messages:
        args += ["-m", m]
    git(repo, *args)
    return git(repo, "rev-parse", "HEAD")


# ── trailer 解析 ──────────────────────────────────────────────────

@pytest.mark.parametrize("message, expected", [
    (f"標題\n\nChatroom-Card: {CARD_A}", CARD_A),
    (f"標題\n\n內文\n\nChatroom-Card: {CARD_A}\n", CARD_A),
    (f"標題\n\nchatroom-card: {CARD_A}", CARD_A),          # 鍵名大小寫不敏感
    (f"標題\n\nCHATROOM-CARD:{CARD_A}", CARD_A),
    # 多行取最後一行
    (f"標題\n\nChatroom-Card: {CARD_A}\nChatroom-Card: {CARD_B}", CARD_B),
    ("標題", ""),                                          # 沒有 trailer
    ("標題\n\nChatroom-Card: abc", ""),                    # 太短
    ("標題\n\nChatroom-Card: " + "a" * 33, ""),            # 太長
    ("標題\n\nChatroom-Card: ABCDEF01", ""),               # 值只收小寫十六進位
    ("標題\n\nChatroom-Card: xyzxyzxy", ""),               # 非十六進位
    # 只認最後一段：前面段落的不算
    (f"標題\n\nChatroom-Card: {CARD_A}\n\n後記", ""),
    # 最後一行不合格就是沒有（不退回更早那行）
    (f"標題\n\nChatroom-Card: {CARD_A}\nChatroom-Card: nope", ""),
    ("", ""),
])
def test_parse_card_trailer(message, expected):
    assert gitops.parse_card_trailer(message) == expected


# ── commits_between ───────────────────────────────────────────────

async def test_commits_are_listed_oldest_first_with_all_fields(tmp_path):
    repo = _repo(tmp_path)
    before = git(repo, "rev-parse", "HEAD")
    c1 = _commit(repo, "a.txt", "第一顆\n\n內文不進標題")
    c2 = _commit(repo, "b.txt", "第二顆", f"Chatroom-Card: {CARD_A}")
    c3 = _commit(repo, "c.txt", "第三顆")

    found = await gitops.commits_between(repo, before, c3)

    assert found["commits_truncated"] is False
    assert found["range_rewritten"] is False
    assert [c["sha"] for c in found["commits"]] == [c1, c2, c3]
    first, second, third = found["commits"]
    assert first["subject"] == "第一顆"
    assert first["files"] == ["a.txt"]
    assert first["is_merge"] is False and first["files_truncated"] is False
    assert first["card"] == ""
    assert second["card"] == CARD_A
    assert third["card"] == ""
    assert len(first["sha"]) == 40


async def test_merge_commit_is_reported_and_flagged(tmp_path):
    repo = _repo(tmp_path)
    before = git(repo, "rev-parse", "HEAD")
    git(repo, "checkout", "-b", "side")
    side = _commit(repo, "side.txt", "side 的 commit")
    git(repo, "checkout", "main")
    main_c = _commit(repo, "main.txt", "main 的 commit")
    git(repo, "merge", "--no-ff", "side", "-m", "合併 side")
    after = git(repo, "rev-parse", "HEAD")

    found = await gitops.commits_between(repo, before, after)

    by_sha = {c["sha"]: c for c in found["commits"]}
    assert set(by_sha) == {side, main_c, after}
    assert by_sha[after]["is_merge"] is True
    assert by_sha[after]["subject"] == "合併 side"
    assert by_sha[after]["files"] == ["side.txt"], "merge 對第一個 parent 比"
    assert by_sha[side]["is_merge"] is False
    assert found["commits"][-1]["sha"] == after, "merge 在它的父系之後"


async def test_files_are_truncated_and_flagged(tmp_path, monkeypatch):
    monkeypatch.setattr(gitops, "COMMIT_FILES_LIMIT", 3)
    repo = _repo(tmp_path)
    before = git(repo, "rev-parse", "HEAD")
    for i in range(5):
        (repo / f"f{i}.txt").write_text("x", encoding="utf-8")
    git(repo, "add", ".")
    git(repo, "commit", "-m", "很多檔")
    (repo / "g.txt").write_text("x", encoding="utf-8")
    git(repo, "add", "g.txt")
    git(repo, "commit", "-m", "一個檔")

    found = await gitops.commits_between(repo, before,
                                         git(repo, "rev-parse", "HEAD"))

    many, one = found["commits"]
    assert len(many["files"]) == 3 and many["files_truncated"] is True
    assert one["files"] == ["g.txt"] and one["files_truncated"] is False


async def test_too_many_commits_keeps_the_newest(tmp_path, monkeypatch):
    monkeypatch.setattr(gitops, "COMMIT_LIMIT", 2)
    repo = _repo(tmp_path)
    before = git(repo, "rev-parse", "HEAD")
    shas = [_commit(repo, f"{i}.txt", f"commit {i}") for i in range(4)]

    found = await gitops.commits_between(repo, before, shas[-1])

    assert found["commits_truncated"] is True
    assert [c["sha"] for c in found["commits"]] == shas[2:], \
        "取最新的兩顆，仍由舊到新"


async def test_exactly_at_the_limit_is_not_truncated(tmp_path, monkeypatch):
    monkeypatch.setattr(gitops, "COMMIT_LIMIT", 2)
    repo = _repo(tmp_path)
    before = git(repo, "rev-parse", "HEAD")
    shas = [_commit(repo, f"{i}.txt", f"commit {i}") for i in range(2)]
    found = await gitops.commits_between(repo, before, shas[-1])
    assert found["commits_truncated"] is False
    assert len(found["commits"]) == 2


async def test_subject_is_cut_to_the_limit(tmp_path):
    repo = _repo(tmp_path)
    before = git(repo, "rev-parse", "HEAD")
    sha = _commit(repo, "a.txt", "長" * 500)
    found = await gitops.commits_between(repo, before, sha)
    assert len(found["commits"][0]["subject"]) == gitops.COMMIT_SUBJECT_MAX


async def test_rewritten_history_is_flagged(tmp_path):
    repo = _repo(tmp_path)
    base = git(repo, "rev-parse", "HEAD")
    before = _commit(repo, "old.txt", "舊的一顆")
    git(repo, "reset", "--hard", base)               # 歷史被改寫
    after = _commit(repo, "new.txt", "改寫後的一顆")

    found = await gitops.commits_between(repo, before, after)

    assert found["range_rewritten"] is True
    assert [c["sha"] for c in found["commits"]] == [after]


async def test_git_failure_returns_none(tmp_path):
    repo = _repo(tmp_path)
    head = git(repo, "rev-parse", "HEAD")
    assert await gitops.commits_between(repo, "0" * 40, head) is None
    assert await gitops.commits_between(tmp_path / "missing", head, head) \
        is None


# ── RunExecutor._attach_commits ───────────────────────────────────

def _executor_stub() -> RunExecutor:
    return RunExecutor.__new__(RunExecutor)   # `_attach_commits` 不碰 self 的狀態


async def test_attach_commits_is_per_repo_and_skips_unchanged(tmp_path):
    web = _repo(tmp_path, "web")
    api = _repo(tmp_path, "api")
    docs = _repo(tmp_path, "docs")
    web_before = git(web, "rev-parse", "HEAD")
    api_before = git(api, "rev-parse", "HEAD")
    docs_head = git(docs, "rev-parse", "HEAD")
    web_after = _commit(web, "w.txt", "web 一", f"Chatroom-Card: {CARD_A}")
    api_after = _commit(api, "a.txt", "api 一")
    entries = [
        {"repo": "web", "branch": "main", "head_before": web_before,
         "head_after": web_after},
        {"repo": "api", "branch": "main", "head_before": api_before,
         "head_after": api_after},
        {"repo": "docs", "branch": "main", "head_before": docs_head,
         "head_after": docs_head},
        {"repo": "gone", "branch": "", "head_before": "", "head_after": ""},
    ]
    repos = [SimpleNamespace(name=n, path=p) for n, p in
             (("web", web), ("api", api), ("docs", docs))]

    await _executor_stub()._attach_commits(entries, repos)

    assert [c["sha"] for c in entries[0]["commits"]] == [web_after]
    assert entries[0]["commits"][0]["card"] == CARD_A
    assert [c["sha"] for c in entries[1]["commits"]] == [api_after]
    assert "commits" not in entries[2], "沒動過的 repo 不帶 commits"
    assert "commits" not in entries[3], "說不出來的 repo 不帶 commits"
    # 原有欄位沒被動到
    assert entries[0]["head_after"] == web_after
    json.dumps(entries)    # 整份要能直接序列化（落地回報也是這份）


async def test_attach_commits_git_failure_does_not_raise(tmp_path, caplog):
    web = _repo(tmp_path, "web")
    head = git(web, "rev-parse", "HEAD")
    entries = [{"repo": "web", "branch": "main", "head_before": "0" * 40,
                "head_after": head}]
    repos = [SimpleNamespace(name="web", path=web)]

    with caplog.at_level(logging.WARNING):
        await _executor_stub()._attach_commits(entries, repos)

    assert "commits" not in entries[0]
    assert entries[0]["head_after"] == head
    assert "取不到 commit 清單" in caplog.text


async def test_attach_commits_unexpected_exception_does_not_raise(
        tmp_path, monkeypatch):
    web = _repo(tmp_path, "web")
    before = git(web, "rev-parse", "HEAD")
    after = _commit(web, "a.txt", "x")

    async def boom(*a, **kw):
        raise RuntimeError("git 壞了")

    monkeypatch.setattr(gitops, "commits_between", boom)
    entries = [{"repo": "web", "branch": "main", "head_before": before,
                "head_after": after}]
    await _executor_stub()._attach_commits(
        entries, [SimpleNamespace(name="web", path=web)])
    assert "commits" not in entries[0]


# ── guard：stage run 缺 trailer 只提醒、不擋 ───────────────────────

def _ctx(tmp_path, stage: bool) -> GuardContext:
    cwd = tmp_path / "repo"
    cwd.mkdir(exist_ok=True)
    return GuardContext(cwd=cwd, allowed_branches=["feature/*"],
                        stage_run=stage)


@pytest.mark.parametrize("command", [
    'git commit -m "feat: x"',
    'git commit -am "feat: x"',
    'git commit -m "標題" -m "內文"',
    'git commit --message "x"',
    'cd repo && git commit -m "x"',
])
def test_hint_for_stage_commit_with_message_but_no_trailer(tmp_path, command):
    assert commit_card_hint(command, _ctx(tmp_path, True)) == CARD_TRAILER_HINT


@pytest.mark.parametrize("command", [
    'git commit -m "x" -m "Chatroom-Card: a1b2c3d4"',
    'git commit -m "x" -m "chatroom-card: a1b2c3d4"',
    'git commit -F msg.txt',                 # -F 與編輯器形式檢查不了
    'git commit',
    'git status',
    'echo hi',
    'git log -m',
])
def test_no_hint_when_trailer_present_or_not_a_message_commit(tmp_path,
                                                              command):
    assert commit_card_hint(command, _ctx(tmp_path, True)) == ""


def test_no_hint_for_non_stage_runs(tmp_path):
    assert commit_card_hint('git commit -m "x"', _ctx(tmp_path, False)) == ""


def test_stage_flag_round_trips_through_guard_json(tmp_path):
    ctx = GuardContext.from_dict(_ctx(tmp_path, True).to_dict())
    assert ctx.stage_run is True
    assert GuardContext.from_dict({"cwd": "."}).stage_run is False


def _run_hook(tmp_path, command: str, stage: bool):
    cwd = tmp_path / "repo"
    cwd.mkdir(exist_ok=True)
    run_dir = tmp_path / "run"
    run_dir.mkdir(exist_ok=True)
    ctx = GuardContext(cwd=cwd, allowed_branches=["feature/*"],
                       stage_run=stage)
    (run_dir / "guard.json").write_text(json.dumps(ctx.to_dict()),
                                        encoding="utf-8")
    event = {"tool_name": "Bash", "tool_input": {"command": command}}
    return subprocess.run(
        [sys.executable, HOOK], capture_output=True,
        input=json.dumps(event, ensure_ascii=False).encode("utf-8"),
        env={"CHATROOM_RUNNER_RUN_DIR": str(run_dir),
             "PATH": __import__("os").environ.get("PATH", ""),
             "SYSTEMROOT": __import__("os").environ.get("SYSTEMROOT", "")})


def test_hook_allows_stage_commit_and_adds_the_reminder(tmp_path):
    out = _run_hook(tmp_path, 'git commit -m "feat: x"', stage=True)
    assert out.returncode == 0, out.stderr
    body = json.loads(out.stdout)["hookSpecificOutput"]
    assert "Chatroom-Card" in body["additionalContext"]
    assert "permissionDecision" not in body


def test_hook_stays_silent_for_other_kinds_and_with_trailer(tmp_path):
    plain = _run_hook(tmp_path, 'git commit -m "feat: x"', stage=False)
    assert plain.returncode == 0 and plain.stdout == b""
    marked = _run_hook(
        tmp_path, 'git commit -m "x" -m "Chatroom-Card: a1b2c3d4"',
        stage=True)
    assert marked.returncode == 0 and marked.stdout == b""


# ── 拓樸序（有分岔的歷史）──────────────────────────────────────

def _dated_commit(repo: Path, filename: str, message: str, when: int) -> str:
    """指定 commit 時間的 commit（date 排序與拓樸排序才會分得出來）。"""
    import os
    (repo / filename).write_text(filename, encoding="utf-8")
    git(repo, "add", filename)
    stamp = f"{when} +0000"
    subprocess.run(
        ["git", "-c", "user.email=runner@test", "-c", "user.name=runner",
         "-c", "commit.gpgsign=false", "commit", "-m", message],
        cwd=str(repo), check=True, capture_output=True,
        env={**os.environ, "GIT_AUTHOR_DATE": stamp,
             "GIT_COMMITTER_DATE": stamp})
    return git(repo, "rev-parse", "HEAD")


async def test_commits_between_is_topological_with_a_merge(tmp_path):
    """主線與旁支的 commit 時間交錯、再合併：回報給 Hub 的順序要是拓樸序
    （旁支不被主線穿插、父先於子），而不是預設的時間序。"""
    repo = _repo(tmp_path)
    base = git(repo, "rev-parse", "HEAD")
    git(repo, "checkout", "-b", "side")
    s1 = _dated_commit(repo, "s1.txt", "旁一", 2_000_000_100)
    s2 = _dated_commit(repo, "s2.txt", "旁二", 2_000_000_300)
    git(repo, "checkout", "main")
    m2 = _dated_commit(repo, "m2.txt", "主二", 2_000_000_200)
    m3 = _dated_commit(repo, "m3.txt", "主三", 2_000_000_400)
    git(repo, "merge", "--no-ff", "side", "-m", "合併旁支")
    head = git(repo, "rev-parse", "HEAD")
    # 前提：預設時間序真的會把旁支穿插進主線，否則這條測試測不到東西
    default = git(repo, "log", "--reverse", "--format=%H",
                  f"{base}..{head}").split()
    assert default.index(m2) < default.index(s2) < default.index(m3), \
        "前提不成立：時間序沒有穿插"

    got = await gitops.commits_between(repo, base, head)

    order = [c["sha"] for c in got["commits"]]
    assert sorted(order) == sorted([s1, s2, m2, m3, head])
    assert order[-1] == head, "merge 在最後"
    # 父先於子
    assert order.index(s1) < order.index(s2)
    assert order.index(m2) < order.index(m3)
    # 旁支（s1、s2）不被主線的 m2 穿插：兩顆相鄰
    assert abs(order.index(s2) - order.index(s1)) == 1
    assert got["commits"][-1]["is_merge"] is True
    # 同一份歷史每次取到的順序一樣
    again = await gitops.commits_between(repo, base, head)
    assert [c["sha"] for c in again["commits"]] == order

