"""挑選上版（spec.mode == "pick"）的執行。

用真的 git（暫存的 bare origin 加一份 clone）與假 claude 的 `conflict_*` 情境。
這條路徑會把 commit 推上穩定分支、不可逆，所以每條測試盯著一個會安靜出錯的
地方：撿了沒勾選的、順序跟著 spec 走、空 commit、失敗了卻推了半套、重按後重複
撿。被測程式自己會 commit，臨時 repo 的身分與 `commit.gpgsign=false` 寫在 repo
本機設定（範本已設），`-c` 蓋不到它。
"""

from __future__ import annotations

import subprocess

import pytest

from chatroom_runner import gitops

from ._fixtures import git
from .test_release import (_RecordingHub, _break_gpg, _reject_hook, _ssh_key,
                           _worktree_count, entry, executor, make_config,
                           make_fix_run, make_repo, make_run, _fix_env)


@pytest.fixture(autouse=True)
def _fake_claude_success(monkeypatch):
    monkeypatch.setenv("FAKE_CLAUDE_SCENARIO", "success")


def _scenario(monkeypatch, name: str) -> None:
    monkeypatch.setenv("FAKE_CLAUDE_SCENARIO", name)


def add_commits(repo, items, *, branch: str = "develop") -> list[str]:
    """在 ``branch`` 上依序 commit ``(檔名, 內容, 標題)``，推上 origin，回 sha 清單。"""
    git(repo, "checkout", branch)
    shas = []
    for filename, text, message in items:
        (repo / filename).write_text(text, encoding="utf-8")
        git(repo, "add", filename)
        git(repo, "commit", "-m", message)
        shas.append(git(repo, "rev-parse", "HEAD"))
    git(repo, "push", "origin", branch)
    return shas


def three(repo) -> list[str]:
    return add_commits(repo, [("a.txt", "甲\n", "撿一"),
                              ("b.txt", "乙\n", "撿二"),
                              ("c.txt", "丙\n", "撿三")])


def pick_entry(shas, name: str = "JSAI-Web", **extra) -> dict:
    return {**entry(name), "commits": list(shas), **extra}


def make_pick_run(repos: list[dict], *, tag: str = "", run_id: str = "r-pick",
                  stages=None):
    run = make_run(repos, tag=tag, run_id=run_id)
    run["spec"]["mode"] = "pick"
    run["spec"]["stages"] = stages or [{"checklist_id": "cl-1",
                                        "title": "階段一"}]
    return run


def subjects(repo, ref: str) -> list[str]:
    return git(repo, "log", ref, "--format=%s").splitlines()


def repo_report(outcome, name: str = "JSAI-Web") -> dict | None:
    for item in (outcome.git or {}).get("repos") or []:
        if item["repo"] == name:
            return item
    return None


def _cherry_picking(repo) -> bool:
    out = subprocess.run(
        ["git", "rev-parse", "-q", "--verify", "CHERRY_PICK_HEAD"],
        cwd=str(repo), capture_output=True, text=True)
    return out.returncode == 0


def _assert_untouched(repo, before: str) -> None:
    """穩定分支（本機與 origin）完全沒變、沒有殘留的 cherry-pick 狀態。"""
    assert git(repo, "rev-parse", "main") == before
    assert git(repo, "rev-parse", "origin/main") == before
    assert git(repo, "ls-remote", "origin", "refs/heads/main").split()[0] \
        == before
    assert not _cherry_picking(repo)
    assert git(repo, "status", "--porcelain") == ""
    assert _worktree_count(repo) == 1, "暫存 worktree 沒有清掉"


@pytest.fixture
def pick_repo(tmp_path):
    repo, _bare = make_repo(tmp_path, "JSAI-Web")
    return repo


# ── 基本：只撿勾選的、順序由 git 決定、-x 標記 ─────────────────

async def test_only_the_picked_commits_land_in_git_order(tmp_path, pick_repo):
    c1, c2, c3 = three(pick_repo)
    cfg = make_config(tmp_path, {"JSAI-Web": pick_repo})
    hub = _RecordingHub()

    # spec 給反序：順序不具意義，由 git 當下取
    outcome = await executor(cfg, hub).execute(
        make_pick_run([pick_entry([c3, c1])]))

    assert (outcome.status, outcome.reason) == ("done", "released"), \
        outcome.result
    log = subjects(pick_repo, "origin/main")
    assert log[:2] == ["撿三", "撿一"], "舊的在下、新的在上：一、三的順序"
    assert "撿二" not in log, "沒勾選的不能上去"
    assert "功能一" not in log, "來源分支上其他的 commit 也不能被帶上去"
    assert git(pick_repo, "rev-parse", "main") == \
        git(pick_repo, "rev-parse", "origin/main")
    # 沒勾選的留在來源分支
    assert "撿二" in subjects(pick_repo, "origin/develop")
    # -x 標記
    body = git(pick_repo, "log", "-2", "--format=%B", "origin/main")
    assert f"(cherry picked from commit {c1})" in body
    assert f"(cherry picked from commit {c3})" in body
    # 逐 repo 回報：原始 sha、git 順序
    item = repo_report(outcome)
    assert item["picked"] == [c1, c3]
    assert item["branch"] == "main"
    assert item["head_after"] == git(pick_repo, "rev-parse", "origin/main")
    assert git(pick_repo, "rev-parse", "--abbrev-ref", "HEAD") == "develop"
    assert _worktree_count(pick_repo) == 1
    assert [s for s, _ in hub.reports] == ["running", "done"]


async def test_old_mode_report_has_no_picked_and_no_repos_entry(
        tmp_path, pick_repo):
    """舊模式（沒有 mode 鍵）：整支合併，git 欄位維持原樣。"""
    cfg = make_config(tmp_path, {"JSAI-Web": pick_repo})

    outcome = await executor(cfg, _RecordingHub()).execute(
        make_run([entry()]))

    assert outcome.status == "done", outcome.result
    assert "repos" not in outcome.git
    assert "picked" not in outcome.result


