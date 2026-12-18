"""硬限制的判斷邏輯（REMOTE-OPS-PLAN §6.4）。

這個模組是 ``hooks/pretooluse.py`` 的大腦，拆出來的理由只有一個：**它要能被
測試**。hook 本身是一個讀 stdin、寫 stderr、exit 2 的殼，把規則寫在殼裡等於
那些規則永遠只在真的跑一次 agent 時才被驗到。

三層：**預設拒絕的黑名單 + git 子命令的白名單 + 讀取路徑的敏感清單**。

⚠️ 黑名單只在「模型直接下那條指令」時有效。殼層與直譯器可以把任何一條被擋
的指令再包一層（``cmd /c git push``、``python -c "subprocess.run(...)"``），
所以**包裝本身要擋**——否則第一個 token 不是 `git`，整份規則就形同不存在。
結構性的邊界寫在規劃書 §6.4「結構性限制」。

回給模型的理由**一定要說「這是系統限制」並指出替代路徑**：實測被擋的模型會
換一個工具再試一次然後放棄，講清楚才不會在那裡繞。
"""

from __future__ import annotations

import fnmatch
import os
import re
import shlex
import unicodedata
from dataclasses import dataclass, field
from pathlib import Path

from .config import SENSITIVE_DIR_NAMES, branch_allowed

SYSTEM_LIMIT = "這是系統限制"
# 擋 `.env` 時要接的那句。🚨 守的是「密鑰不進模型的 context」，不是「不准用
# 資料庫」：只寫「請寫進卡裡請人類設定」的話，agent 會把它讀成連不上、整輪
# 放棄查證（實測 10/13 run a2216311）。讓程式自己載入設定才是正路
USE_CONFIG_VIA_SCRIPT = ("要用既有設定連資料庫或外部服務，就寫腳本讓程式自己載入"
                         "設定（dotenv 這類），只印查詢結果、不要印出設定值。")

# 讀寫都不准碰的東西。`.env` 類與私鑰在任何 repo 裡都一樣敏感
SENSITIVE_NAME_PATTERNS = (".env", ".env*", "*.pem", "*.key", "*.p12",
                           "*.pfx", "id_rsa*", "id_ed25519*", ".claude.json",
                           "credentials*")

# git 的白名單。**沒列出來的一律擋**
GIT_ALLOWED = {
    "status", "diff", "log", "show", "add", "commit", "branch", "checkout",
    "switch", "stash", "fetch", "rev-parse", "ls-files", "remote", "config",
}
# 白名單裡仍要看參數的三個
GIT_BRANCH_DESTRUCTIVE = {"-d", "-D", "--delete", "-m", "-M", "--move",
                          "-f", "--force"}
# `git config` 只開放讀，而且**整條都要是讀**：`--get --global` 會寫到全域
GIT_CONFIG_READ_FLAGS = {"--get", "--get-all", "--get-regexp", "--list", "-l",
                         "--show-origin", "--show-scope", "--null", "-z"}
GIT_REMOTE_READ = {"-v", "--verbose", "show", "get-url"}
# `git -c k=v` 裡不能碰的設定：改了等於把簽章、hooks 或憑證換掉
GIT_CONFIG_DENY_PREFIXES = ("core.hookspath", "gpg.", "commit.gpgsign",
                            "tag.gpgsign", "core.sshcommand", "core.editor",
                            "core.pager", "url.")
GIT_CREDENTIAL_PREFIXES = ("credential.", "http.extraheader")

NETWORK_COMMANDS = {"curl", "wget", "invoke-webrequest", "iwr",
                    "invoke-restmethod", "irm"}

# ── 進程包裝（審查 09/16 Critical）──────────────────────────────
# 殼層：一律擋。它們存在的意義就是「再跑一段命令字串」
SHELL_WRAPPER_HEADS = {"cmd", "wsl", "wslconfig", "powershell", "pwsh",
                       "powershell_ise", "conhost"}
POSIX_SHELL_HEADS = {"bash", "sh", "zsh", "ksh", "dash", "fish", "busybox"}
# 直接把字串當程式碼跑的
INLINE_EXEC_HEADS = {"start-process", "saps", "start", "invoke-expression",
                     "iex", "invoke-command", "icm", "eval", "exec",
                     "source", "xargs", "env"}
PYTHON_HEADS = {"python", "python3", "pythonw", "py"}
NODE_HEADS = {"node", "nodejs", "deno", "bun"}
# 解譯器：旗標就是「下面這段字串是程式碼」
EVAL_FLAGS = {
    "node": {"-e", "--eval", "-p", "--print"},
    "nodejs": {"-e", "--eval", "-p", "--print"},
    "deno": {"eval"},
    "bun": {"-e", "--eval"},
    "perl": {"-e", "-E"},
    "ruby": {"-e"},
    "php": {"-r"},
}
NPM_HEADS = {"npm", "npx", "pnpm", "yarn", "bunx"}
# npm 的逃生門：`npm exec -- bash -c ...` 與直接 npx 一個殼
NPM_DENIED_SUBS = {"exec", "explore"}

_URL_RE = re.compile(r"https?://([^/\s\"'`,;)]+)", re.IGNORECASE)
# `& { ... }`：split_commands 會把 `&` 當分隔符切掉，只能在整串上看
_SCRIPTBLOCK_RE = re.compile(r"&\s*\{")
# 改 git 憑證相關環境變數的各種寫法（艾斯維爾裁決 09/16：推送憑證隔離）
_GIT_ENV_WRITE_RE = re.compile(
    r"(\$env:git_\w*\s*="
    r"|\bset\s+git_\w*\s*="
    r"|\bsetx\s+git_\w*"
    r"|\bexport\s+git_\w*\s*="
    r"|set-item\s+(-path\s+)?env:\\?git_"
    r"|setenvironmentvariable\s*\(\s*[\"']?git_)",
    re.IGNORECASE)


@dataclass
class GuardContext:
    """判斷需要的環境。全部由執行器寫進 run 目錄的 ``guard.json``。"""

    cwd: Path
    # 這個專案底下**所有** repo 的根目錄（主工作目錄 `cwd` 也在裡面）。
    # 一次派工可以動專案的每一個 repo：只放行 `cwd` 的話，跨 repo 的票會在
    # 第二個 repo 的第一次寫入被擋下來，而 agent 只能把那半段寫進卡裡。
    # 留空＝退回只放行 `cwd`（舊設定檔與單 repo 專案的行為不變）
    repo_roots: list[Path] = field(default_factory=list)
    allowed_branches: list[str] = field(default_factory=list)
    allowed_domains: list[str] = field(default_factory=list)
    # 執行器自己的目錄（設定、狀態、hooks）——agent 不准讀寫
    protected_paths: list[Path] = field(default_factory=list)
    # 這一筆 run 的附件落點（`<run_dir>/downloads`）。它在 run 目錄底下，
    # 也就是在 `protected_paths` 裡面，所以要**明列一個例外**：附件是 agent
    # 自己用 `chatroom_get_file` 要來的，讀不到的話那個工具等於沒有
    downloads_dir: Path | None = None
    # 設定檔（`WorkspaceConfig.extra_write_dirs`）額外放行寫入的目錄，例如
    # skill 要求產出的分析／摘要資料夾落在 repo 外面時。放行的是**位置**，
    # 敏感檔名與敏感目錄的檢查照走
    extra_write_dirs: list[Path] = field(default_factory=list)
    # 🚨 只有 release_fix 會帶：放寬 `git push`（只到這些穩定分支，且來源要是
    # `HEAD`）、`git tag`（只建這些 tag）、`git merge`，與 `git -C <worktree>`。
    # 形狀 `{"branches": [...], "tags": [...]}`；空 ＝ 完全不放寬（現行行為）。
    # force push、刪分支、刪 tag、reset 與一切 worktree 外的操作照樣擋
    release_push: dict = field(default_factory=dict)
    # 設定的 skill 目錄（起 claude 時的 `--add-dir`）。只用來判斷
    # `<根>/.claude/skills/` 這條唯讀例外：repo_roots 之外，skill 常放在
    # cwd 的上一層。留空＝只有 repo_roots 底下的 skills 放行
    skill_dirs: list[Path] = field(default_factory=list)
    # 🚨 只有 investigate 會帶：它碰 `acli` 時走專用的檢查（`_check_acli`）。
    # False（寫入型 kind 與舊的 guard.json）＝完全不檢查 acli，行為不變
    investigate: bool = False
    # 這一筆 investigate 可以留言的票號（Runner 領單後從卡標題與簡述抽出）。
    # 空＝不能留言：`comment create` 一律被擋
    jira_comment_keys: list[str] = field(default_factory=list)
    # 只有 stage run 會帶：`git commit -m` 缺 `Chatroom-Card` trailer 時放行
    # 但提醒一句（見 `commit_card_hint`）。False＝完全不提醒
    stage_run: bool = False
    # hook 事件帶來的 cwd：官方文件定義為「呼叫當下」的工作目錄，會隨 Claude
    # 執行的 `cd` 移動。**只用來解析 `.claude/skills` 例外裡的相對路徑**；
    # 寫入範圍與 repo 判斷仍用固定的 `cwd`，事件 cwd 不能放寬它們。
    # 執行期欄位，不進 guard.json
    event_cwd: Path | None = None
    # False＝hook 沒拿到可用的事件 cwd：shell 現在在哪不明，相對路徑一律不
    # 當 skills 例外的候選（只認絕對路徑）。直接呼叫 guard 的測試預設 True
    shell_cwd_known: bool = True
    # 同一個 ctx 在一次判斷裡反覆用到的解析結果（roots 只解析一次）
    _cache: dict = field(default_factory=dict, repr=False, compare=False)

    @classmethod
    def from_dict(cls, raw: dict) -> "GuardContext":
        return cls(
            cwd=Path(raw.get("cwd", ".")),
            repo_roots=[Path(p) for p in raw.get("repo_roots", [])],
            allowed_branches=list(raw.get("allowed_branches", [])),
            allowed_domains=list(raw.get("allowed_domains", [])),
            protected_paths=[Path(p) for p in raw.get("protected_paths", [])],
            downloads_dir=(Path(raw["downloads_dir"])
                           if raw.get("downloads_dir") else None),
            extra_write_dirs=[Path(p)
                              for p in raw.get("extra_write_dirs", [])],
            release_push=dict(raw.get("release_push") or {}),
            skill_dirs=[Path(p) for p in raw.get("skill_dirs", [])],
            investigate=bool(raw.get("investigate", False)),
            jira_comment_keys=[str(k) for k in
                               raw.get("jira_comment_keys") or []],
            stage_run=bool(raw.get("stage_run", False)),
        )

    def to_dict(self) -> dict:
        return {"cwd": str(self.cwd),
                "repo_roots": [str(p) for p in self.repo_roots],
                "allowed_branches": list(self.allowed_branches),
                "allowed_domains": list(self.allowed_domains),
                "protected_paths": [str(p) for p in self.protected_paths],
                "downloads_dir": (str(self.downloads_dir)
                                  if self.downloads_dir else ""),
                "extra_write_dirs": [str(p) for p in self.extra_write_dirs],
                "release_push": dict(self.release_push),
                "skill_dirs": [str(p) for p in self.skill_dirs],
                "investigate": bool(self.investigate),
                "jira_comment_keys": list(self.jira_comment_keys),
                "stage_run": bool(self.stage_run)}


@dataclass
class Decision:
    allowed: bool
    rule: str = ""
    reason: str = ""


ALLOW = Decision(True)

WRAPPER_REASON = ("派工流程不允許透過殼層或直譯器再執行一段命令字串，"
                  "請直接呼叫要跑的指令。")
CREDENTIAL_REASON = "派工 run 不得改動 git 憑證設定。"


def _deny(rule: str, reason: str) -> Decision:
    return Decision(False, rule, f"{SYSTEM_LIMIT}：{reason}")


def _deny_wrapper() -> Decision:
    return _deny("process_wrapper", WRAPPER_REASON)


# 前後都是這些運算子時，兩段是「依序、都會執行」的關係（`cd X && cmd`、
# `cd X; cmd`）。`||`、`|`、`&` 的 cd 在子 shell 或條件之下，追不準
_SAFE_CHAIN_OPS = {"", "&&", ";", "\n"}


