"""git 的薄包裝（儀表板、工作樹守衛、push run 共用）。

只做兩件事：跑 git、把輸出切成結構。**不做判斷**——「這個分支能不能推」是
``config`` 與 ``run`` 的事，混進來的話同一條規則會在三個地方各寫一次
（PM 記憶：一條規則三端實作，有一端不一樣就湊出死局）。
"""

from __future__ import annotations

import asyncio
import re
from datetime import datetime, timezone
from dataclasses import dataclass, field
from pathlib import Path

from .procs import no_window_kwargs

# git ref 名的白名單：不以 `-` 開頭、不含空白與 `..`，只放行 `A-Za-z0-9._/-`。
# 與 Hub 端 `_GIT_REF_PATTERN` 同一條（PM 記憶：一條規則三端實作，有一端不
# 一樣就湊出死局）；這些值會原樣進 git argv，`-` 開頭就是一個 git 參數。
_GIT_REF_PATTERN = re.compile(r"^(?!-)(?!.*\.\.)[A-Za-z0-9._/-]+$")


def valid_ref_name(value: str) -> bool:
    """這個分支名／tag 名能不能安全地放進 git argv。"""
    return bool(_GIT_REF_PATTERN.match(value or ""))


# 未推送清單的格式：sha \x1f 標題 \x1f ISO 時間
_LOG_FORMAT = "%H%x1f%s%x1f%cI"


@dataclass
class GitResult:
    code: int
    out: str
    err: str

    @property
    def ok(self) -> bool:
        return self.code == 0


async def git(repo: Path, *args: str, timeout: float = 60.0) -> GitResult:
    try:
        proc = await asyncio.create_subprocess_exec(
            "git", *args, cwd=str(repo),
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
            **no_window_kwargs())
    except OSError as exc:
        # 路徑不存在（被搬走、被刪掉）時**回一筆失敗**，不要往上炸：
        # 儀表板要能顯示「這個 repo 讀不到」，而不是整份心跳生不出來
        return GitResult(127, "", f"起不了 git（{repo}）：{exc}")
    try:
        out, err = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except asyncio.TimeoutError:
        proc.kill()
        await proc.wait()
        return GitResult(124, "", f"git {' '.join(args)} 逾時")
    return GitResult(proc.returncode or 0,
                     out.decode("utf-8", "replace").strip(),
                     err.decode("utf-8", "replace").strip())


async def current_branch(repo: Path) -> str:
    res = await git(repo, "rev-parse", "--abbrev-ref", "HEAD")
    return res.out if res.ok else ""


async def head_sha(repo: Path) -> str:
    res = await git(repo, "rev-parse", "HEAD")
    return res.out if res.ok else ""


async def status_porcelain(repo: Path) -> list[str]:
    res = await git(repo, "status", "--porcelain")
    return [line for line in res.out.splitlines() if line.strip()]


async def has_upstream(repo: Path) -> bool:
    """目前分支有沒有設 upstream。沒有的話 ``git pull`` 根本無從比起。"""
    res = await git(repo, "rev-parse", "--abbrev-ref", "@{u}")
    return res.ok and bool(res.out)


async def fetch(repo: Path) -> GitResult:
    """把遠端現況抓下來。失敗（多半是網路）由呼叫端決定要不要擋。"""
    return await git(repo, "fetch")


@dataclass
class PullOutcome:
    """``pull --ff-only`` 的結果。

    ``ok`` 為假只有一個意思：**不能快轉**（分支分岔或遠端讀不到），不是
    「沒有更新」——已經是最新時 ``ok`` 仍為真。兩者混在同一個空字串裡的話，
    呼叫端沒辦法分開處理。
    """

    ok: bool
    summary: str