async def test_unknown_mode_touches_nothing(tmp_path, pick_repo):
    c1, _c2, _c3 = three(pick_repo)
    before = git(pick_repo, "rev-parse", "main")
    cfg = make_config(tmp_path, {"JSAI-Web": pick_repo})
    run = make_pick_run([pick_entry([c1])])
    run["spec"]["mode"] = "squash-pick"

    outcome = await executor(cfg, _RecordingHub()).execute(run)

    assert (outcome.status, outcome.reason) == ("failed",
                                                "release_mode_unsupported")
    _assert_untouched(pick_repo, before)


async def test_merge_method_is_ignored_in_pick_mode(tmp_path, pick_repo):
    """merge_method／merge_message 在挑選模式不適用：不產生合併 commit。"""
    c1, _c2, _c3 = three(pick_repo)
    cfg = make_config(tmp_path, {"JSAI-Web": pick_repo},
                      release={"merge_method": "merge",
                               "merge_message": "release: 併入 {source}"})

    outcome = await executor(cfg, _RecordingHub()).execute(
        make_pick_run([pick_entry([c1])]))

    assert outcome.status == "done", outcome.result
    assert git(pick_repo, "log", "-1", "--format=%s", "origin/main") == "撿一"
    assert len(git(pick_repo, "log", "-1", "--format=%P",
                   "origin/main").split()) == 1


# ── 簽章 ────────────────────────────────────────────────────────

async def test_picks_are_signed_with_the_ssh_key(tmp_path):
    repo, _bare = make_repo(tmp_path, "JSAI-Web")
    c1, _c2, c3 = three(repo)
    _break_gpg(repo)
    cfg = make_config(tmp_path, {"JSAI-Web": repo},
                      agent_signing_key=_ssh_key(tmp_path))

    outcome = await executor(cfg, _RecordingHub()).execute(
        make_pick_run([pick_entry([c1, c3])], tag="v1.0.0"))

    assert outcome.status == "done", outcome.result
    for ref in ("main", "main~1", "v1.0.0"):
        assert "BEGIN SSH SIGNATURE" in git(repo, "cat-file", "-p", ref), ref


async def test_without_signing_key_a_broken_local_gpg_fails_and_pushes_nothing(
        tmp_path):
    """沒設 key、本機簽章壞掉：撿的那一顆失敗 ⇒ 還原、什麼都不推。"""
    repo, _bare = make_repo(tmp_path, "JSAI-Web")
    c1, _c2, _c3 = three(repo)
    before = git(repo, "rev-parse", "main")
    _break_gpg(repo)
    cfg = make_config(tmp_path, {"JSAI-Web": repo})

    outcome = await executor(cfg, _RecordingHub()).execute(
        make_pick_run([pick_entry([c1])]))

    assert (outcome.status, outcome.reason) == ("failed", "release_partial")
    assert "release_pick_failed" in outcome.result
    assert repo_report(outcome) is None
    _assert_untouched(repo, before)


# ── 事前驗證：任何一條不過，repo 失敗、什麼都不動 ──────────────

def _merge_commit_on_develop(repo) -> str:
    git(repo, "checkout", "-b", "side", "main")
    (repo / "side.txt").write_text("旁支\n", encoding="utf-8")
    git(repo, "add", "side.txt")
    git(repo, "commit", "-m", "旁支")
    git(repo, "checkout", "develop")
    git(repo, "merge", "--no-ff", "side", "-m", "合併旁支")
    git(repo, "push", "origin", "develop")
    return git(repo, "rev-parse", "HEAD")


def _commit_outside_source(repo) -> str:
    git(repo, "checkout", "-b", "elsewhere", "main")
    (repo / "else.txt").write_text("別處\n", encoding="utf-8")
    git(repo, "add", "else.txt")
    git(repo, "commit", "-m", "別處的 commit")
    sha = git(repo, "rev-parse", "HEAD")
    git(repo, "checkout", "develop")
    return sha


@pytest.mark.parametrize("case, code", [
    ("missing", "release_pick_commit_missing"),
    ("short", "release_pick_commit_invalid"),
    ("option", "release_pick_commit_invalid"),
    ("outside", "release_pick_not_in_source"),
    ("merge", "release_pick_merge_commit"),
    ("empty", "release_pick_empty"),
])
async def test_pre_validation_failure_touches_nothing(tmp_path, pick_repo,
                                                      case, code):
    good, _c2, _c3 = three(pick_repo)
    before = git(pick_repo, "rev-parse", "main")
    if case == "missing":
        bad = ["f" * 40]
    elif case == "short":
        bad = [good[:8]]
    elif case == "option":
        bad = ["--abort"]
    elif case == "outside":
        bad = [_commit_outside_source(pick_repo)]
    elif case == "merge":
        bad = [_merge_commit_on_develop(pick_repo)]
    else:
        bad = []
    commits = bad if case == "empty" else [good, *bad]
    cfg = make_config(tmp_path, {"JSAI-Web": pick_repo})

    outcome = await executor(cfg, _RecordingHub()).execute(
        make_pick_run([pick_entry(commits)]))

    assert (outcome.status, outcome.reason) == ("failed", "release_partial")
    assert code in outcome.result
    assert repo_report(outcome) is None, "失敗的 repo 不帶 picked"
    # 同一份清單裡合法的那一顆也不能先撿
    _assert_untouched(pick_repo, before)
    assert good not in git(pick_repo, "log", "origin/main", "--format=%H")