def _split_ops(command: str) -> list[tuple[str, str]]:
    """切成 ``(子指令, 它前面的運算子)``。第一段的運算子是空字串。"""
    parts: list[tuple[str, str]] = []
    buf: list[str] = []
    quote = ""
    pending = ""
    i = 0
    while i < len(command):
        ch = command[i]
        if quote:
            buf.append(ch)
            if ch == quote:
                quote = ""
            i += 1
            continue
        if ch in "\"'":
            quote = ch
            buf.append(ch)
            i += 1
            continue
        if ch in ";\n|&`":
            nxt = command[i + 1] if i + 1 < len(command) else ""
            if (ch in "&|" and nxt != ch and i > 0 and command[i - 1] == ">"
                    or ch == "&" and nxt == ">"):
                # 重導向的一部分（`2>&1`、`>&2`、`&> file`），不是背景符號
                buf.append(ch)
                i += 1
                continue
            if ch == "|" and nxt == "&":
                op = "|&"
                i += 2
            elif ch in "|&" and nxt == ch:
                op = ch * 2
                i += 2
            else:
                op = ch
                i += 1
            text = "".join(buf).strip()
            if text:
                parts.append((text, pending))
                pending = op
            elif op not in _SAFE_CHAIN_OPS or pending in _SAFE_CHAIN_OPS:
                # 空段不吃掉較不安全的運算子（`cd X ||\n cmd`）
                pending = op
            buf = []
            continue
        buf.append(ch)
        i += 1
    text = "".join(buf).strip()
    if text:
        parts.append((text, pending))
    return parts


def split_commands(command: str) -> list[str]:
    """把一行指令切成數個子指令。

    ``;`` ``&&`` ``||`` ``|`` 與換行都是分隔符——只看第一個 token 的話，
    ``echo hi && git push`` 會整句放行。引號內的分隔符不切。
    """
    return [seg for seg, _ in _split_ops(command)]


def tokenize(segment: str) -> list[str]:
    """盡量切成 token。切不動就退回 ``split()``——寧可粗一點也不要整句放行。"""
    try:
        return [t for t in shlex.split(segment, posix=False) if t]
    except ValueError:
        return [t for t in segment.split() if t]


def _unquote(token: str) -> str:
    if len(token) >= 2 and token[0] == token[-1] and token[0] in "\"'":
        return token[1:-1]
    return token


def _is_sensitive_name(name: str) -> bool:
    low = name.lower()
    return any(fnmatch.fnmatch(low, pat) for pat in SENSITIVE_NAME_PATTERNS)


def _sensitive_segment(segment: str) -> bool:
    """一段路徑（或一段 glob）碰不碰得到敏感檔。

    glob 要**雙向**比：`**/.env*` 這個 pattern 本身不是一個檔名，拿它當名字比
    比不中，但它撈得到 `.env`。反向比只在這一段真的有萬用字元、而且去掉萬用
    字元還剩東西時才做——否則單獨一個 `*` 會把所有 glob 都擋掉。
    """
    low = segment.lower()
    if _is_sensitive_name(low):
        return True
    if any(ch in low for ch in "*?[") and low.strip("*?[]"):
        for pat in SENSITIVE_NAME_PATTERNS:
            literal = pat.replace("*", "")
            if literal and fnmatch.fnmatch(literal, low):
                return True
    return False


def _norm_seg(seg: str) -> str:
    """小寫並去掉尾端的點與空白：Windows 上 ``.claude.`` 就是 ``.claude``。"""
    low = seg.lower()
    return low.rstrip(". ") or low


# 兩個反斜線加主機名加共用名稱、`//host/share`，與擴充長度前綴
# （兩個反斜線加 `?` 或 `.`、`//?/`、`//./`）。
# 要求「主機名＋分隔符＋下一段」才算：heredoc 內容裡的 `//` 註解與 `\\d+` 這類
# regex 不能被誤判
_UNC_RE = re.compile(r"^(?:\\\\|//)(?:[?.][\\/]|[^\\/\s]+[\\/][^\\/\s])")


def _is_unc(raw: str) -> bool:
    """UNC 與擴充長度前綴的路徑。resolve 它會去連網路，一律不解析。"""
    text = _unquote(str(raw or "")).strip()
    return bool(_UNC_RE.match(text))


UNC_REASON = ("UNC／網路路徑（\\\\host\\share、//host/share、\\\\?\\ 前綴）不開放："
              "解析它會連到網路。請改用本機路徑。")


def _path_segments(raw: str) -> list[str]:
    return [s for s in re.split(r"[\\/]+", raw.strip())
            if s not in ("", ".", "..")]


def _basename(tok: str) -> str:
    """路徑的最後一段。**兩種分隔符都認**，不依賴執行平台的 pathlib。

    模型在 Linux／macOS 上照樣可能寫出 `..\\server\\.env` 這類 Windows 形式
    （PowerShell 習慣），用 `Path(...).name` 的話 POSIX 把整串當成一個檔名，
    敏感檔名比對就漏了。
    """
    segs = [s for s in re.split(r"[\\/]+", _unquote(tok)) if s]
    return segs[-1] if segs else ""


def _path_parts(tok: str) -> set[str]:
    """路徑的每一段（小寫），同樣不依賴平台的分隔符規則。"""
    return {_norm_seg(s) for s in re.split(r"[\\/]+", _unquote(tok)) if s}


def _domain_allowed(host: str, allowed: list[str]) -> bool:
    host = host.split("@")[-1].split(":")[0].lower()
    for pat in allowed:
        p = pat.lower().lstrip("*.")
        if host == p or host.endswith("." + p):
            return True
    return False


def _resolve(raw: str, ctx: GuardContext) -> Path | None:
    path = Path(_unquote(raw))
    if not path.is_absolute():
        path = ctx.cwd / path
    try:
        return path.resolve()
    except OSError:  # pragma: no cover - 路徑壞掉就當它在外面
        return None


def repo_roots(ctx: GuardContext) -> list[Path]:
    """這次派工可以動的 repo 根目錄（已解析）。

    設定沒給 ``repo_roots`` 時退回只有 ``cwd`` 一個——舊的 run 目錄與單 repo
    專案的行為因此完全不變。
    """
    key = ("repo_roots", str(ctx.cwd), tuple(str(r) for r in ctx.repo_roots))
    cached = ctx._cache.get(key)
    if cached is not None:
        return cached
    raw = list(ctx.repo_roots) or [ctx.cwd]
    roots: list[Path] = []
    for root in raw:
        try:
            resolved = Path(root).resolve()
        except OSError:  # pragma: no cover
            continue
        if resolved not in roots:
            roots.append(resolved)
    ctx._cache[key] = roots
    return roots


def _within_roots(resolved: Path, roots: list[Path]) -> bool:
    return any(resolved == root or root in resolved.parents for root in roots)


def _within_cwd(raw: str, ctx: GuardContext) -> bool:
    """路徑是否落在這次派工的任一個 repo 以內。"""
    resolved = _resolve(raw, ctx)
    if resolved is None:
        return False
    return _within_roots(resolved, repo_roots(ctx))


def _in_downloads(resolved: Path, ctx: GuardContext) -> bool:
    """路徑是否落在這一筆 run 的附件目錄底下（含目錄本身）。"""
    if ctx.downloads_dir is None:
        return False
    try:
        root = ctx.downloads_dir.resolve()
    except OSError:  # pragma: no cover
        return False
    return resolved == root or root in resolved.parents


def _in_extra_write(resolved: Path, ctx: GuardContext) -> bool:
    """路徑是否落在設定放行的額外寫入目錄底下（含目錄本身）。"""
    for extra in ctx.extra_write_dirs:
        try:
            root = Path(extra).resolve()
        except OSError:  # pragma: no cover
            continue
        if resolved == root or root in resolved.parents:
            return True
    return False


def _protected_hit(resolved: Path, ctx: GuardContext) -> bool:
    for prot in ctx.protected_paths:
        try:
            if resolved == prot.resolve() or prot.resolve() in resolved.parents:
                return True
        except OSError:  # pragma: no cover
            continue
    return False


# ── `.claude/skills/` 的唯讀例外 ────────────────────────────────
# SENSITIVE_DIR_NAMES 擋 `.claude` 的原意是登入憑證與設定，但工作區的
# `.claude/skills/<name>/tools/*`（skill 附帶的腳本）是派工叫了 skill 就一定要
# 跑的東西。例外只開「讀取」與「在 shell 指令中引用」，而且路徑正規化後必須
# 是 `<允許根目錄>/.claude/skills/...`；寫入型工具一律不套用這條。
CD_INTO_CLAUDE_REASON = (
    "不要 cd 進 .claude（含 .claude/skills）：cd 之後的相對路徑（例如 ../../"
    "settings.json）就逃出 skills 了。要讀 skills 裡的檔案，請用絕對路徑或從"
    "工作區根目錄的相對路徑（.claude/skills/...）直接引用，或用 Read 工具。")
SKILLS_READ_NOTE = (
    "例外：允許根目錄（這個專案的 repo 與設定的 skill 目錄）底下的 "
    ".claude/skills/ 可以讀取與執行（唯讀）。相對路徑可以搭配前面的 `cd <字面"
    "路徑> &&`；cd 目標含變數、~、萬用字元、無法判定，或指令含括號／子 shell／"
    "pushd 時，請改用絕對路徑，或把 cd 與指令寫在同一行。其餘 .claude"
    "（settings、hooks）、家目錄的 ~/.claude、執行器自己的目錄，以及 .ssh、"
    ".gnupg 一律不能動。")

# skills 底下的路徑出現在指令裡時，指令頭必須是這些唯讀指令之一（白名單），
# 或是以直譯器執行該腳本。其餘一律拒絕——改檔指令的黑名單漏太多
_READONLY_HEADS = {
    "cat", "ls", "dir", "head", "tail", "wc", "grep", "rg", "file", "stat",
    "less", "more", "type", "get-content", "gc", "get-childitem", "gci",
    "select-string", "sls", "sed", "find", "egrep", "fgrep"}
# 管線運算子：skills 的輸出經由它交給下游指令
_PIPE_OPS = {"|", "|&"}
# skills 的輸出只能接這些唯讀過濾指令。不含 xargs、while、for、tee、sh、bash、
# ForEach-Object、Invoke-Expression 與任何會寫檔或執行的指令
_PIPE_FILTER_HEADS = {
    "head", "tail", "wc", "grep", "egrep", "fgrep", "rg", "sort", "uniq", "cut",
    "tr", "less", "more", "cat", "findstr", "select-object", "select",
    "select-string", "sls", "measure-object", "measure", "format-table", "ft",
    "format-list", "fl", "out-string", "where-object", "sort-object",
    "out-null"}
# PowerShell 的過濾器可以帶腳本區塊（`{ Remove-Item $_ }`）——有括號就不算
# 唯讀過濾
_PS_FILTER_HEADS = {
    "select-object", "select", "measure-object", "measure", "format-table",
    "ft", "format-list", "fl", "out-string", "where-object", "sort-object",
    "out-null"}
# 重導向到這些目標不是寫檔
_NULL_TARGETS = {"/dev/null", "nul", "$null", "&1", "&2", "1", "2", "-"}
# `-o` 不是輸出檔的指令（grep -o＝只印符合的部分、ls -o＝長格式不顯示群組、
# find 的 -o＝OR 運算子）
_O_FLAG_OK_HEADS = {"grep", "egrep", "fgrep", "rg", "ls", "dir", "find"}
_FIND_FORBIDDEN = {"-delete", "-exec", "-execdir", "-ok", "-okdir", "-fprint",
                   "-fprint0", "-fprintf", "-fls"}
_SED_SAFE_FLAGS = {"-n", "-e", "-E", "-r", "--quiet", "--silent",
                   "--regexp-extended"}
# sed -n 的腳本只放行「行號範圍加 p／d／q／=」這類純讀取寫法
_SED_SCRIPT_RE = re.compile(
    r"^['\"]?(?:\d+|\$)?(?:,(?:\d+|\$))?[pdq=]['\"]?$")