async def pull_ff(repo: Path) -> PullOutcome:
    before = await head_sha(repo)
    res = await git(repo, "pull", "--ff-only")
    if not res.ok:
        return PullOutcome(False, res.err or res.out)
    after = await head_sha(repo)
    if not before or before == after:
        return PullOutcome(True, "已是最新")
    counted = await git(repo, "rev-list", "--count", f"{before}..{after}")
    n = counted.out if counted.ok and counted.out else "?"
    return PullOutcome(True, f"已快轉 {n} 個 commit")


async def ahead_behind(repo: Path) -> tuple[int, int] | None:
    """目前分支相對 upstream 的 (本機領先, 本機落後)。讀不到回 ``None``。"""
    res = await git(repo, "rev-list", "--left-right", "--count", "HEAD...@{u}")
    parts = res.out.split() if res.ok else []
    if len(parts) != 2 or not all(p.isdigit() for p in parts):
        return None
    return int(parts[0]), int(parts[1])


async def short_head(repo: Path) -> str:
    res = await git(repo, "rev-parse", "--short", "HEAD")
    return res.out if res.ok else ""


@dataclass
class MergeOutcome:
    """``merge_upstream`` 的結果。

    ``ok`` 為假時工作樹已經還原到合併前（``restored`` 為真）；``restored``
    為假代表連還原都失敗，呼叫端要把這件事講出來，不能假裝乾淨。
    """

    ok: bool
    summary: str
    restored: bool = True


async def merge_upstream(repo: Path,
                         extra: list[str] | None = None) -> MergeOutcome:
    """把 upstream 合進目前分支（分岔時用；呼叫端確認過工作樹乾淨）。

    merge commit 走呼叫端給的 ``extra``（`-c` 簽章參數），**不**帶
    ``--no-verify``／``--no-gpg-sign``。任何原因失敗都先還原：``merge --abort``，
    收不掉（例如合併根本沒開始）就硬退回合併前的 HEAD，再驗 HEAD、
    MERGE_HEAD 與工作樹。還原放 finally，取消時也會跑。
    """
    before = await head_sha(repo)
    merged = False
    res = GitResult(1, "", "")
    try:
        res = await git(repo, *(extra or []), "merge", "--no-edit", "@{u}")
        merged = res.ok
    finally:
        if not merged:
            restored = await _restore_after_failed_merge(repo, before)
    if merged:
        return MergeOutcome(True, "已合併")
    return MergeOutcome(False, res.err or res.out or f"git 結束碼 {res.code}",
                        restored)


async def _restore_after_failed_merge(repo: Path, before: str) -> bool:
    await merge_abort(repo)
    if before and await head_sha(repo) != before:
        await reset_hard(repo, before)
    still_merging = (await git(repo, "rev-parse", "-q", "--verify",
                               "MERGE_HEAD")).ok
    return (not still_merging
            and (not before or await head_sha(repo) == before)
            and not await status_porcelain(repo))


@dataclass
class Commit:
    sha: str
    title: str
    at: str

    def to_dict(self) -> dict:
        return {"sha": self.sha, "title": self.title, "at": self.at}


async def unpushed(repo: Path, branch: str) -> list[Commit]:
    """``origin/<branch>..<branch>`` 的 commit。

    遠端沒有這條分支時 git 會失敗——那時回空清單而不是炸：「還沒推過的新分支」
    與「git 壞了」在儀表板上要分得開，後者由 ``dirty``／錯誤欄位講。
    """
    res = await git(repo, "log", f"origin/{branch}..{branch}",
                    f"--format={_LOG_FORMAT}")
    if not res.ok:
        return []
    commits: list[Commit] = []
    for line in res.out.splitlines():
        parts = line.split("\x1f")
        if len(parts) == 3:
            commits.append(Commit(parts[0], parts[1], parts[2]))
    return commits


@dataclass
class RepoSnapshot:
    """run 開始前後各拍一張，比對出「這一輪動了什麼」（§5.5）。"""

    branch: str = ""
    head: str = ""
    dirty: list[str] = field(default_factory=list)

    def to_dict(self) -> dict:
        return {"branch": self.branch, "head": self.head,
                "dirty": list(self.dirty)}