async def test_missing_commits_key_is_an_empty_list_failure(tmp_path,
                                                            pick_repo):
    before = git(pick_repo, "rev-parse", "main")
    cfg = make_config(tmp_path, {"JSAI-Web": pick_repo})

    outcome = await executor(cfg, _RecordingHub()).execute(
        make_pick_run([entry()]))

    assert "release_pick_empty" in outcome.result
    _assert_untouched(pick_repo, before)


# ── 空的 cherry-pick ────────────────────────────────────────────

def _same_content_on_main(repo, filename: str, text: str, message: str):
    git(repo, "checkout", "main")
    (repo / filename).write_text(text, encoding="utf-8")
    git(repo, "add", filename)
    git(repo, "commit", "-m", message)
    git(repo, "push", "origin", "main")
    git(repo, "checkout", "develop")


async def test_empty_pick_makes_no_commit_and_counts_as_picked(tmp_path,
                                                               pick_repo):
    c1, c2, _c3 = three(pick_repo)
    # 穩定分支已經有跟 c1 一樣的內容（用別的路徑進來的）
    _same_content_on_main(pick_repo, "a.txt", "甲\n", "手動先放了")
    main_before = git(pick_repo, "rev-parse", "main")
    cfg = make_config(tmp_path, {"JSAI-Web": pick_repo})

    outcome = await executor(cfg, _RecordingHub()).execute(
        make_pick_run([pick_entry([c1, c2])]))

    assert outcome.status == "done", outcome.result
    log = subjects(pick_repo, "origin/main")
    assert log[:2] == ["撿二", "手動先放了"], "只多一顆（c2），沒有空 commit"
    assert git(pick_repo, "rev-list", "--count",
               f"{main_before}..origin/main") == "1"
    for sha in git(pick_repo, "rev-list", f"{main_before}..origin/main"
                   ).split():
        assert git(pick_repo, "diff-tree", "--no-commit-id", "--name-only",
                   "-r", sha), "不能有空 commit"
    assert repo_report(outcome)["picked"] == [c1, c2]
    assert "已在 main" in outcome.result or "內容已在" in outcome.result
    assert not _cherry_picking(pick_repo)


async def test_all_empty_is_skipped_and_still_tags(tmp_path, pick_repo):
    c1, _c2, _c3 = three(pick_repo)
    _same_content_on_main(pick_repo, "a.txt", "甲\n", "手動先放了")
    before = git(pick_repo, "rev-parse", "main")
    cfg = make_config(tmp_path, {"JSAI-Web": pick_repo})

    outcome = await executor(cfg, _RecordingHub()).execute(
        make_pick_run([pick_entry([c1])], tag="v1.0.0"))

    # 與整支合併的 release_nothing_to_merge 同一個語意：不是失敗，tag 照打
    assert (outcome.status, outcome.reason) == ("done", "released"), \
        outcome.result
    assert "release_nothing_to_merge" in outcome.result
    assert git(pick_repo, "rev-parse", "origin/main") == before
    assert "refs/tags/v1.0.0" in git(pick_repo, "ls-remote", "--tags",
                                     "origin")
    assert repo_report(outcome)["picked"] == [c1]


# ── 衝突：agent 只解檔與 git add，continue 由 Runner 下 ─────────

def _stable_conflict(repo) -> str:
    """穩定分支自己建了 feature.txt（內容不同）：撿 develop 的「功能一」必衝突。"""
    git(repo, "checkout", "main")
    (repo / "feature.txt").write_text("穩定分支這邊\n", encoding="utf-8")
    git(repo, "add", "feature.txt")
    git(repo, "commit", "-m", "穩定分支也有 feature.txt")
    git(repo, "push", "origin", "main")
    git(repo, "checkout", "develop")
    return git(repo, "rev-parse", "main")


def _first_feature_sha(repo) -> str:
    return git(repo, "log", "develop", "--format=%H", "--grep", "功能一")


async def test_conflict_resolved_by_agent_then_runner_continues(
        tmp_path, pick_repo, monkeypatch):
    c1, _c2, _c3 = three(pick_repo)
    feature = _first_feature_sha(pick_repo)
    _stable_conflict(pick_repo)
    _scenario(monkeypatch, "conflict_nocommit")  # 只解檔、git add，不 commit
    cfg = make_config(tmp_path, {"JSAI-Web": pick_repo})

    outcome = await executor(cfg, _RecordingHub()).execute(
        make_pick_run([pick_entry([c1, feature])]))

    assert (outcome.status, outcome.reason) == ("done", "released"), \
        outcome.result
    log = subjects(pick_repo, "origin/main")
    assert log[:2] == ["撿一", "功能一"], "git 順序：功能一 在 撿一 之前"
    body = git(pick_repo, "log", "-2", "--format=%B", "origin/main")
    assert f"(cherry picked from commit {feature})" in body
    assert git(pick_repo, "show", "origin/main~1:feature.txt") == \
        "兩邊都保留"
    assert "agent 解衝突" in outcome.result
    assert repo_report(outcome)["picked"] == [feature, c1]
    assert not _cherry_picking(pick_repo)
    assert _worktree_count(pick_repo) == 1


async def test_conflict_continue_is_signed(tmp_path, monkeypatch):
    repo, _bare = make_repo(tmp_path, "JSAI-Web")
    feature = _first_feature_sha(repo)
    _stable_conflict(repo)
    _break_gpg(repo)
    _scenario(monkeypatch, "conflict_nocommit")
    cfg = make_config(tmp_path, {"JSAI-Web": repo},
                      agent_signing_key=_ssh_key(tmp_path))

    outcome = await executor(cfg, _RecordingHub()).execute(
        make_pick_run([pick_entry([feature])]))

    assert outcome.status == "done", outcome.result
    assert "BEGIN SSH SIGNATURE" in git(repo, "cat-file", "-p", "main")