# （舊的改檔指令黑名單，保留給 `_is_mutating`：它只是白名單之外的第二道）
_MUTATING_HEADS = {
    "cp", "copy", "copy-item", "cpi", "mv", "move", "move-item", "mi", "rm",
    "del", "erase", "ri", "remove-item", "rd", "rmdir", "mkdir", "md",
    "new-item", "ni", "set-content", "sc", "add-content", "ac", "out-file",
    "tee", "tee-object", "touch", "ln", "chmod", "chown", "install",
    "rename-item", "ren", "rni", "clear-content", "clc", "truncate", "dd",
    "set-itemproperty", "sp", "expand-archive", "unzip", "tar"}
# 會改變後面相對路徑意義的指令
_CD_HEADS = {"cd", "chdir", "sl", "set-location", "pushd", "popd",
             "push-location", "pop-location"}
# 輸出重導向：`>`、`>>`、`2>`、`&>`、`>|`、`>&`。附著寫法（`>file`）的
# 目標在同一個 token 裡
_REDIR_OUT_RE = re.compile(r"^(?:\d*|&)(?:>&|>\||>>?)(.*)$", re.S)
_REDIR_OP_RE = re.compile(r"^(?:\d*|&)(?:>&|>\||>>?)$")
_REDIR_INLINE_RE = re.compile(r"^[^<>]+?(?:>&|>\||>>?)(.+)$", re.S)
_SHORT_ATTACHED_RE = re.compile(r"^-[A-Za-z]([^=\s].*)$", re.S)
_KEY_VALUE_RE = re.compile(r"^-{0,2}[A-Za-z][\w.-]*=(.+)$", re.S)
_REDIR_IN_RE = re.compile(r"^\d*<(.*)$", re.S)
# `cd` 目標之外的重導向（`2>&1`、`2>/dev/null`）
_CD_REDIR_RE = re.compile(r"^(?:\d*|&)(?:>>?|>\||>&|<)(.*)$", re.S)
_CD_WORD_RE = re.compile(
    r"(?<![\w./\\$-])(?:cd|chdir|sl|set-location|pushd|push-location|popd|"
    r"pop-location)(?![\w./\\-])", re.IGNORECASE)
# 防止畸形的超長指令把 hook 拖到逾時（逾時是非阻斷＝放行）
MAX_COMMAND_CHARS = 400_000
MAX_COMMAND_TOKENS = 40_000
_GROUPING_RE = re.compile(r"[(){}`]")
_QUOTED_RE = re.compile(r"\"[^\"]*\"|'[^']*'")
_MSYS_DRIVE_RE = re.compile(r"^/([A-Za-z])(?=/|$)")


def _sensitive_dir_set() -> set[str]:
    return {d.lower() for d in SENSITIVE_DIR_NAMES}


def _sensitive_dir_reason(hit: set[str], *, action: str) -> str:
    """三處（寫入、讀取、shell 指令）共用的敏感目錄拒絕理由。"""
    names = "、".join(sorted(hit))
    head = f"{names} 這類目錄不能{action}——那是登入憑證與簽章金鑰的位置。"
    if ".claude" in hit:
        return head + SKILLS_READ_NOTE
    return head


def _skills_read_roots(ctx: GuardContext) -> list[Path]:
    """可以讀取 `<根>/.claude/skills/` 的根目錄：repo 根＋設定的 skill 目錄。"""
    key = ("skills_roots", str(ctx.cwd), tuple(str(r) for r in ctx.repo_roots),
           tuple(str(r) for r in ctx.skill_dirs))
    cached = ctx._cache.get(key)
    if cached is not None:
        return cached
    roots = list(repo_roots(ctx))
    for extra in ctx.skill_dirs:
        try:
            resolved = Path(extra).resolve()
        except OSError:  # pragma: no cover
            continue
        if resolved not in roots:
            roots.append(resolved)
    ctx._cache[key] = roots
    return roots


def _own_root_names(ctx: GuardContext) -> set[str]:
    """允許根目錄自己路徑裡的各段名稱（repo 放在 ``.claude/worktrees`` 下時，
    那個 ``.claude`` 不算「碰到敏感目錄」）。"""
    key = ("own_names", str(ctx.cwd), tuple(str(r) for r in ctx.repo_roots),
           tuple(str(r) for r in ctx.skill_dirs))
    cached = ctx._cache.get(key)
    if cached is None:
        cached = {_norm_seg(part) for root in _skills_read_roots(ctx)
                  for part in root.parts}
        ctx._cache[key] = cached
    return cached


def base_in_sensitive(ctx: GuardContext) -> bool:
    """事件 cwd（shell 現在的目錄）本身是不是在 ``.claude``／``.ssh``／``.gnupg``
    這類目錄裡（理論上不該發生）。"""
    base = shell_base(ctx)
    if base is None:
        return False
    names = {_norm_seg(part) for part in base.parts}
    return bool((names & _sensitive_dir_set()) - _own_root_names(ctx))


def _relative_parts(path: Path, root: Path) -> list[str] | None:
    """``path`` 相對 ``root`` 的各段（平台大小寫規則比對）；不在底下回 None。"""
    pp = [os.path.normcase(s) for s in path.parts]
    rp = [os.path.normcase(s) for s in root.parts]
    if len(pp) < len(rp) or pp[:len(rp)] != rp:
        return None
    return list(path.parts[len(rp):])


def _normalize_token_path(raw: str) -> str | None:
    """把路徑 token 整理成可交給 pathlib 的字串；整理不出可靠結果回 None。

    家目錄（``~``）與環境變數展開（``$``、``%``）無法在這裡可靠解開，一律
    不當成例外的候選。Git Bash 的 ``/c/...`` 在 Windows 上轉成磁碟機寫法，
    反斜線一律當分隔符。
    """
    text = _unquote(str(raw or "")).strip()
    if not text or text.startswith("~") or any(ch in text for ch in "$%`"):
        return None
    text = text.replace("\\", "/")
    if os.name == "nt":
        msys = _MSYS_DRIVE_RE.match(text)
        if msys:
            text = f"{msys.group(1).upper()}:/" + text[msys.end():].lstrip("/")
    return text


def shell_base(ctx: GuardContext) -> Path | None:
    """相對路徑在 shell 裡實際解析的基準；不明回 None。"""
    if not ctx.shell_cwd_known:
        return None
    return ctx.event_cwd or ctx.cwd


def apply_event_cwd(ctx: GuardContext, raw: object) -> None:
    """把 hook 事件的 ``cwd`` 記進 ctx；不是可用的絕對路徑就標成「不明」。"""
    ctx.event_cwd = None
    ctx.shell_cwd_known = False
    text = _normalize_token_path(raw) if isinstance(raw, str) else None
    if text is None:
        return
    path = Path(text)
    if not path.is_absolute():
        return
    try:
        ctx.event_cwd = path.resolve()
    except OSError:  # pragma: no cover
        return
    ctx.shell_cwd_known = True


def _resolve_from(text: str, base: Path | None) -> Path | None:
    path = Path(text)
    if not path.is_absolute():
        if base is None:
            return None
        path = base / path
    try:
        return path.resolve()
    except OSError:  # pragma: no cover
        return None


def skills_read_allowed(raw: str, ctx: GuardContext, *,
                        base: Path | None) -> bool:
    """這個路徑是不是「允許根目錄底下的 `.claude/skills/`」（唯讀例外）。

    一律先正規化再判斷：相對路徑以 ``base`` 解析、``..`` 與符號連結由
    ``resolve()`` 解開、大小寫以平台規則比對，所以 ``.claude/skills/../x``、
    ``.CLAUDE/Skills`` 這類寫法看的是它實際落在哪裡。含萬用字元的路徑只看
    第一個萬用字元**之前**的前綴，萬用字元之後不能再有 ``..``。

    ``base`` 是相對路徑在 shell 裡實際的基準（hook 事件的 cwd，再套上指令
    裡 ``cd <字面路徑>`` 的追蹤結果）；``None``＝不明，這時只認絕對路徑。
    """
    text = _normalize_token_path(raw)
    if text is None:
        return False
    parts = text.split("/")
    prefix_parts: list[str] = []
    rest: list[str] = []
    for i, seg in enumerate(parts):
        if any(ch in seg for ch in "*?["):
            rest = parts[i:]
            break
        prefix_parts.append(seg)
    if ".." in rest:
        return False
    prefix = "/".join(prefix_parts)
    if not prefix:
        return False
    resolved = _resolve_from(prefix, base)
    if resolved is None:
        return False
    sensitive = _sensitive_dir_set()
    for root in _skills_read_roots(ctx):
        if any(_norm_seg(s) in sensitive for s in root.parts):
            continue
        rel = _relative_parts(resolved, root)
        if (rel is None or len(rel) < 2 or rel[0].lower() != ".claude"
                or rel[1].lower() != "skills"):
            continue
        tail = [*rel[2:], *[s for s in rest if s]]
        if any(_norm_seg(s) in sensitive for s in tail):
            continue
        return True
    return False


def _resolved_sensitive(tok: str, ctx: GuardContext,
                        base: Path | None) -> set[str]:
    """token 實際解析後（套用 cd 追蹤出的 ``base``）碰到的敏感目錄名。

    補詞法比對的洞：事件 cwd 在 skills 裡時 ``../../settings.json`` 的字面沒有
    ``.claude``，但實際指到 ``.claude/settings.json``。允許根目錄本身路徑裡
    的名字（例如 repo 放在 ``.claude/worktrees`` 底下）不算。

    效能：只對「看起來是路徑」（含分隔符或 ``..``）的 token 才 resolve；
    roots 與其名稱由 ctx 快取，不在每個 token 重解。
    """
    text = _normalize_token_path(tok)
    if text is None or text.startswith("-"):
        return set()
    segs = text.split("/")
    if ".." not in segs:
        # 沒有 `..` 的 token：詞法比對已經看過每一段；實際解析只可能多出
        # 符號連結之類，不值得每個 token 都 resolve（效能）
        return set()
    prefix_parts: list[str] = []
    for seg in text.split("/"):
        if any(ch in seg for ch in "*?["):
            break
        prefix_parts.append(seg)
    prefix = "/".join(prefix_parts)
    if not prefix:
        return set()
    resolved = _resolve_from(prefix, base)
    if resolved is None:
        return set()
    return ({_norm_seg(s) for s in resolved.parts}
            & _sensitive_dir_set()) - _own_root_names(ctx)


def _cd_target(tokens: list[str], base: Path | None) -> Path | None:
    """``cd <字面路徑>`` 之後 shell 的工作目錄；不是可靠的字面路徑回 None。

    認得 ``cd -P X``／``cd -L X``／``cd -- X``、``Set-Location -Path X``、
    以及尾端的重導向（``2>&1``、``2>/dev/null``）。目標必須是不含變數、指令
    替換、萬用字元、``~`` 的路徑，且實際是存在的目錄（``cd X; cmd`` 在 X
    不存在時 cd 會失敗、工作目錄不變）。認不得的形式回 None——呼叫端要把它
    當成「追不準」，整則指令停用 skills 例外。
    """
    targets: list[str] = []
    after_dd = False
    i = 1
    n = len(tokens)
    while i < n:
        tok = _unquote(tokens[i])
        low = tok.lower()
        if not after_dd:
            m = _CD_REDIR_RE.match(tok)
            if m:
                i += 1 if m.group(1) else 2  # 運算子與目標分開寫時一起跳過
                continue
            if low == "--":
                after_dd = True
                i += 1
                continue
            if low in ("-p", "-l", "-e", "-@", "-path", "-literalpath", "/d"):
                i += 1
                continue
            if tok.startswith("-"):
                return None  # 認不得的旗標（含單獨的 `-`）
        targets.append(tokens[i])
        i += 1
    if len(targets) != 1:
        return None
    text = _normalize_token_path(targets[0])
    if (text is None or text.startswith("-")
            or any(ch in text for ch in "*?[](){}")):
        return None
    resolved = _resolve_from(text, base)
    if resolved is None or not resolved.is_dir():
        return None
    return resolved


def _is_relative_text(raw: str) -> bool:
    """這個路徑字串是不是（或無法確定不是）相對路徑。"""
    normalized = _normalize_token_path(raw)
    return normalized is None or not Path(normalized).is_absolute()


CWD_IN_SENSITIVE_REASON = (
    "目前的工作目錄在 .claude／.ssh／.gnupg 這類目錄裡，相對路徑（含沒給 path "
    "的 Grep／Glob）不開放。請改用絕對路徑。")