async def snapshot(repo: Path) -> RepoSnapshot:
    return RepoSnapshot(branch=await current_branch(repo),
                        head=await head_sha(repo),
                        dirty=await status_porcelain(repo))


# ---------- 每顆 commit 的追蹤（規格 5a）----------
#
# 一樣不做判斷：只把 `head_before..head_after` 的 commit 取成結構。要不要
# 回報、取不到怎麼辦由 `run` 決定。

COMMIT_LIMIT = 200          # 單一 repo 最多回報幾顆（超過取最新的）
COMMIT_FILES_LIMIT = 200    # 單顆 commit 最多列幾個異動檔案
COMMIT_SUBJECT_MAX = 200
_COMMIT_SEP = "\x1e"
_FIELD_SEP = "\x1f"
# 訊息最後一段 trailer 區塊裡的 `Chatroom-Card: <卡片 id 前 8 碼起>`。
# 鍵名大小寫不敏感；值只收小寫十六進位 8～32 碼，其他一律當沒有
_CARD_KEY_RE = re.compile(r"^chatroom-card\s*:\s*(.*?)\s*$", re.IGNORECASE)
_CARD_VALUE_RE = re.compile(r"^[0-9a-f]{8,32}$")


def parse_card_trailer(message: str) -> str:
    """commit 訊息**最後一段**裡的 ``Chatroom-Card`` 值；沒有或不合格回空字串。
    多行時取最後一行。"""
    paragraphs = [p for p in re.split(r"\n\s*\n", (message or "").strip())
                  if p.strip()]
    if not paragraphs:
        return ""
    last = ""
    for line in paragraphs[-1].splitlines():
        m = _CARD_KEY_RE.match(line.strip())
        if m:
            last = m.group(1)
    return last if _CARD_VALUE_RE.match(last) else ""


async def _commit_files(repo: Path, sha: str, is_merge: bool) -> list[str] | None:
    if is_merge:
        # merge commit 對第一個 parent 比（它帶進了哪些變更）
        res = await git(repo, "diff", "--name-only", "-z", f"{sha}^1", sha)
    else:
        res = await git(repo, "diff-tree", "--root", "-r", "--name-only",
                        "--no-commit-id", "-z", sha)
    if not res.ok:
        return None
    return [p for p in res.out.split("\0") if p]


async def commits_between(repo: Path, base: str, head: str) -> dict | None:
    """``git rev-list --reverse base..head`` 的每一顆（由舊到新）。

    回 ``{"commits": [...], "commits_truncated": bool, "range_rewritten":
    bool}``；git 任何一步失敗回 ``None``（與「沒有 commit」分得開）。每顆
    ``{sha, subject, files, files_truncated, is_merge, card}``。merge commit
    照列並標 ``is_merge``。``base`` 不是 ``head`` 的祖先（歷史被改寫）時仍
    用 ``base..head`` 取到的集合，標 ``range_rewritten``。
    """
    res = await git(repo, "log", f"-n{COMMIT_LIMIT + 1}", "--no-color",
                    f"--format=%H{_FIELD_SEP}%P{_FIELD_SEP}%B{_COMMIT_SEP}",
                    f"{base}..{head}")
    if not res.ok:
        return None
    records = [r.strip("\n") for r in res.out.split(_COMMIT_SEP)
               if r.strip()]
    truncated = len(records) > COMMIT_LIMIT
    records = records[:COMMIT_LIMIT]
    commits: list[dict] = []
    for rec in reversed(records):
        parts = rec.split(_FIELD_SEP, 2)
        if len(parts) != 3:
            return None
        sha, parents, message = parts[0].strip(), parts[1].split(), parts[2]
        files = await _commit_files(repo, sha, len(parents) > 1)
        if files is None:
            return None
        subject = (message.strip().splitlines() or [""])[0]
        commits.append({
            "sha": sha,
            "subject": subject[:COMMIT_SUBJECT_MAX],
            "files": files[:COMMIT_FILES_LIMIT],
            "files_truncated": len(files) > COMMIT_FILES_LIMIT,
            "is_merge": len(parents) > 1,
            "card": parse_card_trailer(message),
        })
    return {"commits": commits, "commits_truncated": truncated,
            "range_rewritten": not await is_ancestor(repo, base, head)}