@pytest.mark.parametrize("scenario, why", [
    ("max_turns", "解衝突 agent 沒有完成"),
    ("conflict_orig", "未解的衝突"),
    ("conflict_markers", "衝突標記"),
    ("conflict_resolve", "cherry-pick 已經不在進行中"),  # agent 自己 commit
])
async def test_conflict_agent_failure_restores_and_pushes_nothing(
        tmp_path, pick_repo, monkeypatch, scenario, why):
    """第一顆乾淨撿進去、第二顆衝突而 agent 沒收好 ⇒ 兩顆都退回、什麼都不推。"""
    git(pick_repo, "checkout", "develop")
    clean, = add_commits(pick_repo, [("a.txt", "甲\n", "撿一")])
    # 「功能一」之前就在 develop 上，git 順序在 撿一 之前；改成讓衝突的在後面：
    # 在 develop 上再改一次 feature.txt，穩定分支那邊也建一份不同的 feature.txt
    late, = add_commits(pick_repo, [("feature.txt", "改過\n", "改功能")])
    before = _stable_conflict(pick_repo)
    _scenario(monkeypatch, scenario)
    cfg = make_config(tmp_path, {"JSAI-Web": pick_repo})

    outcome = await executor(cfg, _RecordingHub()).execute(
        make_pick_run([pick_entry([clean, late])]))

    assert (outcome.status, outcome.reason) == ("failed", "release_partial")
    assert "release_pick_conflict" in outcome.result
    assert why in outcome.result
    assert repo_report(outcome) is None
    _assert_untouched(pick_repo, before)
    assert "撿一" not in subjects(pick_repo, "main"), "第一顆也要退回"


async def test_failed_pick_restores_the_worktree_head(tmp_path, pick_repo,
                                                      monkeypatch):
    """暫存 worktree 的 HEAD 要確實退回撿之前那一顆（使用者的 repo 看不出來，
    因為失敗的 repo 本來就不會被對齊；所以在對齊那一步直接看 worktree）。"""
    from chatroom_runner.run import RunExecutor
    clean, = add_commits(pick_repo, [("a.txt", "甲\n", "撿一")])
    late, = add_commits(pick_repo, [("feature.txt", "改過\n", "改功能")])
    before = _stable_conflict(pick_repo)
    _scenario(monkeypatch, "max_turns")
    seen: dict[str, str] = {}
    original = RunExecutor._align_local_stable

    async def spy(self, repo, work, res, local_before):
        seen["head"] = await gitops.head_sha(work.path)
        seen["pick"] = str(_cherry_picking(work.path))
        return await original(self, repo, work, res, local_before)

    monkeypatch.setattr(RunExecutor, "_align_local_stable", spy)
    cfg = make_config(tmp_path, {"JSAI-Web": pick_repo})

    outcome = await executor(cfg, _RecordingHub()).execute(
        make_pick_run([pick_entry([clean, late])]))

    assert outcome.status == "failed"
    assert seen["head"] == before, "worktree 的 HEAD 沒有退回撿之前那一顆"
    assert seen["pick"] == "False"


# ── 推送失敗後重按：不重複撿 ───────────────────────────────────

@pytest.mark.parametrize("user_on_stable", [False, True])
async def test_retry_after_push_failure_does_not_pick_twice(
        tmp_path, user_on_stable):
    repo, bare = make_repo(tmp_path, "JSAI-Web")
    c1, c2, c3 = three(repo)
    origin_before = git(repo, "rev-parse", "origin/main")
    if user_on_stable:
        # 使用者站在穩定分支上：本機 main 不會被移動，補推全靠 resume_head
        git(repo, "checkout", "main")
    cfg = make_config(tmp_path, {"JSAI-Web": repo})
    _reject_hook(bare, "exit 1")

    first = await executor(cfg, _RecordingHub()).execute(
        make_pick_run([pick_entry([c1, c3])]))

    assert first.status == "failed"
    assert "release_push_failed" in first.result
    item = repo_report(first)
    assert item is not None and "picked" not in item, \
        "push 沒成功的 repo 不能宣稱 picked"
    resume = item["head_after"]
    assert resume and resume != origin_before
    assert git(repo, "rev-parse", "origin/main") == origin_before

    (bare / "hooks" / "pre-receive").unlink()
    second = await executor(cfg, _RecordingHub()).execute(
        make_pick_run([pick_entry([c3, c1], resume_head=resume)],
                      run_id="r-pick-2"))

    assert (second.status, second.reason) == ("done", "released"), \
        second.result
    log = subjects(repo, "origin/main")
    assert log[:2] == ["撿三", "撿一"]
    assert log.count("撿一") == 1 and log.count("撿三") == 1, "不能重複撿"
    assert git(repo, "rev-list", "--count", f"{origin_before}..origin/main") \
        == "2", "沒有空 commit"
    assert repo_report(second)["picked"] == [c1, c3]
    assert not _cherry_picking(repo)
    # 起點是 origin：上次沒推出去的重新撿，不靠 resume，也不重複
    assert "撿了 2 顆" in second.result


async def test_already_picked_commit_is_recognised_even_after_later_edits(
        tmp_path, pick_repo):
    """穩定分支上有 `(cherry picked from commit <sha>)`，而且之後那個檔又被
    改過：再撿一次不是空 commit、而是會衝突——要靠出處行認出來略過。"""
    c1, _c2, _c3 = three(pick_repo)
    cfg = make_config(tmp_path, {"JSAI-Web": pick_repo})
    first = await executor(cfg, _RecordingHub()).execute(
        make_pick_run([pick_entry([c1])]))
    assert first.status == "done", first.result
    _same_content_on_main(pick_repo, "a.txt", "甲，又改過\n", "之後又改了")
    before = git(pick_repo, "rev-parse", "origin/main")

    again = await executor(cfg, _RecordingHub()).execute(
        make_pick_run([pick_entry([c1])], run_id="r-pick-2"))

    assert (again.status, again.reason) == ("done", "released"), again.result
    assert "release_nothing_to_merge" in again.result
    assert git(pick_repo, "rev-parse", "origin/main") == before
    assert repo_report(again)["picked"] == [c1]