def check_path(raw_path: str, ctx: GuardContext) -> Decision:
    """寫入型工具的路徑守衛：必須在 cwd 內，且不是敏感檔。"""
    if not raw_path:
        return _deny("path_missing",
                     "這次工具呼叫沒有給路徑，執行器無法確認它寫在哪裡。"
                     "請改用明確的相對路徑（相對於工作目錄）。")
    if _is_unc(raw_path):
        return _deny("path_unc", UNC_REASON)
    if _is_relative_text(raw_path) and base_in_sensitive(ctx):
        # 事件 cwd 在敏感目錄裡：相對路徑實際指到哪裡，守衛用固定 cwd 解析
        # 會對不上。一律拒絕（一般情況仍用固定 cwd 解析，沒有放寬）
        return _deny("path_cwd_in_sensitive", CWD_IN_SENSITIVE_REASON)
    resolved = _resolve(raw_path, ctx)
    if resolved is None:
        return _deny("path_unresolvable", "這個路徑無法解析，拒絕寫入。")
    roots = repo_roots(ctx)
    if not roots:  # pragma: no cover - cwd 解析不出來
        return _deny("path_unresolvable", "這個路徑無法解析，拒絕寫入。")
    # repo 外只有兩個例外：這筆 run 的附件目錄，與設定明列的 `extra_write_dirs`。
    # 敏感檔名的檢查照走——放行的是「位置」，不是「什麼檔都行」
    exempt = _in_downloads(resolved, ctx) or _in_extra_write(resolved, ctx)
    if not exempt and _protected_hit(resolved, ctx):
        return _deny(
            "path_protected",
            "那是執行器自己的目錄（設定與 hooks），任何 run 都不能動。"
            "要調整限制請問人類。")
    if not exempt and not _within_roots(resolved, roots):
        listed = "、".join(str(r) for r in roots)
        return _deny("path_outside_cwd",
                     f"只能寫這個專案的 repo（{listed}）以內的檔案。"
                     "這次的路徑在外面，要動別的專案請開一張新的卡讓人類派工。")
    if _is_sensitive_name(resolved.name):
        return _deny("path_sensitive",
                     "設定檔與金鑰（.env、*.pem 這類）不能讀也不能寫。"
                     + USE_CONFIG_VIA_SCRIPT
                     + "需要新的環境變數請寫進卡裡請人類設定。")
    parts = {_norm_seg(p) for p in resolved.parts}
    hit = parts & _sensitive_dir_set()
    if hit:
        # 寫入**沒有** skills 例外：`.claude/skills/` 只開放讀取與執行
        return _deny("path_sensitive_dir",
                     _sensitive_dir_reason(hit, action="寫"))
    return ALLOW


def check_read_path(raw_path: str, ctx: GuardContext, *,
                    skip_relative: bool = False) -> Decision:
    """讀取型工具（Read／Glob／Grep）的路徑守衛。

    **不限 cwd**：看別的 repo 的程式碼是正常的調查。擋的是敏感檔本身——
    少了這一層，`.env` 與私鑰只要換一個工具就讀得到，而 hook 的 log 上看起來
    與一次普通的 Read 沒有差別。

    相對路徑以事件 cwd（shell 現在的目錄）解析後**再判斷一次**：事件 cwd 在
    skills 裡時，字面沒有 ``.claude`` 的 ``../../settings.json`` 實際指到
    ``.claude/settings.json``。
    """
    raw = _unquote(str(raw_path or "")).strip()
    if not raw:
        return ALLOW
    if _is_unc(raw):
        return _deny("read_unc", UNC_REASON)
    segments = _path_segments(raw)
    for seg in segments:
        if _sensitive_segment(seg):
            return _deny("read_sensitive",
                         f"「{seg}」屬於設定檔或金鑰（.env、*.pem、*.key、"
                         "id_rsa 這類），不能讀。" + USE_CONFIG_VIA_SCRIPT)
    dirs = _sensitive_dir_set()
    base = shell_base(ctx)
    skills_ok: bool | None = None  # 只有碰到 .claude 才需要判斷
    claude_seen = False
    for seg in segments:
        low = _norm_seg(seg)
        if low not in dirs:
            continue
        if low == ".claude" and not claude_seen:
            claude_seen = True
            if skills_ok is None:
                skills_ok = skills_read_allowed(raw, ctx, base=base)
            if skills_ok:
                continue  # 只放行第一個 .claude；第二個以後照擋
        return _deny("read_sensitive_dir",
                     _sensitive_dir_reason({low}, action="讀"))
    if (not skip_relative and _is_relative_text(raw)
            and base_in_sensitive(ctx)):
        return _deny("read_cwd_in_sensitive", CWD_IN_SENSITIVE_REASON)
    hit = _resolved_sensitive(raw, ctx, base)
    if hit and not (hit == {".claude"}
                    and skills_read_allowed(raw, ctx, base=base)):
        return _deny("read_sensitive_dir",
                     _sensitive_dir_reason(hit, action="讀"))
    if not any(ch in raw for ch in "*?["):
        resolved = _resolve(raw, ctx)
        if (resolved is not None and not _in_downloads(resolved, ctx)
                and _protected_hit(resolved, ctx)):
            return _deny("read_protected",
                         "那是執行器自己的目錄（設定、狀態與 hooks），"
                         "任何 run 都不能讀。要調整限制請問人類。")
    return ALLOW


# ── git ─────────────────────────────────────────────────────────

def _check_git_globals(args: list[str], ctx: "GuardContext | None" = None
                       ) -> tuple[Decision | None, str, list[str]]:
    """剝掉子命令前的全域選項，順便擋掉會換工作樹／換設定的那幾個。

    🚨 ``-C``、``--git-dir``、``--work-tree`` 會把整條命令搬到別的 repo 去做，
    而 ``-c k=v`` 可以就地關掉簽章、換掉 hooks 或塞進一個憑證 helper。舊版
    直接 ``startswith("-") → continue``，於是 ``git -C log push`` 的子命令被
    當成 ``log``，push 整條放行。
    """
    i = 0
    while i < len(args):
        tok = args[i]
        low = tok.lower()
        base = low.split("=", 1)[0]
        if (tok == "-C" and ctx is not None and ctx.release_push
                and i + 1 < len(args)
                and _within_cwd(args[i + 1], ctx)):
            # release_fix：多個 repo 各有一個暫存 worktree，agent 要能用
            # `git -C <worktree>` 在它們之間切換。只放行落在可寫範圍
            # （worktree）以內的路徑，真工作樹仍然是「別的 repo」
            i += 2
            continue
        if tok == "-C" or (tok.startswith("-C") and len(tok) > 2) \
                or base in ("--git-dir", "--work-tree"):
            return (_deny("git_global_path",
                          "派工只能在目前的工作樹上操作。-C／--git-dir／"
                          "--work-tree 會把這條命令搬到別的 repo 去做，"
                          "而那個 repo 沒有人在看。要動別的 repo 請開一張"
                          "新的卡。"), "", [])
        if base == "--namespace":
            i += 1 if "=" in tok else 2
            continue
        if low == "-c" or (low.startswith("-c") and "=" in tok):
            kv = tok[2:] if low != "-c" else (args[i + 1] if i + 1 < len(args)
                                              else "")
            decision = _check_git_config_kv(_unquote(kv))
            if decision is not None:
                return (decision, "", [])
            i += 1 if low != "-c" else 2
            continue
        if tok.startswith("-"):
            i += 1
            continue
        return (None, low, args[i + 1:])
    return (None, "", [])


def _check_git_config_kv(kv: str) -> Decision | None:
    key = kv.split("=", 1)[0].strip().lower()
    value = kv.split("=", 1)[1].strip().lower() if "=" in kv else ""
    if any(key.startswith(p) for p in GIT_CREDENTIAL_PREFIXES):
        return _deny("git_credential_env", CREDENTIAL_REASON)
    if key == "commit.gpgsign" or key == "tag.gpgsign":
        if value in ("false", "0", "no", "off", ""):
            return _deny("git_config_override",
                         "不能用 -c 關掉簽章。簽章失敗就把 staged 狀態留著、"
                         "在卡裡寫清楚卡在哪，由人類處理。")
        return None
    if any(key.startswith(p) for p in GIT_CONFIG_DENY_PREFIXES):
        return _deny("git_config_override",
                     f"不能用 -c 覆寫「{key}」：hooks、簽章與遠端改寫這幾項"
                     "決定了這次 commit 到底有沒有經過檢查。需要調整請問人類。")
    return None


def _check_git(tokens: list[str], ctx: GuardContext) -> Decision:
    decision, sub, rest = _check_git_globals([t for t in tokens[1:]], ctx)
    if decision is not None:
        return decision
    if ctx.release_push:
        if ctx.release_push.get("pick") and sub in (
                "merge", "commit", "checkout", "switch"):
            # 挑選上版的 release_fix 只報告：merge／commit／換分支都可能把
            # 沒勾選的內容帶進 worktree，再靠 tag 推出去
            return _deny(
                "git_pick_mode",
                f"挑選上版的 release_fix 不能 git {sub}：這次只上勾選的 "
                "commit，來源分支不能併進來。把狀況寫進報告就好。")
        if sub == "push":
            return _check_release_push(rest, ctx)
        if sub == "tag":
            return _check_release_tag(rest, ctx)
        if sub in ("merge", "merge-base", "ls-remote"):
            return ALLOW
    if sub == "push":
        return _deny("git_push",
                     "push 不由 agent 做。本機沒有人類看著，推送要房內人類從"
                     "儀表板按「推送」建一筆 push 派工。你把 commit 留在分支上"
                     "就好，並在卡裡寫清楚有幾顆待推。")
    if sub not in GIT_ALLOWED:
        return _deny("git_not_allowed",
                     f"git {sub or '(未知子命令)'} 不在允許清單裡"
                     "（只開放 status/diff/log/show/add/commit/branch 建立/"
                     "checkout 到允許分支/stash list/fetch/rev-parse/ls-files）。"
                     "需要其他 git 操作請寫進卡裡請人類處理。")
    if sub == "branch":
        bad = [t for t in rest if t in GIT_BRANCH_DESTRUCTIVE]
        if bad:
            return _deny("git_branch_destructive",
                         f"git branch {' '.join(bad)} 會刪掉或改掉分支，"
                         "不開放。只允許建立新分支。")
    if sub in ("checkout", "switch"):
        return _check_checkout(sub, rest, ctx)
    if sub == "stash":
        if not rest or rest[0].lower() != "list":
            return _deny("git_stash",
                         "只開放 git stash list。stash 會把別人的工作藏起來，"
                         "而遠端沒有人看得到它被藏到哪裡去了。")
    if sub == "config":
        return _check_git_config(rest)
    if sub == "remote":
        return _check_git_remote(rest)
    return ALLOW


CARD_TRAILER_HINT = (
    "提醒：這是階段 run，commit 訊息結尾要加一行 "
    "`Chatroom-Card: <卡片 id 前 8 碼>`（trailer，與前面空一行），"
    "對應這顆 commit 屬於的那張卡；不屬於任何卡的 commit 不加。"
    "這次的 commit 訊息沒看到這一行，下一顆請補上。")


def commit_card_hint(command: str, ctx: GuardContext) -> str:
    """stage run 的 ``git commit -m ...`` 沒帶 ``Chatroom-Card`` 時的提醒。

    **只提醒、不擋**：``-F`` 檔與編輯器形式本來就檢查不了，擋了只會卡死
    commit。非 stage run、沒有 ``-m``、訊息裡已有該行都回空字串。
    """
    if not ctx.stage_run or "chatroom-card" in (command or "").lower():
        return ""
    for seg in split_commands(command or ""):
        tokens = tokenize(seg)
        if _head_of(tokens) != "git":
            continue
        decision, sub, rest = _check_git_globals(tokens[1:])
        if decision is not None or sub != "commit":
            continue
        for tok in rest:
            if tok == "--":
                break
            low = tok.lower()
            if (low.startswith("--message")
                    or (tok.startswith("-") and not tok.startswith("--")
                        and "m" in tok[1:].split("=", 1)[0]
                        and "F" not in tok and "-C" not in tok)):
                return CARD_TRAILER_HINT
    return ""