def diff_snapshots(before: RepoSnapshot, after: RepoSnapshot) -> dict:
    """兩張快照的差。**不自動 stash、不自動還原**——未 commit 的東西由 agent
    在收工摘要列出，執行器只負責讓它在紀錄裡講得出來。"""
    before_set = set(before.dirty)
    after_set = set(after.dirty)
    return {
        "branch_changed": before.branch != after.branch,
        "branch_before": before.branch,
        "branch_after": after.branch,
        "head_changed": before.head != after.head,
        "head_before": before.head,
        "head_after": after.head,
        "new_dirty": sorted(after_set - before_set),
        "resolved_dirty": sorted(before_set - after_set),
    }


# ---------- 上板（release）用的薄包裝 ----------
#
# 一樣**不做判斷**：要不要合、合不合得起來由 `run._release` 決定，這裡只負責
# 把指令跑出來、把輸出切成結構。`extra` 是要插在子指令前的 `-c key=value`
# 之類的全域參數（推送憑證走這條，見 `run.RunExecutor._push_credential_args`）。


async def ref_exists(repo: Path, ref: str) -> bool:
    """本機看得到這個 ref 嗎。``origin/<b>`` 也走同一條。"""
    if not ref:
        return False
    res = await git(repo, "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}")
    return res.ok and bool(res.out)


async def rev_parse(repo: Path, ref: str) -> str:
    """一個 ref 指到哪一顆。讀不到回空字串。"""
    res = await git(repo, "rev-parse", "--verify", "--quiet",
                    f"{ref}^{{commit}}")
    return res.out if res.ok else ""


async def is_ancestor(repo: Path, ancestor: str, descendant: str) -> bool:
    """``ancestor`` 是不是 ``descendant`` 的祖先（同一顆也算）。

    ``merge-base --is-ancestor`` 用離開碼回答：0 是、1 不是。其他碼（壞掉的
    ref、git 起不來）一律當成「不是」——這裡的呼叫端拿它決定要不要合，答不
    出來時保守處理比猜一個方向安全。
    """
    res = await git(repo, "merge-base", "--is-ancestor", ancestor, descendant)
    return res.code == 0


@dataclass
class BranchRef:
    """``resolve_branch`` 的結果。

    ``ref`` 是**可以直接拿去 merge 的那一條**；兩邊都沒有、或本機與 origin
    已經分岔時它是空字串，那兩種要靠 ``exists``／``diverged`` 分開——「這條
    分支不存在」與「兩邊各走各的」的處置完全不同。
    """

    ref: str = ""
    local_sha: str = ""
    remote_sha: str = ""
    diverged: bool = False

    @property
    def exists(self) -> bool:
        """本機或 origin 至少有一邊看得到這條分支。"""
        return bool(self.ref) or self.diverged