# ── 部分 repo 失敗、多 repo ────────────────────────────────────

async def test_partial_failure_only_successful_repo_has_picked(tmp_path):
    good, _ = make_repo(tmp_path, "JSAI-Web")
    bad, _ = make_repo(tmp_path, "JSAI-Api")
    g1, _g2, _g3 = three(good)
    b1, _b2, _b3 = three(bad)
    bad_before = git(bad, "rev-parse", "main")
    cfg = make_config(tmp_path, {"JSAI-Web": good, "JSAI-Api": bad})

    outcome = await executor(cfg, _RecordingHub()).execute(
        make_pick_run([pick_entry([g1], "JSAI-Web"),
                       pick_entry([b1, "f" * 40], "JSAI-Api")]))

    assert (outcome.status, outcome.reason) == ("failed", "release_partial")
    ok = repo_report(outcome, "JSAI-Web")
    assert ok["picked"] == [g1]
    assert repo_report(outcome, "JSAI-Api") is None
    assert "撿一" in subjects(good, "origin/main")
    _assert_untouched(bad, bad_before)


async def test_multi_repo_picks_each_its_own_commits(tmp_path):
    web, _ = make_repo(tmp_path, "JSAI-Web")
    api, _ = make_repo(tmp_path, "JSAI-Api")
    w1, w2, _w3 = three(web)
    a1, a2, a3 = three(api)
    cfg = make_config(tmp_path, {"JSAI-Web": web, "JSAI-Api": api})

    outcome = await executor(cfg, _RecordingHub()).execute(
        make_pick_run([pick_entry([w2], "JSAI-Web"),
                       pick_entry([a3, a1], "JSAI-Api")]))

    assert outcome.status == "done", outcome.result
    assert subjects(web, "origin/main")[0] == "撿二"
    assert "撿一" not in subjects(web, "origin/main")
    assert subjects(api, "origin/main")[:2] == ["撿三", "撿一"]
    assert "撿二" not in subjects(api, "origin/main")
    assert repo_report(outcome, "JSAI-Web")["picked"] == [w2]
    assert repo_report(outcome, "JSAI-Api")["picked"] == [a1, a3]
    assert "已上版 1 顆" in outcome.result and "已上版 2 顆" in outcome.result


# ── tag：同一週期上版多次 ───────────────────────────────────────

async def test_tag_pointing_somewhere_unrelated_still_fails_but_keeps_picked(
        tmp_path, pick_repo):
    c1, _c2, _c3 = three(pick_repo)
    git(pick_repo, "tag", "-a", "v1.0.0", "develop", "-m", "別條線上的")
    cfg = make_config(tmp_path, {"JSAI-Web": pick_repo})

    outcome = await executor(cfg, _RecordingHub()).execute(
        make_pick_run([pick_entry([c1])], tag="v1.0.0"))

    assert (outcome.status, outcome.reason) == ("failed", "release_partial")
    assert "release_tag_exists" in outcome.result
    # commit 已經推上去了：picked 如實回報，下次不會再撿
    assert repo_report(outcome)["picked"] == [c1]
    assert "撿一" in subjects(pick_repo, "origin/main")


# ── release_fix（挑選模式）──────────────────────────────────────

def make_pick_fix_run(repos, *, tag: str = ""):
    run = make_fix_run(repos, tag=tag)
    run["spec"]["mode"] = "pick"
    run["spec"]["stages"] = [{"checklist_id": "cl-1", "title": "階段一"}]
    return run


async def test_release_fix_verifies_picks_not_the_whole_source(
        tmp_path, pick_repo, monkeypatch):
    """來源分支上還有沒勾選的 commit：整支合併那套驗證在這裡永遠不會過，
    挑選模式要改驗「勾選的那幾顆」。"""
    c1, c2, c3 = three(pick_repo)
    cfg = make_config(tmp_path, {"JSAI-Web": pick_repo})
    first = await executor(cfg, _RecordingHub()).execute(
        make_pick_run([pick_entry([c1, c3])]))
    assert first.status == "done", first.result
    origin_before = git(pick_repo, "rev-parse", "origin/main")
    _fix_env(monkeypatch, "release_fix_report_only")

    done = await executor(cfg, _RecordingHub()).execute(
        make_pick_fix_run([pick_entry([c1, c3])]))
    not_landed = await executor(cfg, _RecordingHub()).execute(
        make_pick_fix_run([pick_entry([c1, c2])]))

    assert (done.status, done.reason) == ("done", "release_verified"), \
        done.result
    assert (not_landed.status, not_landed.reason) == (
        "failed", "release_fix_incomplete")
    assert git(pick_repo, "rev-parse", "origin/main") == origin_before
    assert _worktree_count(pick_repo) == 1


async def test_release_fix_pick_without_a_commit_list_fails_closed(
        tmp_path, pick_repo, monkeypatch):
    three(pick_repo)
    cfg = make_config(tmp_path, {"JSAI-Web": pick_repo})
    _fix_env(monkeypatch, "release_fix_report_only")

    outcome = await executor(cfg, _RecordingHub()).execute(
        make_pick_fix_run([entry()]))

    assert (outcome.status, outcome.reason) == ("failed",
                                                "release_fix_incomplete")
    assert "挑選清單" in outcome.result


async def test_release_fix_pick_cannot_push_the_stable_branch(tmp_path,
                                                             pick_repo):
    """挑選模式的修復 agent：守衛的分支白名單是空的，只留 tag。"""
    import json
    c1, _c2, _c3 = three(pick_repo)
    cfg = make_config(tmp_path, {"JSAI-Web": pick_repo})
    ex = executor(cfg, _RecordingHub())

    await ex.execute(make_pick_fix_run([pick_entry([c1])], tag="v1.0.0"))

    guard = json.loads((tmp_path / "state" / "runs" / "r-fix"
                        / "guard.json").read_text(encoding="utf-8"))
    assert guard["release_push"] == {"branches": [], "tags": ["v1.0.0"],
                                     "pick": True}