RELEASE_PUSH_FLAGS = {"-v", "--verbose", "-q", "--quiet", "--porcelain"}
RELEASE_TAG_FLAGS = {"-a", "--annotate", "-s", "--sign", "-l", "--list",
                     "-n", "-v", "--verify"}


def _check_release_push(rest: list[str], ctx: GuardContext) -> Decision:
    """release_fix 的 `git push`：只能 `git push origin HEAD:<穩定分支>` 或推
    允許的 tag。其餘（force、刪除、--all／--tags／--mirror、`+` 前綴、裸
    `git push`、推本機分支名）一律擋——裸分支名會把使用者本機同名分支上
    還沒推的 commit 一起帶出去。"""
    branches = set(ctx.release_push.get("branches") or [])
    tags = set(ctx.release_push.get("tags") or [])
    why = ("release_fix 只能 `git push origin HEAD:<穩定分支>`"
           f"（{'、'.join(sorted(branches)) or '無'}）或推 tag"
           f"（{'、'.join(sorted(tags)) or '無'}）；"
           "force push、刪除與其他推送一律不開放。")
    positional: list[str] = []
    for tok in rest:
        tok = _unquote(tok)
        if tok.startswith("-"):
            if tok.lower() not in RELEASE_PUSH_FLAGS:
                return _deny("git_push_flag", why)
            continue
        positional.append(tok)
    if len(positional) < 2 or positional[0] != "origin":
        return _deny("git_push", why)
    for spec in positional[1:]:
        if spec.startswith("+") or spec.startswith(":"):
            return _deny("git_push_force", why)
        src, sep, dest = spec.partition(":")
        if not sep:
            name = src.removeprefix("refs/tags/")
            if name in tags and (src == name or src.startswith("refs/tags/")):
                continue
            return _deny("git_push", why)
        if src != "HEAD" or not dest:
            return _deny("git_push", why)
        if dest.removeprefix("refs/heads/") in branches:
            continue
        if dest.startswith("refs/tags/") and dest[len("refs/tags/"):] in tags:
            continue
        return _deny("git_push", why)
    return ALLOW


def _check_release_tag(rest: list[str], ctx: GuardContext) -> Decision:
    """release_fix 的 `git tag`：只能建（或列出）允許的 tag，不能刪、不能
    強制覆蓋既有的。"""
    tags = set(ctx.release_push.get("tags") or [])
    why = ("release_fix 只能建立這次上板的 tag"
           f"（{'、'.join(sorted(tags)) or '無'}）；刪除與覆蓋都不開放。")
    listing = False
    names: list[str] = []
    skip = False
    for tok in rest:
        if skip:
            skip = False
            continue
        tok = _unquote(tok)
        low = tok.lower()
        if low in ("-m", "--message"):
            skip = True
            continue
        if low in ("-l", "--list", "-n", "-v", "--verify"):
            listing = True
            continue
        if tok.startswith("-m") and len(tok) > 2:
            continue
        if tok.startswith("-"):
            if low not in RELEASE_TAG_FLAGS:
                return _deny("git_tag_flag", why)
            continue
        names.append(tok)
    if listing:
        return ALLOW
    if not names or any(n not in tags for n in names):
        return _deny("git_tag", why)
    return ALLOW


def _check_git_config(rest: list[str]) -> Decision:
    """只開放讀，而且**整條 token 都要是讀**。

    舊版只看 ``rest[0]``：``git config --get --global user.email x`` 的第一個
    token 是 ``--get``，於是一條會寫到全域設定的命令整條放行。
    """
    flags = [t.lower() for t in rest if t.startswith("-")]
    keys = [t for t in rest if not t.startswith("-")]
    if any(_unquote(k).lower().startswith("credential.") for k in keys):
        return _deny("git_credential_env", CREDENTIAL_REASON)
    if not flags or any(f not in GIT_CONFIG_READ_FLAGS for f in flags) \
            or len(keys) > 1:
        return _deny("git_config",
                     "只開放讀 git config（--get／--get-all／--list／"
                     "--show-origin 加一個設定名）。改設定會影響簽章、憑證"
                     "與身分，那是人類的事。")
    return ALLOW


def _check_git_remote(rest: list[str]) -> Decision:
    if not rest:
        return ALLOW
    if rest[0].lower() not in GIT_REMOTE_READ:
        return _deny("git_remote",
                     "只開放讀 git remote（-v／show／get-url）。")
    if any(t.startswith("-") and t.lower() not in ("-v", "--verbose")
           for t in rest[1:]):
        return _deny("git_remote",
                     "只開放讀 git remote（-v／show／get-url），"
                     "不接受其他旗標。")
    return ALLOW


def _check_checkout(sub: str, rest: list[str], ctx: GuardContext) -> Decision:
    creating = False
    targets: list[str] = []
    for tok in rest:
        low = tok.lower()
        if low in ("-b", "-c", "--create", "-B", "-C"):
            creating = True
            continue
        if tok == "--":
            return _deny(
                "git_checkout_path",
                f"git {sub} -- <路徑> 會把檔案還原成 HEAD 的樣子，"
                "未 commit 的修改會消失。要放棄修改請在卡裡說明，讓人類決定。")
        if tok.startswith("-"):
            continue
        targets.append(_unquote(tok))
    if not targets:
        return ALLOW
    branch = targets[0]
    if not branch_allowed(branch, ctx.allowed_branches):
        verb = "建立" if creating else "切換到"
        return _deny(
            "git_branch_not_allowed",
            f"不能{verb}分支「{branch}」。這台執行器只允許"
            f"{'、'.join(ctx.allowed_branches) or '(未設定)'}；"
            "jsai_prod、main、master 在任何 repo 都不可 checkout 也不可 push。")
    return ALLOW


def _check_network(tokens: list[str], segment: str,
                   ctx: GuardContext) -> Decision:
    hosts = _URL_RE.findall(segment)
    if not hosts:
        return _deny("network_no_url",
                     "執行器看不出這次網路呼叫要去哪個網域，所以不放行。"
                     "請把完整的 https URL 寫在指令裡。")
    for host in hosts:
        if not _domain_allowed(host, ctx.allowed_domains):
            return _deny(
                "network_domain",
                f"「{host}」不在允許網域清單裡"
                f"（{'、'.join(ctx.allowed_domains) or '目前是空的'}）。"
                "需要別的來源請問人類。")
    return ALLOW


# ── 進程包裝 ────────────────────────────────────────────────────

def _script_decision(raw: str, ctx: GuardContext,
                     st: "_CmdState | None" = None) -> Decision:
    if _within_cwd(raw, ctx):
        return ALLOW
    resolved = _resolve(raw, ctx)
    if resolved is not None and _in_extra_write(resolved, ctx):
        return ALLOW
    # skill 附帶的腳本（`<skill 目錄>/.claude/skills/...`）：skill 目錄在 repo
    # 之外時（cwd 是子 repo、skill 在上一層）也要跑得起來
    if (st is not None and st.skills_ok
            and skills_read_allowed(raw, ctx, base=st.base)):
        return ALLOW
    return _deny("script_outside_cwd",
                 "直譯器只能跑這個專案的 repo 以內的腳本。這些 repo 以外的"
                 "檔案這邊看不到也管不到，要跑它請在卡裡說明由人類處理。")


def _short_flag_has(tok: str, letter: str) -> bool:
    """單槓短旗標（含 ``-uc`` 這種合併寫法）裡有沒有某個字母。"""
    return (tok.startswith("-") and not tok.startswith("--")
            and letter in tok[1:].lower())


def _check_interpreter(head: str, args: list[str], ctx: GuardContext,
                       st: "_CmdState | None" = None) -> Decision:
    """直譯器：``-c``／``-e`` 這類旗標＝「下面那串字是程式碼」，一律擋。

    允許的形狀只有兩個：``python -m pytest``（跑測試）與跑一個 cwd 以內的
    腳本檔。
    """
    if head in PYTHON_HEADS:
        for i, tok in enumerate(args):
            low = tok.lower()
            if _short_flag_has(tok, "c"):
                return _deny_wrapper()
            if low == "-m":
                module = (args[i + 1].lower() if i + 1 < len(args) else "")
                if module.split(".")[0] != "pytest":
                    return _deny_wrapper()
                return ALLOW
            if tok.startswith("-"):
                continue
            return _script_decision(tok, ctx, st)
        return ALLOW
    flags = EVAL_FLAGS.get(head, set())
    for tok in args:
        low = _unquote(tok).lower()
        if low in flags or low.split("=", 1)[0] in flags:
            return _deny_wrapper()
        if tok.startswith("-"):
            continue
        return _script_decision(tok, ctx, st)
    return ALLOW


def _check_wrapper(head: str, tokens: list[str], ctx: GuardContext,
                   st: "_CmdState | None" = None) -> Decision:
    """殼層／直譯器包裝（審查 09/16 Critical）。

    🚨 ``cmd /c git push`` 的第一個 token 是 ``cmd``：所有「看子命令」的規則
    都攔不到它，而 push 照樣推上去了。包裝本身擋掉，才輪得到底下那層規則。
    """
    raw_first = _unquote(tokens[0])
    args = tokens[1:]
    if raw_first == ".":
        # PowerShell 的 dot-source：跑的是那個檔案裡的所有東西
        for tok in args:
            if not tok.startswith("-"):
                return _script_decision(tok, ctx, st)
        return ALLOW
    if head in SHELL_WRAPPER_HEADS:
        return _deny_wrapper()
    if head in INLINE_EXEC_HEADS:
        return _deny_wrapper()
    if head in POSIX_SHELL_HEADS:
        for tok in args:
            if _short_flag_has(tok, "c"):
                return _deny_wrapper()
            if tok.startswith("-"):
                continue
            return _script_decision(tok, ctx, st)
        return ALLOW
    if head in PYTHON_HEADS or head in NODE_HEADS or head in EVAL_FLAGS:
        return _check_interpreter(head, args, ctx, st)
    if head in NPM_HEADS:
        lows = {_unquote(t).lower() for t in args}
        if lows & NPM_DENIED_SUBS:
            return _deny_wrapper()
        for tok in args:
            name = _basename(tok).lower()
            name = name[:-4] if name.endswith(".exe") else name
            if name in SHELL_WRAPPER_HEADS or name in POSIX_SHELL_HEADS \
                    or name in INLINE_EXEC_HEADS:
                return _deny_wrapper()
        return ALLOW
    return ALLOW


@dataclass
class _CmdState:
    """一則 shell 指令判斷過程中的狀態。"""

    # 相對路徑的基準（事件 cwd＋cd 追蹤）；不明＝None，只認絕對路徑
    base: Path | None
    # False＝整則指令停用 `.claude/skills` 例外（出現追不準的 cd 類指令）
    skills_ok: bool = True
    # 事件 cwd 本身在 .claude 之類的目錄裡
    base_sensitive: bool = False
    # 最近一次 `_check_segment` 有沒有放行 skills 底下的路徑（管線下游要再查）
    skills_used: bool = False


def _head_of(tokens: list[str]) -> str:
    if not tokens:
        return ""
    head = _basename(tokens[0]).lower()
    return head[:-4] if head.endswith(".exe") else head


def _check_cd(tokens: list[str]) -> Decision:
    """cd 類指令的入口守衛：目標字面含 ``.claude`` 一律拒絕。

    不論追不追得準、不論是不是 skills：cd 進去之後的相對路徑（``../../
    settings.json``）字面上沒有 ``.claude``，後面沒人查得到。
    """
    for tok in tokens[1:]:
        low = _unquote(tok).lower().replace("\\", "/")
        if ".claude" in low:
            return _deny("cd_into_claude", CD_INTO_CLAUDE_REASON)
    return ALLOW


def _plan_cd_tracking(tokenized: list[list[str]], ops: list[str],
                      base: Path | None) -> tuple[list[Path | None], bool]:
    """第一輪：算出每一段開始時的 shell 目錄，並回報有沒有追不準的 cd 類指令。"""
    bases: list[Path | None] = []
    untrackable = False
    cur = base
    for idx, tokens in enumerate(tokenized):
        bases.append(cur)
        head = _head_of(tokens)
        if head not in _CD_HEADS:
            continue
        next_op = ops[idx + 1] if idx + 1 < len(ops) else ""
        new = None
        if (head in ("cd", "chdir", "sl", "set-location")
                and ops[idx] in _SAFE_CHAIN_OPS and next_op in _SAFE_CHAIN_OPS):
            new = _cd_target(tokens, cur)
        if new is None:
            untrackable = True  # pushd／popd、子 shell 裡的、`||` 之後的、認不得的
        cur = new
    return bases, untrackable