async def resolve_branch(repo: Path, branch: str) -> BranchRef:
    """挑出這條分支**該拿去合的那一顆**（fetch 之後呼叫才有意義）。

    🚨 不能無條件優先本機（審查 09/22）：fetch 回來的 ``origin/<b>`` 比本機
    新時，用本機的 tip 去合會併進一份**舊的**來源，然後回報成功——人類看到
    綠燈，而遠端上的那幾顆根本沒上板。所以兩邊都在時比祖先關係：

    - 本機是 ``origin/<b>`` 的祖先（含相同）→ 用 ``origin/<b>``。
    - ``origin/<b>`` 是本機的祖先 → 用本機（本機領先，多半是剛 commit 完）。
    - 互不是祖先 ⇒ **分岔**：不挑，回 ``diverged``，由呼叫端收成錯誤。
      這裡不做判斷（見模組開頭），但「挑哪一邊」在分岔時沒有安全的答案。
    """
    local_sha = await rev_parse(repo, branch) if branch else ""
    remote = f"origin/{branch}" if branch else ""
    remote_sha = await rev_parse(repo, remote) if branch else ""
    if not local_sha and not remote_sha:
        return BranchRef()
    if not remote_sha:
        return BranchRef(ref=branch, local_sha=local_sha)
    if not local_sha:
        return BranchRef(ref=remote, remote_sha=remote_sha)
    if local_sha == remote_sha:
        return BranchRef(ref=branch, local_sha=local_sha,
                         remote_sha=remote_sha)
    if await is_ancestor(repo, local_sha, remote_sha):
        return BranchRef(ref=remote, local_sha=local_sha,
                         remote_sha=remote_sha)
    if await is_ancestor(repo, remote_sha, local_sha):
        return BranchRef(ref=branch, local_sha=local_sha,
                         remote_sha=remote_sha)
    return BranchRef(local_sha=local_sha, remote_sha=remote_sha,
                     diverged=True)


async def checkout(repo: Path, branch: str) -> GitResult:
    """切到既有的本機分支。"""
    return await git(repo, "checkout", branch)


async def checkout_tracking(repo: Path, branch: str) -> GitResult:
    """本機還沒有這條分支時，從 ``origin/<b>`` 建一條出來並切過去。"""
    return await git(repo, "checkout", "-b", branch, f"origin/{branch}")


async def pull_ff_branch(repo: Path, branch: str,
                         extra: list[str] | None = None) -> GitResult:
    return await git(repo, *(extra or []), "pull", "--ff-only", "origin",
                     branch)


async def merge_no_ff(repo: Path, ref: str, message: str,
                      extra: list[str] | None = None) -> GitResult:
    return await git(repo, *(extra or []), "merge", "--no-ff", ref, "-m",
                     message)


async def merge_squash(repo: Path, ref: str,
                       extra: list[str] | None = None) -> GitResult:
    """``merge --squash`` **只把變更放進索引**，commit 要另外下（見 `commit`）。"""
    return await git(repo, *(extra or []), "merge", "--squash", ref)


async def merge_ff_only(repo: Path, ref: str,
                        extra: list[str] | None = None) -> GitResult:
    return await git(repo, *(extra or []), "merge", "--ff-only", ref)


async def commit(repo: Path, message: str,
                 extra: list[str] | None = None) -> GitResult:
    return await git(repo, *(extra or []), "commit", "-m", message)


async def merge_abort(repo: Path) -> GitResult:
    """把合到一半的狀態收掉。沒有在合併中時 git 會失敗，呼叫端不必在意。"""
    return await git(repo, "merge", "--abort")


async def reset_hard(repo: Path, ref: str) -> GitResult:
    """``merge --squash`` 撞衝突時沒有 MERGE_HEAD，``merge --abort`` 收不掉，
    只能硬退回合併前的位置。"""
    return await git(repo, "reset", "--hard", ref)


async def conflicted_files(repo: Path) -> list[str]:
    res = await git(repo, "diff", "--name-only", "--diff-filter=U")
    return [line for line in res.out.splitlines() if line.strip()]


async def count_commits(repo: Path, base: str, head: str) -> int:
    """``base..head`` 有幾顆。算不出來回 ``-1``，與「零顆」分得開。"""
    res = await git(repo, "rev-list", "--count", f"{base}..{head}")
    if not res.ok or not res.out.isdigit():
        return -1
    return int(res.out)