def test_release_fix_prompt_for_pick_mode_forbids_merging_the_source():
    from chatroom_runner import prompts
    items = [{"name": "JSAI-Web", "worktree": "/tmp/wt", "stable": "main",
              "source": "develop", "commits": ["a" * 40, "b" * 40]}]
    block = prompts.pick_mode_block(
        {"stages": [{"checklist_id": "cl-1", "title": "階段一"}]}, items)
    assert "不要" in block and "merge" in block and "階段一" in block
    assert "第 2～4 步全部不適用" in block
    listed = prompts.release_fix_repos_block(items)
    assert "aaaaaaaa" in listed and "bbbbbbbb" in listed
    assert "合併訊息" not in listed


# ── 審查補修 A：起點一律是 origin/<stable>，不帶出上次或本機領先的東西 ──

async def test_reselect_after_push_failure_does_not_push_the_old_picks(
        tmp_path):
    """第一次勾 [c1,c3]、push 失敗；第二次只勾 [c2] 並帶回 resume_head：
    origin 只能多 c2，不能連上次撿好但這次沒勾的 c1、c3 一起推出去。"""
    repo, bare = make_repo(tmp_path, "JSAI-Web")
    c1, c2, c3 = three(repo)
    cfg = make_config(tmp_path, {"JSAI-Web": repo})
    _reject_hook(bare, "exit 1")
    first = await executor(cfg, _RecordingHub()).execute(
        make_pick_run([pick_entry([c1, c3])]))
    assert first.status == "failed"
    resume = repo_report(first)["head_after"]
    (bare / "hooks" / "pre-receive").unlink()
    origin_before = git(repo, "rev-parse", "origin/main")

    second = await executor(cfg, _RecordingHub()).execute(
        make_pick_run([pick_entry([c2], resume_head=resume)],
                      run_id="r-pick-2"))

    assert second.status == "done", second.result
    log = subjects(repo, "origin/main")
    assert log[0] == "撿二"
    assert "撿一" not in log and "撿三" not in log
    assert git(repo, "rev-list", "--count",
               f"{origin_before}..origin/main") == "1"
    assert repo_report(second)["picked"] == [c2]


async def test_local_stable_ahead_is_neither_pushed_nor_lost(tmp_path):
    repo, _bare = make_repo(tmp_path, "JSAI-Web")
    c1, _c2, _c3 = three(repo)
    git(repo, "checkout", "main")
    (repo / "wip.txt").write_text("wip\n", encoding="utf-8")
    git(repo, "add", "wip.txt")
    git(repo, "commit", "-m", "本機未推的 WIP")
    wip = git(repo, "rev-parse", "main")
    git(repo, "checkout", "develop")
    cfg = make_config(tmp_path, {"JSAI-Web": repo})

    outcome = await executor(cfg, _RecordingHub()).execute(
        make_pick_run([pick_entry([c1])]))

    assert outcome.status == "done", outcome.result
    assert "本機未推的 WIP" not in subjects(repo, "origin/main")
    assert subjects(repo, "origin/main")[0] == "撿一"
    # 使用者的本機穩定分支一個字都沒動
    assert git(repo, "rev-parse", "main") == wip
    assert "未推" in outcome.result and "沒有移動" in outcome.result


async def test_resume_head_is_ignored_in_pick_mode(tmp_path):
    repo, _bare = make_repo(tmp_path, "JSAI-Web")
    c1, _c2, _c3 = three(repo)
    git(repo, "checkout", "main")
    (repo / "wip.txt").write_text("wip\n", encoding="utf-8")
    git(repo, "add", "wip.txt")
    git(repo, "commit", "-m", "本機未推的 WIP")
    resume = git(repo, "rev-parse", "main")
    git(repo, "checkout", "develop")
    cfg = make_config(tmp_path, {"JSAI-Web": repo})

    outcome = await executor(cfg, _RecordingHub()).execute(
        make_pick_run([pick_entry([c1], resume_head=resume)]))

    assert outcome.status == "done", outcome.result
    assert "本機未推的 WIP" not in subjects(repo, "origin/main")


def test_range_check_flags_commits_that_are_not_requested_picks():
    from chatroom_runner import gitops
    sha = "a" * 40
    good = f"撿一\n\n(cherry picked from commit {sha})"
    assert gitops.provenance(good) == sha
    assert gitops.foreign_in_range(
        [("1" * 40, ["0" * 40], good)], {sha}) == []
    assert gitops.foreign_in_range(
        [("2" * 40, ["0" * 40], "WIP")], {sha}) == ["2" * 8]
    assert gitops.foreign_in_range(
        [("3" * 40, ["0" * 40, "9" * 40], good)], {sha}) == ["3" * 8]
    assert gitops.foreign_in_range(
        [("4" * 40, ["0" * 40], good)], {"b" * 40}) == ["4" * 8]


# ── 審查補修 B：出處行只認最後一行，且要過內容對照 ─────────────

def test_provenance_only_counts_the_last_line():
    from chatroom_runner import gitops
    a, b = "a" * 40, "b" * 40
    assert gitops.provenance(
        f"標題\n\n(cherry picked from commit {a})\n"
        f"(cherry picked from commit {b})\n") == b
    assert gitops.provenance(
        f"標題\n\n(cherry picked from commit {a})\n後面還有字") == ""
    assert gitops.provenance("沒有出處") == ""