def check_command(command: str, ctx: GuardContext) -> Decision:
    """Bash / PowerShell 的指令守衛。

    ⚠️ matcher 一定要同時含 ``Bash`` 與 ``PowerShell``：實測 Windows 上模型
    預設選 PowerShell，只擋 Bash 時連 ``echo hi`` 都直接跑過去。
    """
    if len(command) > MAX_COMMAND_CHARS:
        return _deny("command_too_large",
                     "這則指令太長，守衛無法在時限內檢查完。請拆成幾個較短的"
                     "指令，或把內容寫成檔案再執行。")
    if _SCRIPTBLOCK_RE.search(command):
        # `& { git push }`：`&` 是 split_commands 的分隔符，切完就看不到了
        return _deny_wrapper()
    segments = _split_ops(command)
    tokenized = [tokenize(seg) for seg, _ in segments]
    ops = [op for _, op in segments]
    if (ctx.investigate and _has_odd_chars(command)
            and any(_is_acli_token(t) for toks in tokenized for t in toks)):
        return _acli_deny(
            "acli_odd_chars",
            "含 acli 的指令裡有不尋常的空白、控制字元或彎引號（例如 NBSP、"
            "全形空白、“ ”），守衛與 shell 對它們的切法不同。請只用一般空格"
            "與直引號。", ctx)
    if (ctx.investigate and _LINE_JOIN_RE.search(command)
            and any(_is_acli_token(t) for toks in tokenized for t in toks)):
        # 🚨 `_split_ops` 把反引號與換行當分隔符，但在 PowerShell／Bash 裡它們
        # 是跳脫與續行：接在 acli 指令後面的下一段其實是同一個指令的旗標
        # （`... -F 草稿 `⏎--jql x`），逐段檢查會漏掉它。合法的留言指令
        # 用不到這兩種寫法，整則擋掉
        return _acli_deny(
            "acli_line_join",
            "含 acli 的指令不能用反引號或行尾續行串起來，請寫成單獨一行。",
            ctx)
    if sum(len(t) for t in tokenized) > MAX_COMMAND_TOKENS:
        return _deny("command_too_large",
                     "這則指令的參數太多，守衛無法在時限內檢查完。請拆成幾個"
                     "較短的指令。")
    st = _CmdState(base=shell_base(ctx))
    st.base_sensitive = base_in_sensitive(ctx)
    unquoted = _QUOTED_RE.sub("", command)
    grouped = bool(_GROUPING_RE.search(unquoted))
    if grouped:
        st.base = None  # 子 shell／群組：相對路徑的基準追不準
        # `$(...)`、反引號、`<(...)`、群組：skills 的輸出可能被包起來當別的
        # 指令的參數，下游沒人檢查——整則停用 skills 例外
        st.skills_ok = False
    bases, untrackable = _plan_cd_tracking(tokenized, ops, st.base)
    recognized = sum(1 for t in tokenized if _head_of(t) in _CD_HEADS)
    cd_words = len(_CD_WORD_RE.findall(unquoted))
    if untrackable or cd_words > recognized or (grouped and cd_words):
        # 追不準的 cd 類指令：整則指令的 skills 例外停用（任何 token 字面含
        # .claude 都拒絕，等同沒有這條例外）
        st.skills_ok = False
    for idx, tokens in enumerate(tokenized):
        head = _head_of(tokens)
        if head in _CD_HEADS:
            decision = _check_cd(tokens)
            if not decision.allowed:
                return decision
        st.base = bases[idx]
        st.skills_used = False
        decision = _check_segment(segments[idx][0], ctx, st, tokens)
        if not decision.allowed:
            return decision
        if st.skills_used:
            # skills 的輸出經管線交給下游：每一個下游片段都要是唯讀過濾指令
            j = idx + 1
            while j < len(tokenized) and ops[j] in _PIPE_OPS:
                decision = _check_pipe_filter(tokenized[j])
                if not decision.allowed:
                    return decision
                j += 1
    return ALLOW


def _is_mutating(head: str, tokens: list[str]) -> bool:
    """這個指令會不會改檔（含 ``sed -i``）。白名單之外的第二道。"""
    if head in _MUTATING_HEADS:
        return True
    if head == "sed":
        return any(t.lower().startswith("--in-place")
                   or _short_flag_has(t, "i") for t in tokens[1:])
    return False


def _redirect_target(tokens: list[str], i: int) -> bool:
    """第 i 個 token 是不是重導向（``> f``、``>> f``、``2> f``、``&> f``、
    ``>| f``、``>& f``）的目標。"""
    if i <= 0:
        return False
    return bool(_REDIR_OP_RE.match(_unquote(tokens[i - 1])))


def _script_index(head: str, tokens: list[str]) -> int | None:
    """直譯器指令裡「被執行的腳本」是第幾個 token；認不出來回 None。"""
    def first_arg(start: int) -> int | None:
        for j in range(start, len(tokens)):
            tok = _unquote(tokens[j])
            if tok.startswith("-"):
                continue
            return j
        return None

    if head in PYTHON_HEADS or head in NODE_HEADS:
        for j in range(1, len(tokens)):
            tok = _unquote(tokens[j])
            if tok.lower() == "-m":
                return None
            if tok.startswith("-"):
                continue
            if head in ("deno", "bun") and tok.lower() == "run":
                return first_arg(j + 1)
            return j
        return None
    if head in POSIX_SHELL_HEADS:
        return first_arg(1)
    if head == "uv":
        if len(tokens) < 2 or _unquote(tokens[1]).lower() != "run":
            return None
        j = 2
        while j < len(tokens):
            tok = _unquote(tokens[j])
            if tok.lower() in ("--with", "--python", "-p", "--project",
                               "--directory"):
                j += 2
                continue
            if tok.startswith("-"):
                j += 1
                continue
            return j
        return None
    if head in NPM_HEADS:
        j = first_arg(1)
        if j is None:
            return None
        tool = _basename(tokens[j]).lower()
        tool = tool[:-4] if tool.endswith(".exe") else tool
        if tool in ("tsx", "ts-node", "node", "bun"):
            return first_arg(j + 1)
        return None
    return None


def _output_arg(head: str, tokens: list[str]) -> bool:
    """有沒有輸出型參數：`-o`（依指令頭）、附著寫法 `-o值`、`-O`、
    `--output*`、`--log-file*`、`--out-file*`、`of=`。"""
    for tok in tokens[1:]:
        raw = _unquote(tok)
        low = raw.lower()
        if raw.startswith("--"):
            if low.startswith(("--output", "--log-file", "--out-file",
                               "--outfile")):
                return True
        elif raw.startswith("-") and len(raw) > 1:
            if raw.startswith("-O"):
                return True  # less -O／-Ofile（記錄檔）
            if low.startswith("-o") and head not in _O_FLAG_OK_HEADS:
                return True  # `-o` 與附著寫法 `-ofile`
        elif low.startswith("of="):
            return True
    return False


def _redirects_only_to_null(tokens: list[str]) -> bool:
    """所有輸出重導向都導到 fd 或 null（`2>&1`、`>/dev/null`）才回 True。"""
    for i, tok in enumerate(tokens):
        raw = _unquote(tok)
        m = _REDIR_OUT_RE.match(raw) or _REDIR_INLINE_RE.match(raw)
        if not m:
            continue
        if _REDIR_OP_RE.match(raw):
            target = _unquote(tokens[i + 1]).lower() if i + 1 < len(tokens) else ""
        else:
            target = m.group(1).lower()
        if target not in _NULL_TARGETS and not target.isdigit():
            return False
    return True


def _check_pipe_filter(tokens: list[str]) -> Decision:
    """skills 的輸出被管線交給這個下游片段：只能是唯讀過濾指令。"""
    head = _head_of(tokens)
    reason = ("skills 的輸出只能接唯讀過濾指令（head、tail、wc、grep、rg、sort、"
              "uniq、cut、tr、cat、Select-String、Select-Object 等），不能接"
              "xargs、while、for、tee、sh、node、ForEach-Object 或寫檔。")
    if head not in _PIPE_FILTER_HEADS:
        return _deny("skills_pipe_not_filter", reason + SKILLS_READ_NOTE)
    if head in _PS_FILTER_HEADS and any(
            ch in tok for tok in tokens for ch in "{}()"):
        return _deny("skills_pipe_not_filter", reason + SKILLS_READ_NOTE)
    if _output_arg(head, tokens) or not _redirects_only_to_null(tokens):
        return _deny("skills_pipe_not_filter", reason + SKILLS_READ_NOTE)
    return ALLOW


_SED_REASON = "sed 在 skills 底下只能用 -n 加行號範圍（例如 sed -n '1,60p'）。"


def _sed_denied(tokens: list[str], skills_idx: set[int]) -> str:
    """sed -n：每一個腳本（-e／--expression 或第一個位置參數）都只能是
    「行號範圍＋p／d／q／=」；-f／--file、-i、其他旗標一律拒絕。"""
    if not any(_short_flag_has(_unquote(t), "n") for t in tokens[1:]):
        return _SED_REASON
    scripts: list[str] = []
    positional: list[tuple[int, str]] = []
    explicit = False
    expect = False
    for i, tok in enumerate(tokens[1:], start=1):
        text = _unquote(tok)
        if expect:
            scripts.append(tok)
            expect = False
            continue
        if text in ("-e", "--expression"):
            explicit = expect = True
        elif text.startswith("--expression="):
            explicit = True
            scripts.append(text.split("=", 1)[1])
        elif text.startswith(("-f", "--file")):
            return _SED_REASON
        elif text.startswith("-e") and len(text) > 2:
            explicit = True
            scripts.append(text[2:])
        elif text.startswith("-"):
            if text not in _SED_SAFE_FLAGS and not re.fullmatch(
                    r"-n[Er]*", text):
                return _SED_REASON
        elif i not in skills_idx:
            positional.append((i, tok))
    if expect:
        return _SED_REASON
    if not explicit:
        if not positional:
            return _SED_REASON
        scripts.append(positional[0][1])
    if not scripts or any(not _SED_SCRIPT_RE.match(sc) for sc in scripts):
        return _SED_REASON
    return ""


def _skills_use_denied(head: str, tokens: list[str],
                       skills_idx: set[int]) -> str:
    """skills 底下的路徑出現在這個指令裡：是不是唯讀引用？不是就回拒絕理由。

    白名單：指令頭是明列的唯讀指令（輸出型參數與重導向一律擋），或是以直譯器
    執行 skills 裡的腳本（skills 路徑必須就是被執行的腳本，不能是其他參數）。
    """
    if head in _READONLY_HEADS:
        if _output_arg(head, tokens):
            return "唯讀指令不能帶輸出型參數（-o、--output、--log-file、of=）。"
        if head == "find" and any(
                _unquote(t).lower() in _FIND_FORBIDDEN
                or _unquote(t).lower().startswith(("-fprint", "-fls"))
                for t in tokens[1:]):
            return "find 在 skills 底下不能帶 -delete、-exec、-ok、-fprint 這類動作。"
        if head == "rg" and any(
                _unquote(t).lower().split("=", 1)[0] in ("--pre", "--pre-glob")
                for t in tokens[1:]):
            return "rg 帶 --pre／--pre-glob 會執行外部程式，不算唯讀。"
        if head == "sed":
            return _sed_denied(tokens, skills_idx)
        return ""
    script = _script_index(head, tokens)
    if script is not None and skills_idx == {script}:
        return ""
    return ("skills 底下只能用唯讀指令引用（cat、ls、head、tail、grep、sed -n、"
            "find 等），或以 node／python／uv run 執行其中的腳本；其他指令"
            "（含改檔、複製、輸出型參數）不開放。")