async def log_oneline(repo: Path, base: str, head: str,
                      limit: int = 50) -> list[str]:
    res = await git(repo, "log", f"-{limit}", "--oneline", f"{base}..{head}")
    if not res.ok:
        return []
    return [line for line in res.out.splitlines() if line.strip()]


async def tag_annotated(repo: Path, tag: str, message: str,
                        extra: list[str] | None = None) -> GitResult:
    return await git(repo, *(extra or []), "tag", "-a", tag, "-m", message)


async def count_unpushed(repo: Path, branch: str) -> int:
    """``origin/<branch>..<branch>`` 有幾顆。遠端沒有這條分支或算不出來回 ``-1``。"""
    return await count_commits(repo, f"origin/{branch}", branch)


async def tag_exists(repo: Path, tag: str) -> bool:
    res = await git(repo, "tag", "--list", tag)
    return res.ok and bool(res.out.strip())


async def push_ref(repo: Path, ref: str,
                   extra: list[str] | None = None) -> GitResult:
    """推一條分支或一個 tag。憑證參數由呼叫端給（push run 那一套）。"""
    return await git(repo, *(extra or []), "push", "origin", ref)


async def fetch_origin(repo: Path, extra: list[str] | None = None
                       ) -> GitResult:
    return await git(repo, *(extra or []), "fetch", "origin")


# ---------- 上板自癒用的薄包裝 ----------
#
# 一樣不做判斷：哪些 commit 算冗餘、驗證不過要不要還原，由 `run` 決定。

BACKUP_REF_PREFIX = "refs/runner-backup"
_MARKER_RE = re.compile(r"^(<<<<<<<|>>>>>>>)")


async def rev_list(repo: Path, *specs: str) -> list[str] | None:
    """``git rev-list <specs>`` 的 sha 清單。git 失敗回 ``None``，與「空清單」
    分得開——拿它決定要不要丟 commit 時，答不出來不能當成「沒有」。"""
    res = await git(repo, "rev-list", *specs)
    if not res.ok:
        return None
    return [line for line in res.out.splitlines() if line.strip()]


async def commit_subjects(repo: Path, shas: list[str]) -> list[str]:
    """``<短 sha> 標題``，給訊息列出是哪幾顆。讀不到的 sha 只留短碼。"""
    out: list[str] = []
    for sha in shas:
        res = await git(repo, "log", "-1", "--format=%h %s", sha)
        out.append(res.out if res.ok and res.out else sha[:8])
    return out


async def backup_ref(repo: Path, branch: str, sha: str) -> str:
    """把 ``sha`` 存成 ``refs/runner-backup/<branch>/<UTC 時間戳>``，回 ref 名。
    建不起來回空字串。同一秒已有同名 ref 時加序號，不覆蓋舊備份。"""
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    base = f"{BACKUP_REF_PREFIX}/{branch}/{stamp}"
    ref = base
    for n in range(2, 12):
        if not await ref_exists(repo, ref):
            break
        ref = f"{base}-{n}"
    else:
        return ""
    res = await git(repo, "update-ref", ref, sha)
    return ref if res.ok else ""


async def merge_in_progress(repo: Path) -> bool:
    res = await git(repo, "rev-parse", "-q", "--verify", "MERGE_HEAD")
    return res.ok and bool(res.out)


async def restore_head(repo: Path, before: str) -> bool:
    """任何 merge／commit 失敗、逾時之後把 HEAD 硬退回 ``before``，並驗證。

    不能只靠 ``merge --abort``：merge commit 已經產生（例如簽章逾時才被殺）
    時它沒有東西可收，commit 會殘留在本機分支上。``reset --hard`` 一律跑，
    squash 留在索引裡的變更也一併收掉。回 ``True`` ＝ HEAD 確實回去、
    沒有 MERGE_HEAD、追蹤檔乾淨。
    """
    await merge_abort(repo)
    if before:
        await reset_hard(repo, before)
    # 開工前工作樹已確認乾淨，所以這時的非忽略未追蹤檔只可能是這一輪
    # 產生的（agent 的 .orig 之類）。不加 -x：被忽略的檔案不動
    await git(repo, "clean", "-fd")
    if await merge_in_progress(repo):
        return False
    if before and await head_sha(repo) != before:
        return False
    return not await status_porcelain(repo)