async def test_forged_provenance_line_does_not_count_as_picked(tmp_path):
    repo, _bare = make_repo(tmp_path, "JSAI-Web")
    (c1,) = add_commits(repo, [("a.txt", "甲\n", "撿一")])
    (c2,) = add_commits(repo, [("b.txt", "乙\n",
                                f"撿二\n\n(cherry picked from commit {c1})")])
    cfg = make_config(tmp_path, {"JSAI-Web": repo})
    first = await executor(cfg, _RecordingHub()).execute(
        make_pick_run([pick_entry([c2])]))
    assert first.status == "done", first.result

    second = await executor(cfg, _RecordingHub()).execute(
        make_pick_run([pick_entry([c1])], run_id="r-pick-2"))

    assert second.status == "done", second.result
    assert "a.txt" in git(repo, "ls-tree", "--name-only",
                          "origin/main").split(), "a.txt 沒有進穩定分支"
    assert repo_report(second)["picked"] == [c1]
    assert second.result.count("release_nothing_to_merge") == 0


async def test_matching_provenance_with_different_content_is_not_picked(
        tmp_path):
    """穩定分支上有一顆訊息出處行指到 c1、內容卻不是 c1 的 commit：不算已撿。"""
    repo, _bare = make_repo(tmp_path, "JSAI-Web")
    c1, _c2, _c3 = three(repo)
    git(repo, "checkout", "main")
    (repo / "other.txt").write_text("不相干\n", encoding="utf-8")
    git(repo, "add", "other.txt")
    git(repo, "commit", "-m",
        f"手動\n\n(cherry picked from commit {c1})")
    git(repo, "push", "origin", "main")
    git(repo, "checkout", "develop")
    cfg = make_config(tmp_path, {"JSAI-Web": repo})

    outcome = await executor(cfg, _RecordingHub()).execute(
        make_pick_run([pick_entry([c1])]))

    assert outcome.status == "done", outcome.result
    assert "a.txt" in git(repo, "ls-tree", "--name-only",
                          "origin/main").split()


# ── 審查補修 C：fail closed ────────────────────────────────────

async def test_commits_without_pick_mode_fail_closed(tmp_path, pick_repo):
    c1, _c2, _c3 = three(pick_repo)
    before = git(pick_repo, "rev-parse", "main")
    cfg = make_config(tmp_path, {"JSAI-Web": pick_repo})
    run = make_run([pick_entry([c1])])  # 沒有 mode

    outcome = await executor(cfg, _RecordingHub()).execute(run)

    assert (outcome.status, outcome.reason) == ("failed",
                                                "release_mode_mismatch")
    _assert_untouched(pick_repo, before)


async def test_release_fix_commits_without_pick_mode_fail_closed(
        tmp_path, pick_repo, monkeypatch):
    c1, _c2, _c3 = three(pick_repo)
    cfg = make_config(tmp_path, {"JSAI-Web": pick_repo})
    _fix_env(monkeypatch, "release_fix_push")

    outcome = await executor(cfg, _RecordingHub()).execute(
        make_fix_run([pick_entry([c1])]))

    assert (outcome.status, outcome.reason) == ("failed",
                                                "release_mode_mismatch")
    assert "功能一" not in git(pick_repo, "log", "origin/main", "--format=%s")


# ── 審查補修 D：宣告能力 ───────────────────────────────────────

async def test_dashboard_declares_release_pick_capability(tmp_path,
                                                          pick_repo):
    from chatroom_runner import dashboard
    cfg = make_config(tmp_path, {"JSAI-Web": pick_repo})

    view = await dashboard.build(cfg, {}, "ok", None, "", [], 0,
                                 dashboard.RunnerRuntime())

    assert view["capabilities"] == ["release_pick"]


# ── 審查補修 E：未暫存的修改要抓得到（第一個檔也是）─────────────

async def test_unstaged_edit_by_the_agent_fails_the_pick(tmp_path, pick_repo,
                                                         monkeypatch):
    feature = _first_feature_sha(pick_repo)
    before = _stable_conflict(pick_repo)
    _scenario(monkeypatch, "conflict_dirty")
    cfg = make_config(tmp_path, {"JSAI-Web": pick_repo})

    outcome = await executor(cfg, _RecordingHub()).execute(
        make_pick_run([pick_entry([feature])]))

    assert (outcome.status, outcome.reason) == ("failed", "release_partial")
    assert "未暫存" in outcome.result and "README.md" in outcome.result
    _assert_untouched(pick_repo, before)


# ── 審查補修 F：挑選模式的 release_fix 守衛 ────────────────────

@pytest.mark.parametrize("command", [
    "git merge --no-ff develop -m x", "git merge --abort",
    "git commit -m x", "git checkout main", "git switch main",
])
def test_pick_release_fix_guard_denies_history_changing_commands(
        tmp_path, command):
    from chatroom_runner.guard import GuardContext, check_command
    wt = tmp_path / "wt"
    wt.mkdir()
    ctx = GuardContext(
        cwd=wt, repo_roots=[wt], allowed_branches=["main"],
        allowed_domains=["github.com"],
        release_push={"branches": [], "tags": ["v1.0.0"], "pick": True})
    assert not check_command(command, ctx).allowed
    allowed = check_command("git push origin v1.0.0", ctx)
    assert allowed.allowed
    assert check_command("git merge-base origin/main develop", ctx).allowed