# ── Jira 附件腳本（jira-ticket-workflow/scripts/jira_attachments.py）──────
# 形狀：`python <允許根>/.claude/skills/jira-ticket-workflow/scripts/
# jira_attachments.py list|download|upload <KEY> ...`。腳本本身已經能被
# skills 例外跑起來；這裡補兩件事：
# 1. `--out DIR`（download）與 `upload` 的檔案參數是**路徑**，要落在寫入範圍
#    （repo／extra_write_dirs／這筆 run 的附件目錄）以內；
# 2. `canonical_jira_attach_command`：給 hook 把腳本路徑改寫成「允許根解析後的
#    絕對路徑」，`--allowedTools` 的精確前綴規則（run.jira_attachment_rules）
#    才比對得到（cwd 在子 repo 時模型常寫 `../.claude/...`）。
JIRA_ATTACH_SCRIPT_PARTS = (".claude", "skills", "jira-ticket-workflow",
                            "scripts", "jira_attachments.py")
JIRA_ATTACH_SUBCOMMANDS = ("list", "download", "upload")
_JIRA_COMPOUND_RE = re.compile(r"[|&;<>`\n\r]|\$\(")


def jira_attach_script_path(raw: str, ctx: GuardContext,
                            base: Path | None) -> Path | None:
    """token 解析後若恰是某個允許根底下的 Jira 附件腳本，回傳規範化的路徑
    （以那個允許根為準）；否則 None。"""
    text = _normalize_token_path(raw)
    if text is None or any(ch in text for ch in "*?["):
        return None
    resolved = _resolve_from(text, base)
    if resolved is None:
        return None
    for root in _skills_read_roots(ctx):
        rel = _relative_parts(resolved, root)
        if rel is not None and [s.lower() for s in rel] == list(
                JIRA_ATTACH_SCRIPT_PARTS):
            return root.joinpath(*JIRA_ATTACH_SCRIPT_PARTS)
    return None


def _jira_attach_path_args(tokens: list[str], script: int) -> list[str]:
    """腳本之後會被當成本機路徑寫入／讀取的參數：`--out` 的值，與 upload 的
    檔案。tokens 是整段指令（含直譯器與腳本），script 是腳本的 index。"""
    args = [_unquote(t) for t in tokens[script + 2:]]
    sub = (_unquote(tokens[script + 1]).lower()
           if len(tokens) > script + 1 else "")
    paths: list[str] = []
    i = 0
    positional = 0
    while i < len(args):
        a = args[i]
        low = a.lower()
        if low == "--out":
            if i + 1 < len(args):
                paths.append(args[i + 1])
            i += 2
            continue
        if low.startswith("--out="):
            paths.append(a.split("=", 1)[1])
        elif low in ("--max-mb",):
            i += 2
            continue
        elif a.startswith("-"):
            pass
        else:
            positional += 1
            # upload <KEY> <FILE>...：第一個位置參數是票號，其餘是檔案
            if sub == "upload" and positional > 1:
                paths.append(a)
        i += 1
    return paths


def _check_jira_attach(tokens: list[str], ctx: GuardContext,
                       st: "_CmdState") -> Decision:
    """Jira 附件腳本的路徑參數必須落在寫入範圍內（沿用 check_path）。"""
    script = _script_index(_head_of(tokens), tokens)
    if script is None or jira_attach_script_path(
            tokens[script], ctx, st.base) is None:
        return ALLOW
    for raw in _jira_attach_path_args(tokens, script):
        text = _normalize_token_path(raw)
        if text is None:
            return _deny("jira_attach_path",
                         f"附件路徑「{raw}」含變數或 ~，無法確認位置。"
                         "請改用明確的路徑。")
        target = _resolve_from(text, st.base)
        if target is None:
            return _deny("jira_attach_path",
                         f"附件路徑「{raw}」無法解析（相對路徑需要已知的"
                         "工作目錄）。請改用絕對路徑。")
        decision = check_path(str(target), ctx)
        if not decision.allowed:
            return decision
    return ALLOW


def canonical_jira_attach_command(command: str,
                                  ctx: GuardContext) -> str | None:
    """單一 `python <jira_attachments.py> list|download|upload ...` 指令回傳
    「腳本路徑改成允許根解析後的絕對路徑（正斜線）」的版本；不是這個形狀、
    已經是規範形式或路徑含空白時回 None。

    只改腳本那個 token，其餘參數原樣保留。必須在 `check_command` 放行之後才
    呼叫（改寫的結果是原指令的同義寫法，不放寬任何東西）。"""
    if _JIRA_COMPOUND_RE.search(command):
        return None
    tokens = tokenize(command.strip())
    if len(tokens) < 3 or _head_of(tokens) not in PYTHON_HEADS:
        return None
    if _unquote(tokens[2]).lower() not in JIRA_ATTACH_SUBCOMMANDS:
        return None
    base = shell_base(ctx)
    canon = jira_attach_script_path(tokens[1], ctx, base)
    if canon is None:
        return None
    text = canon.as_posix()
    if any(ch.isspace() for ch in text) or text == tokens[1]:
        return None
    return " ".join([tokens[0], text, *tokens[2:]])


# ── investigate 的 Jira 留言守衛（acli）──────────────────────────────
# investigate 本來是唯讀；它第一次能寫外部系統，所以收得很窄：
# - `acli jira workitem` 底下只放行讀取子指令，與 `comment create`／`comment list`；
# - `comment create` 只准 `--key` 在票號名單內、`--body-file` 在這筆 run 的
#   附件目錄（`downloads_dir`，run 目錄底下唯一 agent 寫得進去的地方）內，
#   其餘旗標一律擋——`--jql`／`--filter` 能把留言灑到名單外的票，`--edit-last`
#   會改別人的留言，`--body`／`--editor` 讓「人看過的草稿」與「發出去的內容」
#   不是同一份檔。
# 🚨 這一層**只能**驗證票號、旗標與檔案位置。人類有沒有同意那份草稿，
# 守衛看不到；那一步只靠 prompts/investigate.md 要求 agent 照做。
# 🚨 **只擋直接呼叫形式**（`acli ...` 或 `acli.exe ...` 開頭的一段）。變數、
# 別名、函式、字串拼接等間接寫法既不吻合這裡的檢查、也不吻合
# `--allowedTools` 的放行規則，會落到 auto mode 分類器與 Jira 帳號本身的
# 權限——這一層不保證擋得住它們。
def _has_odd_chars(text: str) -> bool:
    """有 ASCII 空白（空格、\\t、\\r、\\n）以外的空白、控制、格式字元，或
    U+2018–U+201F 的引號類字元。

    PowerShell 把 NBSP、U+3000 等當參數分隔、把彎引號當引號，而 `tokenize`
    兩者都不認：旗標或 `..` 因此躲在守衛看不見的地方。
    """
    for ch in text:
        if ch in " \t\r\n":
            continue
        if "\u2018" <= ch <= "\u201f" or ch.isspace():
            return True
        if unicodedata.category(ch) in ("Cc", "Cf", "Zs", "Zl", "Zp"):
            return True
    return False


_LINE_JOIN_RE = re.compile(r"`|\\[ \t]*\r?\n")
_ACLI_LEAD = "$({@&`\"' "
_ACLI_READ_SUBS = {"view", "search", "list-watchers"}
# 需要第二層子指令的群組：只放行列出的讀取項
_ACLI_READ_GROUPS = {"attachment": {"list"}, "link": {"list", "type"},
                     "watcher": {"list"}}
_ACLI_HELP = {"-h", "--help"}
_ACLI_BOOL_FLAGS = {"--json", "--ignore-errors"}
_ACLI_DENIED_LONG = {"--jql", "--filter", "--edit-last", "--editor", "--body"}
_ACLI_COMMENT_HOW = (
    "留言只能用 `acli jira workitem comment create --key <名單內的票號> "
    "--body-file <草稿檔>`，草稿檔要放在這一輪的附件目錄"
    "（`{downloads}`）底下，而且要先經人類同意。")


def _is_acli_token(tok: str) -> bool:
    name = _basename(tok.strip(_ACLI_LEAD + ")}")).lower()
    return re.sub(r"\.(exe|cmd|bat|ps1)$", "", name) == "acli"


def _acli_deny(rule: str, reason: str, ctx: GuardContext) -> Decision:
    downloads = ctx.downloads_dir.as_posix() if ctx.downloads_dir else "（未設定）"
    return _deny(rule, reason + _ACLI_COMMENT_HOW.format(downloads=downloads))


def _check_acli_comment(rest: list[str], ctx: GuardContext,
                        st: "_CmdState") -> Decision:
    """`acli jira workitem comment ...` 之後的參數（不含 `comment`）。"""
    sub = rest[0].lower() if rest else ""
    if sub == "list":
        return ALLOW
    if sub != "create":
        return _acli_deny(
            "acli_comment_sub",
            "調查只能用 `comment create` 發留言（`comment list` 可讀）；"
            "`update`／`delete`／`visibility` 與省略子指令都不開放。", ctx)
    if rest[1:] in (["--help"], ["-h"]):
        return ALLOW  # 只印說明，不執行
    if not ctx.jira_comment_keys:
        return _acli_deny(
            "acli_comment_no_keys",
            "這筆調查的卡標題與簡述裡沒有票號，沒有可以留言的票。"
            "把結論寫進回房報告即可。", ctx)
    keys: list[str] = []
    files: list[str] = []
    args = rest[1:]
    i = 0
    while i < len(args):
        arg = args[i]
        low = arg.lower()
        if arg == "--" or not arg.startswith("-"):
            return _acli_deny(
                "acli_comment_args",
                f"「{arg}」不是認得的寫法。", ctx)
        name = low.split("=", 1)[0]
        if name in _ACLI_DENIED_LONG or low.startswith(("-e", "-b")):
            return _acli_deny(
                "acli_comment_flag",
                f"「{arg}」不開放（`--jql`／`--filter` 會灑到名單外的票，"
                "`--edit-last` 會改掉既有留言，`--body`／`--editor` 讓發出的"
                "內容不是人看過的那份草稿檔）。", ctx)
        if arg in _ACLI_BOOL_FLAGS:
            i += 1
            continue
        value: str | None = None
        kind = ""
        if arg in ("-k", "--key", "-F", "--body-file"):
            kind = "key" if arg in ("-k", "--key") else "file"
            if i + 1 >= len(args):
                return _acli_deny("acli_comment_args",
                                  f"「{arg}」後面沒有值。", ctx)
            value = args[i + 1]
            i += 2
        elif arg.startswith(("--key=", "--body-file=")):
            kind = "key" if arg.startswith("--key=") else "file"
            value = arg.split("=", 1)[1]
            i += 1
        elif arg.startswith(("-k", "-F")) and not arg.startswith("--"):
            kind = "key" if arg.startswith("-k") else "file"
            value = arg[2:]
            i += 1
        else:
            return _acli_deny("acli_comment_args",
                              f"「{arg}」不是認得的寫法。", ctx)
        if value is None or value == "" or value.startswith("="):
            return _acli_deny("acli_comment_args",
                              f"「{arg}」的值不明確。", ctx)
        (keys if kind == "key" else files).append(value)
    if any(_has_odd_chars(v) for v in keys + files):
        return _acli_deny("acli_comment_args",
                          "`--key` 或 `--body-file` 的值含不尋常的空白、控制"
                          "字元或彎引號。", ctx)
    if not keys:
        return _acli_deny("acli_comment_key",
                          "沒有 `--key`：一定要明確指定票號。", ctx)
    allowed = set(ctx.jira_comment_keys)
    for raw in keys:
        for key in (k.strip() for k in _unquote(raw).split(",")):
            if key not in allowed:
                return _acli_deny(
                    "acli_comment_key",
                    f"票號「{key or raw}」不在這筆調查的名單內"
                    f"（{'、'.join(ctx.jira_comment_keys)}）。", ctx)
    if len(files) != 1:
        return _acli_deny("acli_comment_file",
                          "要恰好一個 `--body-file`。", ctx)
    text = _normalize_token_path(files[0])
    if text is None:
        return _acli_deny(
            "acli_comment_file",
            f"草稿檔路徑「{files[0]}」含變數或 ~，無法確認位置。"
            "請改用明確的絕對路徑。", ctx)
    target = _resolve_from(text, st.base)
    if target is None:
        return _acli_deny(
            "acli_comment_file",
            f"草稿檔路徑「{files[0]}」無法解析（相對路徑需要已知的工作目錄）。"
            "請改用絕對路徑。", ctx)
    if (ctx.downloads_dir is None or not _in_downloads(target, ctx)
            or target == ctx.downloads_dir.resolve()):
        return _acli_deny(
            "acli_comment_file",
            f"草稿檔「{files[0]}」不在這一輪的附件目錄內"
            "（含 `..` 或符號連結跳出去的也算在外面）。", ctx)
    return ALLOW