async def checkout_detach(repo: Path, ref: str) -> GitResult:
    return await git(repo, "checkout", "--detach", ref)


async def commit_parents(repo: Path, ref: str = "HEAD") -> list[str]:
    res = await git(repo, "rev-list", "--parents", "-n", "1", ref)
    parts = res.out.split() if res.ok else []
    return parts[1:]


async def commit_is_signed(repo: Path, ref: str = "HEAD") -> bool:
    """commit 物件有沒有簽章。看 ``gpgsig`` 標頭，不看 ``%G?``：SSH 簽章在沒設
    ``gpg.ssh.allowedSignersFile`` 時 ``%G?`` 一律是 ``N``（驗不了不等於沒簽）。
    ``%G?`` 回報 ``B``（壞簽章）時仍算沒簽好。"""
    res = await git(repo, "cat-file", "commit", ref)
    if not res.ok:
        return False
    header = res.out.split("\n\n", 1)[0]
    if not any(line.startswith("gpgsig") for line in header.splitlines()):
        return False
    status = await git(repo, "log", "-1", "--format=%G?", ref)
    return status.out.strip() != "B"


async def signing_enabled(repo: Path) -> bool:
    """repo 的 ``commit.gpgsign`` 是不是開的（開了，這次的 commit 就該有簽章）。"""
    res = await git(repo, "config", "--get", "--type=bool", "commit.gpgsign")
    return res.ok and res.out.strip() == "true"


async def _added_lines(repo: Path, base: str) -> set[tuple[str, str]]:
    res = await git(repo, "diff", "-U0", "--no-color", "--no-ext-diff", base,
                    "HEAD")
    found: set[tuple[str, str]] = set()
    path = ""
    for line in res.out.splitlines():
        if line.startswith("+++ "):
            path = line[4:].removeprefix("b/")
        elif line.startswith("+") and not line.startswith("+++"):
            if _MARKER_RE.match(line[1:]):
                found.add((path, line[1:]))
    return found


async def introduced_conflict_markers(repo: Path,
                                      bases: list[str]) -> list[str]:
    """HEAD 的追蹤檔裡**這次合併新帶進來**的衝突標記，回 ``路徑``。

    只算「相對每一個合併前的來源都是新增」的標記：兩邊原本就有的（文件、
    測試資料裡講衝突標記的那種）不算，否則一個合法檔案會讓每次上板都卡住。
    """
    common: set[tuple[str, str]] | None = None
    for base in bases:
        added = await _added_lines(repo, base)
        common = added if common is None else common & added
    return sorted({path for path, _ in (common or set())})


async def changed_paths(repo: Path, base: str, head: str) -> list[str]:
    res = await git(repo, "diff", "--name-only", base, head)
    return [line for line in res.out.splitlines() if line.strip()]


async def merge_base(repo: Path, a: str, b: str) -> str:
    res = await git(repo, "merge-base", a, b)
    return res.out if res.ok else ""


async def blob_id(repo: Path, ref: str, path: str) -> str:
    """``<ref>:<path>`` 的 blob；檔案在那一邊不存在回空字串。"""
    res = await git(repo, "rev-parse", "--verify", "--quiet", f"{ref}:{path}")
    return res.out if res.ok else ""


# ---------- 暫存 worktree（上板不碰使用者工作樹）----------
#
# 一樣不做判斷：worktree 放哪、什麼時候清、清不掉算什麼，由 `run` 決定。

async def worktree_prune(repo: Path) -> GitResult:
    """清掉目錄已經不在的 worktree 登記（執行器上次當掉時留下的）。"""
    return await git(repo, "worktree", "prune")