async def test_release_fix_pick_marks_the_guard_and_checks_the_tag_target(
        tmp_path, pick_repo, monkeypatch):
    import json
    c1, _c2, _c3 = three(pick_repo)
    cfg = make_config(tmp_path, {"JSAI-Web": pick_repo})
    first = await executor(cfg, _RecordingHub()).execute(
        make_pick_run([pick_entry([c1])], tag="v1.0.0"))
    assert first.status == "done", first.result
    # tag 被改指到來源分支上沒進穩定分支的 commit 並推上去：不能算上板成功
    git(pick_repo, "tag", "-f", "-a", "v1.0.0", "develop", "-m", "歪的")
    git(pick_repo, "push", "-f", "origin", "v1.0.0")
    _fix_env(monkeypatch, "release_fix_report_only")

    outcome = await executor(cfg, _RecordingHub()).execute(
        make_pick_fix_run([pick_entry([c1])], tag="v1.0.0"))

    assert (outcome.status, outcome.reason) == ("failed",
                                                "release_fix_incomplete")
    assert "tag" in outcome.result
    guard = json.loads((tmp_path / "state" / "runs" / "r-fix"
                        / "guard.json").read_text(encoding="utf-8"))
    assert guard["release_push"]["pick"] is True


# ── 同名 tag：要使用者確認（move_tag）才強推，否則擋下 ─────────────

def _tag_target(repo, tag: str) -> str:
    out = git(repo, "ls-remote", "origin", f"refs/tags/{tag}",
              f"refs/tags/{tag}^{{}}").splitlines()
    peeled = [ln.split()[0] for ln in out if ln.endswith("^{}")]
    return (peeled or [ln.split()[0] for ln in out])[0] if out else ""


async def _first_release_with_tag(tmp_path, repo, shas, tag="v1.0.0"):
    cfg = make_config(tmp_path, {"JSAI-Web": repo})
    first = await executor(cfg, _RecordingHub()).execute(
        make_pick_run([pick_entry(shas)], tag=tag))
    assert first.status == "done", first.result
    return cfg


async def test_existing_remote_tag_without_move_tag_fails_and_touches_nothing(
        tmp_path, pick_repo):
    c1, c2, _c3 = three(pick_repo)
    cfg = await _first_release_with_tag(tmp_path, pick_repo, [c1])
    main_before = git(pick_repo, "rev-parse", "origin/main")
    tag_before = _tag_target(pick_repo, "v1.0.0")

    second = await executor(cfg, _RecordingHub()).execute(
        make_pick_run([pick_entry([c2])], tag="v1.0.0", run_id="r-pick-2"))

    assert (second.status, second.reason) == ("failed", "release_partial")
    assert "release_tag_exists" in second.result
    assert "v1.0.0" in second.result and "移動 tag" in second.result
    assert repo_report(second) is None
    assert git(pick_repo, "rev-parse", "origin/main") == main_before
    assert _tag_target(pick_repo, "v1.0.0") == tag_before
    assert "撿二" not in subjects(pick_repo, "origin/main"), "什麼都不能先撿"
    assert _worktree_count(pick_repo) == 1


@pytest.mark.parametrize("where", ["entry", "spec"])
async def test_move_tag_moves_only_that_tag_and_says_so(tmp_path, pick_repo,
                                                       where):
    c1, c2, _c3 = three(pick_repo)
    cfg = await _first_release_with_tag(tmp_path, pick_repo, [c1])
    old = _tag_target(pick_repo, "v1.0.0")
    run = make_pick_run(
        [pick_entry([c2], **({"move_tag": True} if where == "entry" else {}))],
        tag="v1.0.0", run_id="r-pick-2")
    if where == "spec":
        run["spec"]["move_tag"] = True

    second = await executor(cfg, _RecordingHub()).execute(run)

    assert (second.status, second.reason) == ("done", "released"), \
        second.result
    new_head = git(pick_repo, "rev-parse", "origin/main")
    assert _tag_target(pick_repo, "v1.0.0") == new_head
    assert f"已把 tag v1.0.0 從 {old[:8]} 移到 {new_head[:8]}" in second.result
    assert "撿二" in subjects(pick_repo, "origin/main")
    assert repo_report(second)["picked"] == [c2]
    # 分支沒有被強推：第一次上版的那顆仍在穩定分支的歷史裡
    assert "撿一" in subjects(pick_repo, "origin/main")


async def test_tag_already_at_the_result_needs_no_move_tag(tmp_path,
                                                          pick_repo):
    c1, _c2, _c3 = three(pick_repo)
    cfg = await _first_release_with_tag(tmp_path, pick_repo, [c1])
    before = git(pick_repo, "rev-parse", "origin/main")

    again = await executor(cfg, _RecordingHub()).execute(
        make_pick_run([pick_entry([c1])], tag="v1.0.0", run_id="r-pick-2"))

    assert (again.status, again.reason) == ("done", "released"), again.result
    assert git(pick_repo, "rev-parse", "origin/main") == before
    assert _tag_target(pick_repo, "v1.0.0") == before
    assert repo_report(again)["picked"] == [c1]


async def test_tag_conflict_in_one_repo_does_not_stop_the_others(tmp_path):
    web, _ = make_repo(tmp_path, "JSAI-Web")
    api, _ = make_repo(tmp_path, "JSAI-Api")
    w1, w2, _w3 = three(web)
    a1, _a2, _a3 = three(api)
    cfg = make_config(tmp_path, {"JSAI-Web": web, "JSAI-Api": api})
    first = await executor(cfg, _RecordingHub()).execute(
        make_pick_run([pick_entry([w1], "JSAI-Web")], tag="v1.0.0"))
    assert first.status == "done", first.result
    web_main = git(web, "rev-parse", "origin/main")

    second = await executor(cfg, _RecordingHub()).execute(
        make_pick_run([pick_entry([w2], "JSAI-Web"),
                       pick_entry([a1], "JSAI-Api")],
                      tag="v1.0.0", run_id="r-pick-2"))

    assert (second.status, second.reason) == ("failed", "release_partial")
    assert repo_report(second, "JSAI-Web") is None
    assert git(web, "rev-parse", "origin/main") == web_main
    assert repo_report(second, "JSAI-Api")["picked"] == [a1]
    assert _tag_target(api, "v1.0.0") == git(api, "rev-parse", "origin/main")