def _check_acli(tokens: list[str], ctx: GuardContext,
                st: "_CmdState") -> Decision:
    """investigate 專用的 acli 守衛。其他 kind（ctx.investigate 為 False）不查。"""
    if not ctx.investigate:
        return ALLOW
    idx = next((i for i, t in enumerate(tokens) if _is_acli_token(t)), None)
    if idx is None:
        return ALLOW
    if idx != 0 or _head_of(tokens) != "acli":
        # 不是直接執行（前面有 env 前綴、`$(...)`、Start-Process 之類）：
        # 看不準它到底跑什麼，只要後面有一個 token 以 `jira` 這個字開頭就擋
        # （`docs/jira-notes.md` 這種路徑不算）
        if any((_unquote(t).lower().split() or [""])[0] == "jira"
               for t in tokens[idx + 1:]):
            return _acli_deny(
                "acli_indirect",
                "`acli` 要單獨、直接執行，不能藏在別的指令或替換語法裡。",
                ctx)
        return ALLOW
    args = [_unquote(t) for t in tokens[1:]]
    if not args or args[0] in _ACLI_HELP or args[0] == "--version":
        return ALLOW
    if args[0].lower() != "jira":
        return _acli_deny(
            "acli_other_tree",
            f"調查只能用 `acli jira workitem`（讀取與留言）；"
            f"`acli {args[0]}` 不開放。", ctx)
    if len(args) < 2 or args[1] in _ACLI_HELP:
        return ALLOW  # 只印說明
    if args[1].lower() == "auth":
        if len(args) >= 3 and args[2].lower() == "status":
            return ALLOW
        return _acli_deny("acli_other_tree",
                          "調查只能查 `acli jira auth status`，不能登入或登出。",
                          ctx)
    if args[1].lower() != "workitem":
        return _acli_deny(
            "acli_other_tree",
            f"調查只能用 `acli jira workitem`（讀取與留言）；"
            f"`acli jira {args[1]}` 不開放。", ctx)
    if len(args) < 3:
        return ALLOW
    sub = args[2].lower()
    if sub in _ACLI_HELP:
        return ALLOW
    if sub.startswith("-"):
        return _acli_deny("acli_args",
                          f"旗標「{args[2]}」放在子指令前面，守衛無法判斷。", ctx)
    if sub in _ACLI_READ_SUBS:
        return ALLOW
    if sub in _ACLI_READ_GROUPS:
        third = args[3].lower() if len(args) > 3 else ""
        if third in _ACLI_READ_GROUPS[sub] or third in _ACLI_HELP:
            return ALLOW
        return _acli_deny(
            "acli_write",
            f"調查是唯讀的：`acli jira workitem {sub} {third}`"
            "會寫入 Jira，不開放。", ctx)
    if sub == "comment":
        return _check_acli_comment(args[3:], ctx, st)
    return _acli_deny(
        "acli_write",
        f"調查是唯讀的：`acli jira workitem {sub}`（轉狀態、編輯、建立、"
        "刪除、指派⋯⋯）會寫入 Jira，不開放。要改票請把需求寫進卡，"
        "另外派工。", ctx)


def _check_segment(segment: str, ctx: GuardContext,
                   st: "_CmdState | None" = None,
                   tokens: list[str] | None = None) -> Decision:
    if st is None:
        st = _CmdState(base=shell_base(ctx))
    low = segment.lower()
    if tokens is None:
        tokens = tokenize(segment)
    if not tokens:
        return ALLOW
    for tok in tokens:
        if _is_unc(tok):
            # 先於一切：後面的規則會 resolve 路徑，UNC 的 resolve 會連網路
            return _deny("path_unc", UNC_REASON)
    head = _head_of(tokens)

    if "--no-verify" in low or "--no-gpg-sign" in low or "-n --amend" in low:
        return _deny("bypass_hooks",
                     "不能繞過 hooks 或 GPG 簽章。簽章失敗就把 staged 狀態"
                     "留著、在卡裡寫清楚卡在哪，由人類處理。")
    if _GIT_ENV_WRITE_RE.search(segment):
        # run 進程的憑證是被刻意清掉的；能把它裝回去就等於沒清
        return _deny("git_credential_env", CREDENTIAL_REASON)
    wrapped = _check_wrapper(head, tokens, ctx, st)
    if not wrapped.allowed:
        return wrapped
    acli = _check_acli(tokens, ctx, st)
    if not acli.allowed:
        return acli
    if head == "rm":
        flags = [t for t in tokens[1:] if t.startswith("-")]
        if any("r" in f.lower() or f.lower() == "--recursive" for f in flags):
            return _deny("rm_recursive",
                         "遞迴刪除不開放。要刪整個目錄請在卡裡列出路徑與理由，"
                         "由人類執行。")
    if head in ("remove-item", "ri", "rd", "rmdir", "del", "erase"):
        if any(t.lower().startswith(("-recurse", "-r", "/s"))
               for t in tokens[1:]):
            return _deny("rm_recursive",
                         "遞迴刪除不開放（Remove-Item -Recurse 也一樣）。"
                         "請在卡裡列出要刪的路徑與理由，由人類執行。")
    if head == "az":
        return _deny("cloud_cli",
                     "雲端 CLI（az）不開放——部署與資源變更不在這個系統的"
                     "範圍內。請把需要的變更寫進卡裡。")
    if head == "wrangler" and "deploy" in low:
        return _deny("cloud_cli",
                     "wrangler deploy 不開放：部署是人類的決定。"
                     "請把要部署的內容寫進卡裡。")
    if head == "npm" and "publish" in low:
        return _deny("npm_publish",
                     "npm publish 不開放。要發版請寫進卡裡由人類決定。")
    if head == "gh" and re.search(r"\bpr\b.*\bmerge\b", low):
        return _deny("gh_pr_merge",
                     "合併 PR 是人類的決定，不由 agent 執行。"
                     "把 PR 連結寫進卡裡即可。")
    if head == "git":
        return _check_git(tokens, ctx)
    if head in NETWORK_COMMANDS:
        return _check_network(tokens, segment, ctx)
    sensitive_dirs = _sensitive_dir_set()
    skills_idx: set[int] = set()
    for i in range(1, len(tokens)):
        tok = tokens[i]
        raw = _unquote(tok)
        core = raw
        is_out = False
        m_out = _REDIR_OUT_RE.match(raw)
        if m_out:
            core = m_out.group(1)
            if not core or re.fullmatch(r"\d+|-", core):
                continue  # 純運算子（目標在下一個 token）或 fd 複製（2>&1）
            is_out = True
        else:
            m_in = _REDIR_IN_RE.match(raw)
            m_inline = _REDIR_INLINE_RE.match(raw)
            if m_in:
                core = m_in.group(1)
                if not core:
                    continue
            elif m_inline:
                # `echo x>file`：重導向夾在 token 中間，目標是 `>` 之後那段
                core = m_inline.group(1)
                is_out = True
        if not is_out and _redirect_target(tokens, i):
            is_out = True
        # `--output=路徑`、`of=路徑` 這類 key=value 的值也是路徑
        cands = [core]
        kv = _KEY_VALUE_RE.match(core)
        if kv:
            cands.append(kv.group(1))
        short = _SHORT_ATTACHED_RE.match(core)
        if short:
            cands.append(short.group(1))  # `-o.claude/x`：短選項的附著值
        for cand in cands:
            name = _basename(cand)
            if _is_sensitive_name(name):
                return _deny("path_sensitive",
                             f"「{name}」屬於設定檔或金鑰，不能讀也不能寫。"
                             + USE_CONFIG_VIA_SCRIPT)
            if st.base_sensitive and not cand.startswith("-"):
                normalized = _normalize_token_path(cand)
                if (normalized is None
                        or not Path(normalized).is_absolute()):
                    return _deny("cwd_in_sensitive",
                                 "目前的工作目錄在 .claude／.ssh／.gnupg 這類目錄裡，"
                                 "相對路徑不開放。請改用絕對路徑。")
            hit = (_path_parts(cand) & sensitive_dirs) | _resolved_sensitive(
                cand, ctx, st.base)
            if not hit:
                continue
            # `.claude/skills/` 的唯讀引用：只有 `.claude` 這一個敏感目錄、不是
            # 重導向的目標、該則指令沒有追不準的 cd，且路徑正規化後確實落在
            # 允許根目錄的 skills 底下。通過這些之後還要過白名單（見下）
            if (hit == {".claude"} and st.skills_ok and not is_out
                    and skills_read_allowed(cand, ctx, base=st.base)):
                skills_idx.add(i)
                continue
            return _deny("path_sensitive_dir",
                         _sensitive_dir_reason(hit, action="動"))
    if skills_idx:
        reason = _skills_use_denied(head, tokens, skills_idx)
        if reason:
            return _deny("skills_not_readonly",
                         reason + SKILLS_READ_NOTE)
        decision = (_check_jira_attach(tokens, ctx, st)
                    if head in PYTHON_HEADS else ALLOW)
        if not decision.allowed:
            return decision
        st.skills_used = True
    return ALLOW


# 寫入型工具的參數名。NotebookEdit 用的是 notebook_path
WRITE_TOOLS = {"Write": "file_path", "Edit": "file_path",
               "MultiEdit": "file_path", "NotebookEdit": "notebook_path"}
# 讀取型工具要看的欄位。**不限 cwd，但敏感路徑一樣擋**
READ_TOOLS = {"Read": ("file_path",), "Glob": ("path", "pattern"),
              "Grep": ("path", "glob")}
COMMAND_TOOLS = {"Bash", "PowerShell"}
# hook 的 matcher 字串。**兩端要一致**，寫在這裡讓 settings 產生器直接引用
TOOL_MATCHER = ("Bash|PowerShell|Write|Edit|MultiEdit|NotebookEdit|"
                "Read|Glob|Grep")


def check_tool(tool_name: str, tool_input: dict,
               ctx: GuardContext) -> Decision:
    """一次工具呼叫的總判斷。不認得的工具一律放行（matcher 已經先篩過）。"""
    if (tool_name in COMMAND_TOOLS or tool_name in WRITE_TOOLS
            or tool_name in READ_TOOLS) and not isinstance(tool_input, dict):
        return _deny("bad_tool_input",
                     "這次工具呼叫的參數格式不正確（tool_input 不是物件），"
                     "守衛無法檢查，這一輪不放行。請重新送出一次。")
    if tool_name in COMMAND_TOOLS:
        return check_command(str(tool_input.get("command") or ""), ctx)
    field_name = WRITE_TOOLS.get(tool_name)
    if field_name:
        return check_path(str(tool_input.get(field_name) or ""), ctx)
    read_fields = READ_TOOLS.get(tool_name)
    if read_fields:
        if tool_name in ("Grep", "Glob") and base_in_sensitive(ctx):
            # 沒給 path 時預設就是事件 cwd（在敏感目錄裡）
            path_given = str(tool_input.get("path") or "").strip()
            pattern_abs = (tool_name == "Glob" and not _is_relative_text(
                str(tool_input.get("pattern") or "")))
            if not path_given and not pattern_abs:
                return _deny("read_cwd_in_sensitive", CWD_IN_SENSITIVE_REASON)
        path_abs = bool(str(tool_input.get("path") or "").strip()) and (
            not _is_relative_text(str(tool_input.get("path") or "")))
        for name in read_fields:
            # Grep 的 glob、Glob 的 pattern 是相對於 path 的過濾；path 是
            # 絕對路徑時它們不依賴事件 cwd
            decision = check_read_path(
                str(tool_input.get(name) or ""), ctx,
                skip_relative=((tool_name == "Grep" and name == "glob")
                               or (tool_name == "Glob" and name == "pattern"
                                   and path_abs)))
            if not decision.allowed:
                return decision
    return ALLOW