async def worktree_add_detached(repo: Path, path: Path,
                                ref: str) -> GitResult:
    """在 ``path`` 建一個分離 HEAD 的 worktree，停在 ``ref``。

    分離 HEAD 是刻意的：穩定分支常常正被使用者的工作樹檢出，同一條分支
    不能同時在兩個 worktree 裡，`worktree add <path> <stable>` 會直接失敗。
    """
    return await git(repo, "worktree", "add", "--detach", str(path), ref,
                     timeout=300.0)


async def worktree_remove(repo: Path, path: Path) -> GitResult:
    return await git(repo, "worktree", "remove", "--force", str(path),
                     timeout=120.0)


def _norm_path(value: str) -> str:
    import os
    return os.path.normcase(os.path.realpath(value.strip()))


async def worktree_list(repo: Path) -> list[dict]:
    """``git worktree list --porcelain`` 切成 ``{path, branch, detached}``。
    git 失敗回空清單。"""
    res = await git(repo, "worktree", "list", "--porcelain")
    if not res.ok:
        return []
    items: list[dict] = []
    cur: dict = {}
    for line in res.out.splitlines() + [""]:
        if not line.strip():
            if cur:
                items.append(cur)
                cur = {}
            continue
        key, _, value = line.partition(" ")
        if key == "worktree":
            cur["path"] = value
        elif key == "branch":
            cur["branch"] = value
        elif key == "detached":
            cur["detached"] = True
    return items


async def worktree_registered(repo: Path, path: Path) -> bool:
    """``path`` 還登記在 repo 的 worktree 清單裡嗎。"""
    want = _norm_path(str(path))
    return any(_norm_path(item.get("path", "")) == want
               for item in await worktree_list(repo))


async def branch_checked_out_elsewhere(repo: Path, branch: str) -> bool:
    """本機分支正被某個 worktree（含 repo 本身）檢出。"""
    want = f"refs/heads/{branch}"
    return any(item.get("branch") == want for item in await worktree_list(repo))


async def update_ref_cas(repo: Path, ref: str, new: str,
                         old: str) -> GitResult:
    """把 ``ref`` 移到 ``new``，且只在它目前正是 ``old`` 時（空＝不存在）。"""
    return await git(repo, "update-ref", ref, new, old or "0" * 40)


async def push_head(repo: Path, branch: str,
                    extra: list[str] | None = None) -> GitResult:
    """把目前（可能是分離的）HEAD 推成 origin 的 ``branch``。"""
    return await git(repo, *(extra or []), "push", "origin",
                     f"HEAD:refs/heads/{branch}")


async def remote_tag_exists(repo: Path, tag: str,
                            extra: list[str] | None = None) -> bool | None:
    """origin 上有沒有這個 tag。查不到（網路等）回 ``None``，與「沒有」分開。"""
    res = await git(repo, *(extra or []), "ls-remote", "--tags", "origin",
                    f"refs/tags/{tag}")
    if not res.ok:
        return None
    return bool(res.out.strip())


async def merge_is_noop(repo: Path, base: str, other: str) -> bool:
    """把 ``other`` 併進 ``base`` 會不會什麼都不改（內容已經在 ``base`` 裡）。

    ``other`` 是 ``base`` 的祖先當然算；squash 合併進去的來源分支 tip 不是
    祖先，但合併結果的 tree 與 ``base`` 相同，一樣算已經上去了。用
    ``merge-tree --write-tree``（git 2.38+，不碰工作樹與索引）；衝突或
    git 太舊回 False。
    """
    if await is_ancestor(repo, other, base):
        return True
    res = await git(repo, "merge-tree", "--write-tree", base, other)
    if not res.ok:
        return False
    tree = res.out.splitlines()[0].strip() if res.out else ""
    cur = await git(repo, "rev-parse", f"{base}^{{tree}}")
    return bool(tree) and cur.ok and tree == cur.out.strip()
