"""一筆 run 的執行（REMOTE-OPS-PLAN §5.2～§5.6）。

這個模組決定「一筆單怎麼變成一個子進程，以及它結束時算成功還是失敗」。
幾條不變式，每一條都對應一個安靜的失敗：

- **成敗看 exit code 與 ``is_error``，不是只看 ``subtype``**（實測 2.1.273：
  未登入時 ``subtype`` 照樣是 ``success``）。
- **同一個 repo 同時只允許一個寫入型 run**（investigate 不算）：兩個 agent 動
  同一份工作樹會互相覆蓋，遠端無人看著時代價更高。
- **工作樹守衛**：run 前後各拍一張 `git status --porcelain` + HEAD，差異寫進
  result。不自動 stash、不自動還原——那會把人類唯一能看到的線索抹掉。
- **push 不經模型**：push 沒有需要判斷的事，經模型只是多一個出錯的地方。
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import re
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass, field, replace
from datetime import datetime
from pathlib import Path
from typing import Awaitable, Callable

from . import gitops, prompts
# 🚨 命名對照（跨界）：這個檔案裡的 `project` 一律是 **Hub 的 project key**
# ＝本機的**工作區**（`WorkspaceConfig`），`repo` 是工作區底下的一個 git
# **專案**（`ProjectConfig`）。Hub／DB／bridge 的欄位名沒有跟著換
from .config import (SOFT_STOP_FLAG_NAME, SOFT_STOP_TIMEOUT_FLAG_NAME,
                     ProjectConfig, RunnerConfig, WorkspaceConfig,
                     apply_oauth_token, render_template)
from .guard import JIRA_ATTACH_SCRIPT_PARTS, TOOL_MATCHER, GuardContext
from .hub import HubError
from .procs import new_session_kwargs, no_window_kwargs
from .stream import StreamWatcher

log = logging.getLogger(__name__)

HOOKS_DIR = Path(__file__).resolve().parent / "hooks"
# PreToolUse／PreCompact hook 的逾時（秒）。見 `_write_run_files` 的說明
HOOK_TIMEOUT_SECONDS = 60
# 永遠 exit 1 的 askpass：git 問不到密碼就直接失敗，不會停在那裡等人
ASKPASS_SCRIPT = HOOKS_DIR / ("askpass-deny.cmd" if os.name == "nt"
                              else "askpass-deny.sh")
# push run 用的憑證 helper（艾斯維爾裁決 09/16：推送憑證隔離）。
# 一般 run 的環境把 helper 清單清空，只有 push run 明確把它加回來。
# 這個常數是 **Windows 的預設值**；實際用哪個由
# `RunnerConfig.push_credential_helper_name` 依平台與設定檔決定
PUSH_CREDENTIAL_HELPER = "manager"
# run 進程一律是 claude 執行器；bridge 沒拿到這個鍵會落回 other
AGENT_KIND = "claude"
# 回報的重試（審查 09/16）。三次嘗試、兩段退避；還是送不出去就落地
REPORT_ATTEMPTS = 3
REPORT_BACKOFF_SECONDS = (2, 5)
REPORT_FAILED_NAME = "report_failed.json"
# run 目錄底下放 chatroom 附件的資料夾。**不落在 repo 裡**：實測附件會掉進
# cwd 的 `.chatroom/downloads/`，把人類的工作樹弄髒，而那些檔案跟這次改動
# 一點關係也沒有。跟著 run 目錄留著，事後還查得到
DOWNLOADS_DIR_NAME = "downloads"
# 子 claude 進程的 CLAUDE_CODE_* 旗標（`_child_env` 蓋上）
CHILD_CLAUDE_ENV = {
    "CLAUDE_CODE_DISABLE_ADAPTIVE_THINKING": "1",
    "CLAUDE_CODE_SUBAGENT_MODEL": "opus",
    "CLAUDE_CODE_ATTRIBUTION_HEADER": "0",
    "CLAUDE_CODE_SIMPLE_SYSTEM_PROMPT": "1",
}
# stream-json 的單行上限。asyncio 的 StreamReader 預設只有 64 KiB，而一行
# `tool_result` 只要含一張圖的 base64 就會超過——實測 2026-09-17：模型 Read
# 了一張 141 KB 的 PNG，`readline()` 丟 `ValueError: Separator is not found,
# and chunk exceed the limit`，pump 整個炸掉、執行任務跟著死，claude 進程沒了
# 而 Hub 上那筆 run 永遠停在 running。放大到 64 MiB：一行事件再大也是記憶體
# 裡的一份字串，比「一筆 run 從此無人收屍」便宜太多
STREAM_LINE_LIMIT = 64 * 1024 * 1024
# 子 claude 撞到登入失效時 run 與執行器共用的 reason。執行器標 limited 時
# 也用這個字串當 `limit_reason`（App 依它顯示）
LOGIN_EXPIRED_REASON = "login_expired"
# 會寫檔的 kind。investigate 只讀，不必排隊等 repo 鎖
WRITE_KINDS = {"ticket", "stage", "push", "release", "release_fix"}
# 重新上板時另外派的審查＋修復 agent（Hub 的 run kind）。走一般 agent 派工
# （contract.md ＋ prompts/release_fix.md），但 cwd 是 runner 建的暫存 worktree，
# 守衛只對它放寬「push 到穩定分支／建 tag／merge」（見 guard.release_push）
RELEASE_FIX_KIND = "release_fix"
# 上板時 merge 撞衝突、或本機分支與 origin 分岔要併回去時派的解衝突 agent。
# 同樣**不是 Hub 的 run kind**。它要改檔，所以給編輯工具（`allowed_tools`），
# 但不進 WRITE_KINDS：那一組決定 repo 鎖與並行附註，只看 Hub 的 run["kind"]
RELEASE_CONFLICT_KIND = "release_conflict"
# 解衝突 agent 的系統提示。**不用 contract.md**：那份第一步叫 agent 進房讀卡，
# 而這一支沒有房、沒有卡，進不了房的規則還會叫它什麼都不做
RELEASE_CONFLICT_CONTRACT = (
    "你是一次性的上板解衝突執行者。只做 prompt 裡寫的三件事：解衝突、完成"
    "簽章 commit、跑便宜的檢查。不 push、不切換或建立分支、不 reset、不用 "
    "--no-verify 或 --no-gpg-sign；被 PreToolUse 擋下時不要找替代指令繞過，"
    "把卡住的地方寫在最後的輸出裡然後結束。")
# 挑選上版（spec.mode == "pick"）撞 cherry-pick 衝突時的解衝突 agent。與上面
# 同一個 kind（工具白名單、守衛都看這個），只是 prompt 與系統提示不同：
# **agent 只解檔與 `git add`**，`cherry-pick --continue` 由執行器自己下
RELEASE_PICK_CONFLICT_TEMPLATE = "release_conflict_pick"
RELEASE_PICK_CONFLICT_CONTRACT = (
    "你是一次性的上板解衝突執行者，現在停在一次 cherry-pick 的衝突裡。只做 "
    "prompt 裡寫的兩件事：解衝突並逐檔 `git add`、跑便宜的檢查。不 commit、"
    "不 `cherry-pick --continue`／`--abort`／`--skip`、不 push、不切換或建立"
    "分支、不 reset、不用 --no-verify 或 --no-gpg-sign；被 PreToolUse 擋下時"
    "不要找替代指令繞過，把卡住的地方寫在最後的輸出裡然後結束。")
# 挑選模式的 spec.mode 值；缺鍵／空字串是舊的整支合併模式
RELEASE_MODE_PICK = "pick"
# 完整 sha（sha1 或 sha256）。進 git argv 之前一律先過這條
_PICK_SHA_RE = re.compile(r"^(?:[0-9a-f]{40}|[0-9a-f]{64})$")
# push 被拒（origin 前進了）時最多推幾次：每次被拒就 fetch、合併 origin 再推
PUSH_ATTEMPTS = 3
# run 物件的 `single_writer`：房間要不要守「同一個 repo 同時只有一個寫入型
# run」。**缺鍵一律當 True**（現行行為）——這個欄位由 Hub 從房間帶出來，
# 舊的 Hub 與舊的 run 都不會有它，預設放寬等於默默取消一條安全規則
SINGLE_WRITER_KEY = "single_writer"
# 關掉時給人看的那一句。log 與第一次 running 回報的附註共用同一份文字，
# 面板上看到的與 log 裡寫的才是同一件事
PARALLEL_WRITE_NOTE = "房間已關閉單一寫入者限制，與其他 run 並行。"


def single_writer(run: dict) -> bool:
    """這筆 run 要不要守 repo 的單一寫入者鎖。缺鍵 ＝ 要（現行行為）。"""
    return run.get(SINGLE_WRITER_KEY, True) is not False
# 🚨 進房是 run 的**前置條件**（艾斯維爾裁決 09/19）。實測 run 401a66ab：
# `system/init` 的 mcp_servers 裡 chatroom 是 `pending`（bridge 起得比 Claude
# Code 的 MCP 連線逾時慢），整份 stream 零筆 chatroom 工具呼叫——agent 自己
# 判斷「稍後重試」，然後改走別的工具盲做一整輪：沒有 join、沒讀卡、收尾也沒
# 寫卡。連不上就沒有素材可做，所以直接殺掉重起，重試耗盡就報 failed
REQUIRED_MCP_SERVER = "chatroom"
MCP_UNAVAILABLE_REASON = "chatroom_mcp_unavailable"
# 重試前探一次 bridge 能不能 import（啟動競速的第一個嫌疑是它起不來）
BRIDGE_PROBE_TIMEOUT_SECONDS = 60

# `--allowedTools` 的預授權清單。
#
# 🚨 實測（run 9ee0fd48 的 stream.jsonl）：只給 `--permission-mode auto` **不夠**。
# agent 呼叫 `mcp__chatroom__chatroom_join` 時 CLI 回
# 「Claude requested permissions to use mcp__chatroom__chatroom_join, but you
# haven't granted it yet.」——`auto` 不會自動放行 MCP 工具，而 headless 這邊
# 沒有人能按那個「允許」，整筆 run 就以「沒有權限」收工。
#
# 這裡放行的只是「不要停在權限提示」。真正的硬限制仍然在 PreToolUse hook
# （見 guard.py）：hook 先於權限判定跑，被 deny 的指令不會因為列在這裡就通過。
BASE_ALLOWED_TOOLS = (
    "ToolSearch", "Read", "Glob", "Grep", "Bash", "PowerShell",
    "mcp__chatroom__*",
)
# 只有會寫東西的 kind 才給編輯工具；`investigate` 是唯讀的
WRITE_ALLOWED_TOOLS = ("Edit", "Write", "MultiEdit", "NotebookEdit")

# Jira 的 `acli` 精確前綴放行。🚨 auto mode 進入時會**丟棄**寬鬆的 allow 規則
#（裸名 `Bash`／`PowerShell` 等同 `(*)`，docs/en/permission-modes：「broad allow
# rules that grant arbitrary code execution are dropped」），丟掉之後所有 shell
# 指令都交給分類器，`acli ... comment create` 會被當成「對外部系統寫入」擋下。
# 窄規則則保留，而且「resolved before the classifier runs」——所以要明列到
# 子指令為止。只放契約（prompts/contract.md）點名的那幾條，其他對外寫入不放寬。
# 規則只比對指令文字：必須單獨執行，接 pipe／`&&` 會比對不到（見契約）
ACLI_READ_RULES = ("acli jira workitem view:*", "acli jira auth status:*")
ACLI_WRITE_RULES = ("acli jira workitem comment create:*",
                    "acli jira workitem transition:*")
# investigate 在票號名單非空時多放這一條（只有留言，沒有 transition）。
# 前綴規則本身擋不住 `--jql`／`--body` 這些旗標，真正的限制在
# `guard._check_acli`（票號名單、草稿檔位置、旗標）。investigate **不是**
# WRITE_KINDS：它不拿編輯工具、repo 鎖、附件上傳
ACLI_COMMENT_RULES = ("acli jira workitem comment create:*",)

# 票號：專案鍵（大寫字母開頭）-數字。前後不能黏著英數字，「fooBAR-1」
# 與「ABC-1x」都不算；小寫的 `abc-12` 不收
JIRA_KEY_RE = re.compile(
    r"(?<![A-Za-z0-9])[A-Z][A-Z0-9]+-[0-9]+(?![A-Za-z0-9])")
# 名單上限：超過的只取前面 10 個
JIRA_KEY_LIMIT = 10
INVESTIGATE_KIND = "investigate"


def extract_jira_keys(*texts: str) -> list[str]:
    """從卡標題與簡述抽票號：去重、保序、最多 JIRA_KEY_LIMIT 個。

    🚨 這是純字樣比對，`UTF-8`、`SHA-256`、`ISO-8601` 也會被收進來；不另做
    排除表，prompt 會提醒 agent 只對確認是調查對象的票留言。
    """
    seen: list[str] = []
    for text in texts:
        for key in JIRA_KEY_RE.findall(text or ""):
            if key not in seen:
                seen.append(key)
    return seen[:JIRA_KEY_LIMIT]


ACLI_AUTH_TIMEOUT_SECONDS = 15.0
_ACLI_AUTH_TYPE_RE = re.compile(r"authentication\s+type\s*[:=]\s*(\S+)",
                                re.IGNORECASE)
ACLI_AUTH_EXPECTED = "api_token"


async def acli_auth_warning(env: dict[str, str] | None = None,
                            timeout: float = ACLI_AUTH_TIMEOUT_SECONDS) -> str:
    """`acli jira auth status` 的登入方式不是 api_token 時回一句告警，否則回空。

    只告警、不擋開跑：acli 不存在、逾時、叫不起來都只記 log 回空字串
    （沒裝 acli 的機器不該每筆 run 都被吵）；叫得動但輸出看不出登入方式
    （多半是沒登入）才回告警。
    """
    try:
        proc = await asyncio.create_subprocess_exec(
            "acli", "jira", "auth", "status",
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
            env=env, **no_window_kwargs())
    except (OSError, ValueError) as exc:
        log.info("acli jira auth status 叫不起來：%s", exc)
        return ""
    try:
        out, _ = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except asyncio.TimeoutError:
        with contextlib.suppress(ProcessLookupError, OSError):
            proc.kill()
        log.warning("acli jira auth status 逾時（%s 秒），略過檢查", timeout)
        return ""
    text = out.decode("utf-8", "replace")
    match = _ACLI_AUTH_TYPE_RE.search(text)
    if match is None:
        log.warning("acli 登入狀態看不出登入方式（退出碼 %s）：%s",
                    proc.returncode, text.strip()[:200])
        return ("acli 登入狀態無法確認（可能沒登入），"
                "Jira 操作可能失敗；應以 API token 登入。")
    kind = match.group(1).strip().lower()
    if kind != ACLI_AUTH_EXPECTED:
        log.warning("acli 的登入方式是 %s，不是 %s", kind, ACLI_AUTH_EXPECTED)
        return (f"acli 的登入方式是 {kind}，不是 {ACLI_AUTH_EXPECTED}；"
                "Jira 操作可能中途失效，請改以 API token 登入。")
    return ""


def acli_allow_rules(write: bool, comment: bool = False) -> list[str]:
    """Bash 與 PowerShell 各一份（Windows 上模型常選 PowerShell）。

    ``comment``＝只開留言（investigate 有票號名單時）；``write`` 已含留言，
    兩者同時給也不會重複。
    """
    names = ACLI_READ_RULES + (
        ACLI_WRITE_RULES if write
        else ACLI_COMMENT_RULES if comment else ())
    return [f"{tool}({rule})" for rule in names
            for tool in ("Bash", "PowerShell")]


# Jira 附件腳本（`jira-ticket-workflow` skill）的精確前綴放行。
# 讀取（list／download）所有派工都放行；寫入正式 Jira 的 upload 只給
# WRITE_KINDS。規則裡的腳本路徑是**允許根解析後的絕對路徑（正斜線）**：
# PreToolUse hook 會把相對或反斜線寫法改寫成這個形式（見
# guard.canonical_jira_attach_command），這裡才比對得到。其他子指令、其他
# 路徑都不在清單裡，會回到 auto mode 分類器。`--out`／upload 檔案的位置由
# 守衛（guard._check_jira_attach）限制在寫入範圍內
JIRA_ATTACH_SCRIPT_REL = "/".join(JIRA_ATTACH_SCRIPT_PARTS)
JIRA_ATTACH_READ_SUBS = ("list", "download")
JIRA_ATTACH_WRITE_SUBS = ("upload",)
JIRA_ATTACH_PYTHON_HEADS = ("python", "python3", "py")


def jira_attachment_rules(roots: list[Path] | None, write: bool) -> list[str]:
    """每個存在該腳本的允許根 × python 頭 × 子指令 × Bash／PowerShell。"""
    subs = JIRA_ATTACH_READ_SUBS + (JIRA_ATTACH_WRITE_SUBS if write else ())
    seen: list[str] = []
    for root in roots or []:
        try:
            script = Path(root).resolve().joinpath(*JIRA_ATTACH_SCRIPT_PARTS)
        except OSError:  # pragma: no cover
            continue
        if not script.is_file() or script.as_posix() in seen:
            continue
        seen.append(script.as_posix())
    return [f"{tool}({head} {path} {sub}:*)"
            for path in seen for head in JIRA_ATTACH_PYTHON_HEADS
            for sub in subs for tool in ("Bash", "PowerShell")]


def draft_write_rules(draft_dir: Path) -> list[str]:
    """investigate 寫留言草稿用的窄檔案放行：只含這一筆 run 的 downloads 目錄。

    語法對過文件、未對真 CLI 實跑：依 Claude Code 權限文件，Edit 規則吃
    gitignore 風格路徑，`//` 開頭是檔案系統絕對路徑，Windows 的
    `C:\\Users\\x` 正規化成 `/c/Users/x`（所以寫 `//c/Users/x/**`）。
    Edit 規則涵蓋所有內建改檔工具；帶路徑的 Write 規則不會匹配，所以不列。放行只決定「不必問
    分類器」；寫到 repo 或 run 目錄其他地方沒有任何放行，guard.check_path
    也仍然會擋。
    """
    posix = Path(draft_dir).resolve().as_posix()
    drive = re.match(r"^([A-Za-z]):/(.*)$", posix)
    path = (f"/{drive.group(1).lower()}/{drive.group(2)}" if drive else posix)
    scope = f"/{path}/**"
    return [f"Edit({scope})"]


# investigate 的 acli 寫入前綴：放進 deny 當第二道。前綴彼此不重疊——
# `workitem create` 與 `workitem comment create` 不同前綴，deny 蓋不到
# 留言的 allow 規則（有測試釘住）
ACLI_INVESTIGATE_DENY_RULES = tuple(
    f"acli jira workitem {sub}:*"
    for sub in ("transition", "edit", "create", "delete", "assign",
                "comment update", "comment delete"))


def allowed_tools(kind: str, extra: list[str] | None = None,
                  skills: list[str] | None = None,
                  mcp_servers: list[str] | None = None,
                  jira_roots: list[Path] | None = None,
                  jira_comment_keys: list[str] | None = None,
                  jira_draft_dir: Path | None = None) -> list[str]:
    """這筆 run 要預先授權哪些工具。順序穩定，方便測試與 log 比對。

    ``skills`` 是這一輪要授權的 skill 名：工作區的 `primary_skill`（不分
    kind）加上這種 kind 必須遵守的那些（見 `WorkspaceConfig.all_skills_for`）。
    headless 下 skill 一樣要預授權（`Skill(<name>)`），不然模型一叫它就停在
    一個沒有人能按的權限提示。

    ``mcp_servers`` 是 App 那顆「允許派工使用的 MCP」勾選清單
    （``RunnerConfig.allowed_mcp_servers``）。🚨 **只讓伺服器不被 deny
    （`blocked_mcp_servers`）不夠**：`--permission-mode auto` 不會自動放行
    MCP 工具（見 `BASE_ALLOWED_TOOLS` 上面那段實測），沒被列進這裡的伺服器，
    它的工具一樣會停在權限提示——這正是 chatroom 以外的勾選伺服器（fff、
    lore-vault）明明沒被擋、呼叫卻還是「沒有授權」的原因。``chatroom`` 已經
    在 `BASE_ALLOWED_TOOLS` 裡，重複加入會被下面的去重擋掉，無害。
    """
    tools = list(BASE_ALLOWED_TOOLS)
    if kind in WRITE_KINDS or kind == RELEASE_CONFLICT_KIND:
        tools += list(WRITE_ALLOWED_TOOLS)
    tools += acli_allow_rules(
        kind in WRITE_KINDS,
        comment=kind == INVESTIGATE_KIND and bool(jira_comment_keys))
    tools += jira_attachment_rules(jira_roots, kind in WRITE_KINDS)
    if (kind == INVESTIGATE_KIND and jira_comment_keys
            and jira_draft_dir is not None):
        tools += draft_write_rules(jira_draft_dir)
    for name in skills or []:
        entry = f"Skill({name})"
        if name and entry not in tools:
            tools.append(entry)
    for name in mcp_servers or []:
        entry = f"mcp__{server_slug(name)}__*"
        if name and entry not in tools:
            tools.append(entry)
    for name in extra or []:
        if name and name not in tools:
            tools.append(name)
    return tools


# ---------- claude.ai 連接器的封鎖（預設拒絕）----------
#
# 問題：執行器用自己的 `CLAUDE_CONFIG_DIR` 起 claude，但**帳號層級的
# claude.ai 連接器是跟著登入進來的**，不在 `--mcp-config` 裡。實測
# 2026-09-17，在執行器的設定目錄下 `claude mcp list` 列出 Claude Docs、
# Microsoft 365、Adobe、Hugging Face、Postman、Google Calendar、Gmail、
# Canva、Notion、Cloudflare、Atlassian Rovo、Google Drive 共 12 個。
# 一筆 run 只該碰 chatroom（加設定檔明列的例外），其他都是多出來的攻擊面。
#
# 查證（code.claude.com/docs，2026-09-17）：
#
# - `--strict-mcp-config`「只用 --mcp-config 的伺服器」**擋不到連接器**。
#   docs/en/mcp：連接器是 Claude Code 自己去 claude.ai 抓的，不經
#   `--mcp-config`，所以這面旗子對它們沒有作用。
# - `disableClaudeAiConnectors: true`（docs/en/mcp#disable-claude-ai-connectors，
#   等價環境變數 `ENABLE_CLAUDEAI_MCP_SERVERS=false`）是全有全無——會連
#   設定檔想留的 Atlassian 一起關掉，所以這裡不用它。
# - **`deniedMcpServers` 才是真正有效的那一條**（docs/en/managed-mcp
#   #policy-based-control-with-allowlists-and-denylists）：「Denylists merge
#   from every scope regardless.」——不限管理者設定，`--settings` 這個 scope
#   也吃。條目是 `{"serverUrl": ...}`（可帶 `*`）或 `{"serverName": ...}`
#   （deny 清單的 serverName 接受任意字串，連接器的顯示名就是
#   「claude.ai Gmail」這種）。被擋的伺服器**根本不會載入**，不只是工具被藏。
#   實測 2026-09-17：在 `--settings` 放 Gmail 的 serverUrl 與 Canva 的
#   serverName，同一個設定目錄下 `claude mcp list` 那兩行就消失了。
#   文件也提醒 serverName 會隨改名失效，所以有 URL 時優先用 serverUrl。
# - 工具層的 deny 是第二道：`--disallowedTools` 與 settings 的
#   `permissions.deny` 共用同一套規則語法（docs/en/permissions）。
#   `mcp__<server>` 與 `mcp__<server>__*` 都匹配該伺服器的全部工具；deny
#   規則的 tool-name 位置吃 glob（`mcp__*` ＝所有 MCP 工具），被 bare-name
#   或 glob deny 命中的工具會**從 context 移除**。注意 allow 規則的 server
#   段不能有 glob，所以不能靠 `mcp__claude_ai_*` 之類反向放行。
# - 連接器的工具名是 `mcp__claude_ai_<server>__<tool>`
#   （docs/en/permissions），server 段就是顯示名把非 [A-Za-z0-9_] 換成 `_`。
#
# 這份是**保底名單**；啟動自檢會跑一次 `claude mcp list` 把實際看到的合併
# 進來（見 loop.selfcheck），所以之後新長出來的連接器也會被擋。
#
# 🔴 **不只連接器**：自檢探到的**本機 stdio 伺服器**（執行器設定目錄的
# `.claude.json` 裡註冊的那些）也一起收進來。沒有 `--strict-mcp-config`，
# 那些伺服器照樣會載入；只擋連接器的話，「允許清單」對它們等於沒有規則，
# 而畫面上勾了什麼都不會改變 run 看得到的工具。chatroom 本來就在允許
# 清單裡（`DEFAULT_ALLOWED_MCP_SERVERS`），所以它不會被自己擋掉。
KNOWN_CLAUDE_AI_SERVERS: tuple[tuple[str, str], ...] = (
    ("claude.ai Adobe for creativity", "https://adobe-creativity.adobe.io/mcp"),
    ("claude.ai Atlassian Rovo", "https://mcp.atlassian.com/v1/mcp"),
    ("claude.ai Canva", "https://mcp.canva.com/mcp"),
    ("claude.ai Claude Docs", "https://api.anthropic.com/v1/pages/mcp"),
    ("claude.ai Cloudflare Developer Platform",
     "https://bindings.mcp.cloudflare.com/mcp"),
    ("claude.ai Gmail", "https://gmailmcp.googleapis.com/mcp/v1"),
    ("claude.ai Google Calendar", "https://calendarmcp.googleapis.com/mcp/v1"),
    ("claude.ai Google Drive", "https://drivemcp.googleapis.com/mcp/v1"),
    ("claude.ai Hugging Face", "https://huggingface.co/mcp"),
    ("claude.ai Microsoft 365", "https://microsoft365.mcp.claude.com/mcp"),
    ("claude.ai Notion", "https://mcp.notion.com/mcp"),
    ("claude.ai Postman", "https://mcp.postman.com/minimal"),
)

# 自檢在執行器設定目錄下跑 `claude mcp list` 的上限。連不上的連接器一個要
# 等 30 秒健康檢查，12 個排下來可能很久；逾時只當「這次沒探到」，不算失敗
MCP_LIST_TIMEOUT_SECONDS = 90

# `claude mcp list` 的一行：`<name>: <url or command> - <狀態>`。
# 🔴 target 不能用 `\S+`：本機 stdio 伺服器的那一段是**帶參數的命令**
#（`C:/python.exe -m chatroom_mcp`），`\S+` 只吃到執行檔就對不上後面的
# ` - `，整行會被當成沒有伺服器而靜默跳過。改成非貪婪吃到狀態符號為止
_MCP_LIST_RE = re.compile(r"^(?P<name>\S.*?): (?P<target>.+?) - [✔!✘]")
# 🚨 `-` 不能被取代：本機 stdio 伺服器的名字就是工具名裡的那一段，原樣帶著
# 連字號（實測 `mcp__lore-vault__ask`）。只有連接器那種帶空格／句點的顯示名
# 才需要正規化。這條正規式之前把 `-` 也換成 `_`，`lore-vault` 會被算成
# `lore_vault`——`allowed_tools()` 用它組出來的 `mcp__lore_vault__*` 對不上
# 實際的 `mcp__lore-vault__*`，勾選的伺服器因此卡在權限提示（而不是被擋）
_NON_TOOL_CHAR_RE = re.compile(r"[^A-Za-z0-9_-]")
# 自檢探到的 MCP 伺服器（顯示名 → URL；本機 stdio 伺服器的 URL 是空字串）。
# 保底名單之外多出來的那些
_discovered_servers: dict[str, str] = {}


def server_slug(name: str) -> str:
    """伺服器顯示名 → 工具名裡的 server 段。

    `claude.ai Gmail` → `claude_ai_Gmail`，工具是
    `mcp__claude_ai_Gmail__send_message`。
    """
    return _NON_TOOL_CHAR_RE.sub("_", name)


def parse_mcp_list(text: str) -> list[tuple[str, str]]:
    """從 `claude mcp list` 的輸出撈出每一台 MCP 伺服器的（顯示名, URL）。

    claude.ai 連接器與本機 stdio 伺服器**都要撈**：允許清單是預設拒絕，
    沒被撈到的伺服器就沒有規則管得到它。stdio 那種沒有 URL，回空字串
    （deny 時改用 `serverName`）。
    三種狀態行（✔ 已連線 / ! 需要認證 / ✘ 連不上）都要認得：連不上的那行
    後面還跟著一句帶引號的錯誤訊息，不能讓它把名字吃掉。
    """
    found: list[tuple[str, str]] = []
    for line in text.splitlines():
        m = _MCP_LIST_RE.match(line.strip())
        if not m:
            continue
        name = m.group("name")
        target = m.group("target")
        found.append((name, target if target.startswith("http") else ""))
    return found


def remember_mcp_servers(servers: list[tuple[str, str]]) -> None:
    """把自檢探到的伺服器併進名單（保底名單之外的新面孔也會被擋）。"""
    for name, url in servers:
        if name:
            _discovered_servers[name] = url


def known_mcp_servers() -> list[tuple[str, str]]:
    """保底名單 ＋ 自檢探到的 ＋ 全域 `.claude.json` 的。依顯示名排序，
    參數順序才穩定、好比對。

    全域那些也要收進來：允許清單是預設拒絕，名單裡沒有的伺服器就沒有規則
    管得到它。它們沒有 URL，deny 時用 `serverName`。
    """
    merged = {name: url for name, url in KNOWN_CLAUDE_AI_SERVERS}
    for name in global_mcp_servers():
        merged.setdefault(name, "")
    for name, url in _discovered_servers.items():
        if url or name not in merged:
            merged[name] = url
    return sorted(merged.items())


# 🔴 使用者全域 `~/.claude.json` 的 `mcpServers`（fff、mempal、open-notebook
# 這種自訂的本機 stdio 伺服器）。執行器用自己的 `CLAUDE_CONFIG_DIR` 起
# claude，所以那個設定目錄下的 `claude mcp list` **問不到它們**——只有
# 人類自己的設定檔裡有定義。允許清單勾了這種伺服器時，光放行沒有用，
# 要把定義**原樣複製**進 run 的 mcp.json，claude 才載得到。
_GLOBAL_CONFIG_NAME = ".claude.json"
# 允許清單點名、卻哪裡都找不到定義的名字。同一個進程只念一次
_warned_unknown_allowed: set[str] = set()


def global_config_path() -> Path:
    """使用者全域 `.claude.json` 的位置。

    `CLAUDE_CONFIG_DIR` 有設而且那裡真的有檔案就用它（人類把設定搬走的
    情況），否則回 `~/.claude.json`（Windows 是 `%USERPROFILE%`）。
    """
    env = (os.environ.get("CLAUDE_CONFIG_DIR") or "").strip()
    if env:
        candidate = Path(env).expanduser() / _GLOBAL_CONFIG_NAME
        if candidate.is_file():
            return candidate
    return Path.home() / _GLOBAL_CONFIG_NAME


def global_mcp_servers() -> dict[str, dict]:
    """全域設定檔裡的 `mcpServers`（顯示名 → 原樣定義）。

    檔案不在、讀不動或壞掉都只記 warning 回空字典——這不該擋住一筆 run。
    定義裡的 `env` 原樣帶，不做任何展開（那是人類自己寫的值）。
    """
    path = global_config_path()
    try:
        raw = json.loads(path.read_text("utf-8"))
    except FileNotFoundError:
        log.warning("全域 %s 不存在，允許清單裡的自訂 MCP 伺服器帶不進 run",
                    path)
        return {}
    except (OSError, ValueError) as exc:
        log.warning("全域 %s 讀不了或格式壞掉（%s），這次略過", path, exc)
        return {}
    servers = raw.get("mcpServers")
    if not isinstance(servers, dict):
        return {}
    return {str(name): dict(spec) for name, spec in servers.items()
            if isinstance(spec, dict)}


def allowed_server_slugs(allowed: list[str] | None,
                         extra_tools: list[str] | None = None) -> set[str]:
    """這筆 run 允許哪些 MCP 伺服器（用工具名裡的 server 段表示）。

    `extra_allowed_tools` 裡的 `mcp__<server>__*` 也算數——不然設定檔放行了
    Atlassian 的工具，這裡又把整台伺服器擋掉，只會湊出一個死局。
    """
    slugs = {server_slug(x) for x in (allowed or []) if x}
    for tool in extra_tools or []:
        if not tool.startswith("mcp__"):
            continue
        rest = tool[len("mcp__"):]
        slugs.add(rest.split("__", 1)[0])
    return {s for s in slugs if s}


def blocked_mcp_servers(
        allowed: list[str] | None,
        extra_tools: list[str] | None = None) -> list[tuple[str, str]]:
    """要擋掉的伺服器。**預設拒絕**：不在允許清單裡的一律進 deny。"""
    ok = allowed_server_slugs(allowed, extra_tools)
    return [(name, url) for name, url in known_mcp_servers()
            if server_slug(name) not in ok]


def disallowed_tools(allowed: list[str] | None,
                     extra_tools: list[str] | None = None) -> list[str]:
    """`--disallowedTools` 與 `permissions.deny` 共用的那份清單。"""
    return [f"mcp__{server_slug(name)}__*"
            for name, _ in blocked_mcp_servers(allowed, extra_tools)]


# investigate 一律拒絕的 Atlassian／Rovo MCP 寫入工具（不論有沒有票號）。
# MCP 工具不經 PreToolUse hook，只能靠 `--disallowedTools` 與 settings 的
# `permissions.deny`。🚨 **覆蓋範圍有限**：這裡是逐一列出「已知的伺服器名 ×
# 已知的寫入工具名」。上面 KNOWN_CLAUDE_AI_SERVERS 的註解查證過 deny 規則的
# tool-name 位置吃 glob（`mcp__<server>__*`、`mcp__*`），但「server 段放萬用
# 字元、tool 段指名」（`mcp__*__createJiraIssue`）這個形狀沒有實測，所以不用
# 它，改逐一列出。因此：
# 1. Atlassian 日後新增的寫入工具不在清單裡，要回來補；
# 2. 顯示名不含 atlassian／rovo 的自訂伺服器不會被認出來；
# 3. 這些伺服器本來就預設整台被擋（`blocked_mcp_servers`），這份清單是
#    「操作者把它勾進允許清單或 `extra_allowed_tools`」之後的第二道。
ATLASSIAN_MCP_WRITE_TOOLS: tuple[str, ...] = (
    # Atlassian Rovo（claude.ai 連接器，/v1/mcp）
    "addCommentToJiraIssue", "addWorklogToJiraIssue", "createJiraIssue",
    "editJiraIssue", "transitionJiraIssue", "createIssueLink",
    "createConfluencePage", "createConfluenceFooterComment",
    "createConfluenceInlineComment", "updateConfluencePage",
    "createCompassComponent", "createCompassComponentRelationship",
    "createCompassCustomFieldDefinition", "addTeamworkGraphContext",
    # Atlassian MCP（/v2/mcp）
    "addOrEditJiraIssueComment", "createConfluenceContent",
    "updateConfluenceContent", "addGraphContext",
    # v2 的泛用閘道：`discover` 找到的寫入／破壞性操作都從這兩支進去
    "executeWrite", "executeDestructive",
)
ATLASSIAN_BASE_SERVER_SLUGS: tuple[str, ...] = (
    "claude_ai_Atlassian_Rovo", "claude_ai_Atlassian_MCP",
    "plugin_atlassian_atlassian", "atlassian",
)
_ATLASSIAN_NAME_RE = re.compile(r"atlassian|rovo", re.IGNORECASE)


def investigate_mcp_write_denies() -> list[str]:
    """`mcp__<Atlassian 伺服器>__<寫入工具>` 的逐一清單（順序穩定）。"""
    slugs = list(ATLASSIAN_BASE_SERVER_SLUGS)
    for name, _ in known_mcp_servers():
        if _ATLASSIAN_NAME_RE.search(name):
            slug = server_slug(name)
            if slug not in slugs:
                slugs.append(slug)
    return [f"mcp__{slug}__{tool}" for slug in slugs
            for tool in ATLASSIAN_MCP_WRITE_TOOLS]


def kind_disallowed_tools(kind: str, allowed: list[str] | None,
                          extra_tools: list[str] | None = None) -> list[str]:
    """`disallowed_tools` 加上這種 kind 專屬的拒絕項。"""
    denied = disallowed_tools(allowed, extra_tools)
    if kind == INVESTIGATE_KIND:
        denied += [t for t in investigate_mcp_write_denies()
                   if t not in denied]
        denied += [f"{tool}({rule})" for rule in ACLI_INVESTIGATE_DENY_RULES
                   for tool in ("Bash", "PowerShell")]
    return denied


def global_mcp_definitions(
        allowed: list[str] | None,
        reserved: tuple[str, ...] = ()) -> dict[str, dict]:
    """允許清單點名、而且全域設定檔裡真的有定義的那幾台（原樣的定義）。

    `reserved` 的名字（chatroom）永遠是執行器自己那一份，不從全域取。
    允許清單裡有、全域沒有、`claude mcp list` 也沒看過的名字，記一次
    warning——那多半是打錯字或伺服器已經被移掉了。
    """
    servers = global_mcp_servers()
    picked: dict[str, dict] = {}
    for name in allowed or []:
        if not name or name in reserved:
            continue
        spec = servers.get(name)
        if spec is not None:
            picked[name] = spec
    seen = {name for name, _ in known_mcp_servers()} | set(reserved)
    unknown = [name for name in (allowed or [])
               if name and name not in seen
               and name not in _warned_unknown_allowed]
    if unknown:
        _warned_unknown_allowed.update(unknown)
        log.warning("允許清單點名的 MCP 伺服器找不到定義：%s"
                    "（全域 %s 與執行器設定目錄都沒有）",
                    "、".join(unknown), global_config_path())
    return picked


def denied_mcp_servers(allowed: list[str] | None,
                       extra_tools: list[str] | None = None) -> list[dict]:
    """settings 的 `deniedMcpServers`：讓伺服器連載入都不載入。

    有 URL 就用 `serverUrl`（文件說 serverName 會隨連接器改名失效）。
    """
    entries: list[dict] = []
    for name, url in blocked_mcp_servers(allowed, extra_tools):
        entries.append({"serverUrl": url} if url else {"serverName": name})
    return entries

_SHA_RE = re.compile(r"\b[0-9a-f]{7,40}\b")
_REPO_HINT_RE = re.compile(r"^\s*repo\s*[:：]\s*(\S+)\s*$",
                           re.IGNORECASE | re.MULTILINE)


class RunSetupError(Exception):
    """還沒起進程就知道做不了。直接 failed，不要浪費一個 claude session。"""


class _SyncBlocked(Exception):
    """工作樹沒辦法更新到最新，這一輪不該起跑。訊息直接當 run 的 result。"""


def _tail(text: str, limit: int = 600) -> str:
    """git 輸出摘要：太長只留尾巴（錯誤原因通常在最後）。"""
    text = (text or "").strip()
    return text if len(text) <= limit else "…" + text[-limit:]


def _sync_failure(counts: tuple[int, int] | None) -> str:
    """快轉指令失敗、但分支沒有分岔時的說明。``counts`` 是（領先, 落後）。"""
    if counts is None:
        return "同步遠端失敗，也讀不到本機與遠端的領先／落後狀態，請檢查該 repo。"
    ahead, behind = counts
    if behind > 0:
        return f"本機落後遠端 {behind} 顆、沒有分岔，但快轉失敗，請依下方 git 訊息處理。"
    state = (f"本機領先 {ahead} 顆、沒有落後遠端" if ahead > 0
             else "本機與遠端一致")
    return f"同步指令失敗，但{state}，分支不需要處理，可直接重新派工。"


@dataclass
class RunOutcome:
    status: str
    reason: str = ""
    result: str = ""
    usage: dict = field(default_factory=dict)
    claude_session_id: str = ""
    # 終局回報要帶的結構化 git 欄位（契約 C3）：`repo`／`branch`／
    # `head_before`／`head_after`（主 repo），一般 run 另帶 `repos`（工作區
    # 每個 repo 一格，同樣四鍵）。空 dict ＝這筆 run 沒有 repo，不送這一鍵
    git: dict = field(default_factory=dict)
    # 這一輪要不要順手把整台執行器標成 limited（weekly limit 用）
    runner_limit_reason: str = ""


class RepoLockTimeout(Exception):
    """等 repo 鎖等到牆鐘上限（除錯報告 09/21）。帶著卡住的 key 與持有者短碼。"""

    def __init__(self, keys: list[str], holders: dict[str, str]) -> None:
        self.keys = keys
        self.holders = holders
        super().__init__(f"等 repo 鎖逾時：{keys}")


class RepoLocks:
    """每個 repo 一把鎖（§5.5）。跨 repo 的票序列做，第一階段不開 worktree。"""

    def __init__(self) -> None:
        self._locks: dict[str, asyncio.Lock] = {}
        # key → 目前握著它的 run 短碼。**只給人看**（等待通知用），
        # 不參與鎖本身的邏輯——鎖的正確性完全靠 asyncio.Lock
        self._holders: dict[str, str] = {}

    @contextlib.asynccontextmanager
    async def hold(self, keys: list[str], *, run_id: str = "",
                   timeout: float | None = None,
                   on_wait: Callable[[list[str], dict[str, str]],
                                     Awaitable[None]] | None = None):
        """一次握住多把鎖（寫入型 run 會動專案底下每一個 repo）。

        🚨 **取得順序在這裡重排成 key 的字典序**，不照傳進來的順序：呼叫端給
        的是 `project_repos()` 的順序（主 repo 在前），而同一個專案的兩筆 run
        主 repo 不同時那個順序就不一樣——A 拿到 web 等 api、B 拿到 api 等 web
        就是一個死鎖，而它在面板上與「兩筆都在跑」長得一模一樣。
        釋放走 `AsyncExitStack`，順序與取得相反。

        🚨 **卡在鎖上要讓外面看得到**（除錯報告 09/21：`a70bcd9a` 領到單後
        一路等到這裡，Hub 上停在 claimed、沒有回報、沒有 run 目錄、log 一
        個字都沒有，跟「執行器掛了」長得一模一樣）。任何一把鎖已經被佔用時
        先呼叫一次 ``on_wait``（帶著被卡住的 key 與持有者短碼），呼叫端拿
        這個機會回報一次 running 並留一行 log。``timeout`` 給每一把鎖的
        `acquire()` 設上限；逾時就整段放棄，丟 `RepoLockTimeout` 讓呼叫端
        收成 failed——不然一筆卡住的 run 會把併發位置吃到天荒地老，而且
        看起來跟「它在正常等待」一模一樣。
        """
        seen = sorted(set(keys))
        held_keys = [k for k in seen if self.is_held(k)]
        if held_keys and on_wait is not None:
            holders = {k: self._holders.get(k, "") for k in held_keys}
            await on_wait(held_keys, holders)
        async with contextlib.AsyncExitStack() as stack:
            for key in seen:
                lock = self.get(key)
                if timeout is None:
                    await lock.acquire()
                else:
                    try:
                        await asyncio.wait_for(lock.acquire(), timeout=timeout)
                    except asyncio.TimeoutError:
                        holders = {k: self._holders.get(k, "")
                                   for k in seen if self.is_held(k)}
                        raise RepoLockTimeout(seen, holders) from None
                stack.callback(self._release, key, lock)
                if run_id:
                    self._holders[key] = run_id
            yield

    def _release(self, key: str, lock: asyncio.Lock) -> None:
        self._holders.pop(key, None)
        lock.release()

    def get(self, key: str) -> asyncio.Lock:
        lock = self._locks.get(key)
        if lock is None:
            lock = asyncio.Lock()
            self._locks[key] = lock
        return lock

    def is_held(self, key: str) -> bool:
        lock = self._locks.get(key)
        return bool(lock and lock.locked())


def project_repos(project: WorkspaceConfig,
                  primary: ProjectConfig) -> list[ProjectConfig]:
    """這次派工可以動的 repo，**主工作目錄排第一**。

    順序是固定的：附註、prompt 與快照三處都照這個順序列，主 repo 換位置的話
    同一份報告在兩輪之間會長得不一樣。
    """
    ordered = [primary]
    for name in sorted(project.projects):
        item = project.projects[name]
        if item.name != primary.name:
            ordered.append(item)
    return ordered


@dataclass
class RepoReleaseResult:
    """一個 repo 的上板結果。

    ``status``：``ok``（併了）／``skipped``（沒東西可併）／``failed``。
    **跳過不算失敗**——來源分支已經整個在穩定分支裡是個正常結局，把它算成
    失敗的話，整筆 run 會因為「沒事發生」而變紅。
    """

    name: str
    stable: str = ""
    source: str = ""
    status: str = "failed"
    reason: str = ""
    detail: str = ""
    head_before: str = ""
    head_after: str = ""
    tag: str = ""
    commits: list[str] = field(default_factory=list)
    # 執行器自主做的動作（重建本機穩定分支、自動合併、agent 解衝突、push
    # 重試…）。看結果的人靠這一欄知道無人值守時它替他動了什麼
    actions: list[str] = field(default_factory=list)
    # 挑選模式：這次請求裡、現在確定已在穩定分支上的**原始** commit（含因為
    # 內容已存在而略過的）。只在「已成功推上穩定分支」時才有值；舊模式恆空
    picked: list[str] = field(default_factory=list)
    # 內部旗標，不進 to_dict：挑選模式（收尾對齊本機穩定分支要更保守）、
    # 以及使用者是否確認過「origin 上同名 tag 可以移動」（spec 的 move_tag）
    pick_mode: bool = False
    move_tag: bool = False
    tag_moved: bool = False
    tag_at_result: bool = False

    def to_dict(self) -> dict:
        data = {"name": self.name, "stable": self.stable,
                "source": self.source, "status": self.status,
                "reason": self.reason, "detail": self.detail,
                "head_before": self.head_before,
                "head_after": self.head_after, "tag": self.tag,
                "commits": list(self.commits),
                "actions": list(self.actions)}
        if self.picked:
            data["picked"] = list(self.picked)
        return data


@dataclass
class MergeStep:
    """`_merge_into_head` 的結果。失敗時 ``restored`` 說明 HEAD 有沒有確實
    退回去（為假要講出來，不能假裝乾淨）。"""

    ok: bool = False
    reason: str = ""      # merge_failed／agent_failed／verify_failed
    detail: str = ""
    head: str = ""
    conflicts: list[str] = field(default_factory=list)
    agent: str = ""       # 有派 agent 解衝突時的一句追溯
    restored: bool = True


def release_entries(run: dict) -> list[dict]:
    """上板要動的 repo（``spec.repos``），**依名稱排序**。

    順序固定是為了鎖：兩筆上板以不同順序拿同一組 repo 的鎖就是一個死鎖，
    而它在面板上與「兩筆都在跑」長得一模一樣（同 `RepoLocks.hold` 的理由）。
    """
    spec = run.get("spec") or {}
    entries = [e for e in (spec.get("repos") or [])
               if isinstance(e, dict) and str(e.get("name") or "").strip()]
    return sorted(entries, key=lambda e: str(e.get("name")))


def release_repo_names(run: dict, project: WorkspaceConfig) -> list[str]:
    """上板要鎖哪幾個 repo。spec 裡不存在的名字**照樣列**——鎖一個不存在的
    key 無害，而少鎖一個的代價是別的 run 同時在動它。"""
    return [str(e.get("name")) for e in release_entries(run)]


def _repo_touched(diff: dict) -> bool:
    """這個 repo 這一輪有沒有被動過（新 commit、未提交變更或換分支）。"""
    return bool(diff["head_changed"] or diff["new_dirty"]
                or diff["branch_changed"])


def _repo_diff_lines(diff: dict, prefix: str) -> list[str]:
    """一個 repo 的 HEAD／分支／未 commit 變更條列。

    ``prefix`` 決定縮排：單 repo 是頂層的 ``"- "``，多 repo 時掛在 repo 那一
    節底下（``"    - "``）。
    """
    indent = " " * (len(prefix) - 2)
    lines = [f"{prefix}HEAD：{(diff['head_before'] or '?')[:8]} → "
             f"{(diff['head_after'] or '?')[:8]}"
             f"{'，有新 commit' if diff['head_changed'] else ''}"]
    if diff["branch_changed"]:
        lines.append(f"{prefix}分支已變更：{diff['branch_before']} → "
                     f"{diff['branch_after']}")
    if diff["new_dirty"]:
        dirty = diff["new_dirty"][:20]
        if len(dirty) == 1:
            lines.append(f"{prefix}未 commit 的變更：{dirty[0]}")
        else:
            lines.append(f"{prefix}未 commit 的變更（{len(dirty)} 個檔案）：")
            lines.extend(f"{indent}    - {name}" for name in dirty)
    return lines


def resolve_repo(run: dict, project: WorkspaceConfig) -> ProjectConfig:
    """這筆 run 在哪個 repo 做。**規則寫死在這裡，brief 只能「指名」不能「指路」。**

    1. ``push``：``ref`` 就是 repo key（§5.6 的形狀是固定的）。
    2. brief 裡有一行 ``repo: <name>``：用那個（必須在專案的 repos 裡）。
    3. 工作區只有一個專案，或設了 ``default_project``：用它。
    4. 以上都不成立 ⇒ 失敗。**不猜**：猜錯的代價是在錯的工作樹上 commit。
    """
    repos = project.projects
    if run.get("kind") in ("release", RELEASE_FIX_KIND):
        # 上板動的是 `spec.repos` 列的那幾個，不是單一個——落到這裡代表
        # 呼叫端走錯路徑了，猜一個出來會把整個週期併進錯的 repo
        raise RunSetupError(
            "release 的 repo 由 spec.repos 決定，不走單一 repo 解析。")
    if run.get("kind") == "push":
        name = (run.get("ref") or "").strip()
        repo = repos.get(name)
        if repo is None:
            raise RunSetupError(
                f"push 的目標 repo「{name}」不在專案 {project.key} 的允許清單裡。")
        return repo
    hint = _REPO_HINT_RE.search(run.get("brief") or "")
    if hint:
        name = hint.group(1)
        repo = repos.get(name)
        if repo is None:
            raise RunSetupError(
                f"簡述指名的 repo「{name}」不在專案 {project.key} 的允許清單裡。"
                f"可用：{'、'.join(repos)}。")
        return repo
    if project.default_project:
        return repos[project.default_project]
    raise RunSetupError(
        f"工作區 {project.key} 有多個專案且沒有設 default_project，"
        "請在簡述裡加一行 `repo: <名稱>`。"
        f"可用：{'、'.join(repos)}。")


def short_id(run_id: str) -> str:
    """run id 的短碼。目前只給人看（日誌、訊息），**不再拿來當房內名字**。"""
    return (run_id or "")[:8] or "run"


def kill_tree(pid: int) -> None:
    """殺子進程**連同它的子孫**。

    claude 會自己起 MCP server 等子進程；只殺父的話，那些子進程會留著，
    而下一輪看到的是一個「已經結束」的 run 與一堆還連著 Hub 的殭屍。
    """
    if os.name == "nt":
        try:
            res = subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"],
                                 capture_output=True, timeout=20, check=False,
                                 **no_window_kwargs())
            # 🚨 失敗不能悄悄吞掉：呼叫端只等到 `proc.wait()`（只追蹤最上層
            # 那一個 PID），taskkill 沒殺乾淨子孫的話不會有任何例外，
            # 下一輪重試會在還有殘留進程的狀況下起跑而沒有人知道
            if res.returncode != 0:
                log.warning("taskkill /PID %s /T /F 沒有乾淨結束"
                           "（returncode=%s）：%s", pid, res.returncode,
                           (res.stderr or res.stdout or b"")
                           .decode("utf-8", "replace").strip())
            return
        except (OSError, subprocess.SubprocessError) as exc:
            log.warning("taskkill /PID %s 起不來：%s", pid, exc)
            return
    _kill_posix_group(pid)


def _kill_posix_group(pid: int) -> None:
    """POSIX：SIGKILL 整個進程群組。

    子進程是用 ``start_new_session=True`` 起的，所以它自己是組長、pgid 等於
    pid，群組裡就是 claude 與它起的 MCP server 等所有子孫。

    🚨 **只有確認 ``getpgid(pid) == pid`` 才打 killpg。** 不是組長的話（沒走
    `new_session_kwargs` 起的進程）pgid 是執行器自己的群組，`killpg` 會連
    執行器一起殺掉；那種情況退回只殺單一進程，並留下警告讓人看得到。

    直接 SIGKILL、不先 SIGTERM：呼叫端都是逾時／取消／收尾，而且 claude 的
    善後（寫回 session）不影響本次 run 的結果判定；先 TERM 再等的話這個同步
    函式會卡住事件迴圈，且組長變殭屍時 ``kill(-pgid, 0)`` 永遠成功，沒有可靠的
    「已退出」判準。Windows 的 `taskkill /F` 也是強制的，行為一致。
    """
    try:
        pgid = os.getpgid(pid)
    except ProcessLookupError:
        return  # 已經不在了
    except OSError as exc:
        log.warning("getpgid(%s) 失敗：%s", pid, exc)
        pgid = -1
    try:
        if pgid == pid:
            os.killpg(pgid, signal.SIGKILL)
        else:
            log.warning("pid %s 不是進程群組組長（pgid=%s），只殺它自己；"
                        "它的子孫可能殘留", pid, pgid)
            os.kill(pid, signal.SIGKILL)
    except ProcessLookupError:
        return
    except OSError as exc:
        log.warning("終止 pid %s 失敗：%s", pid, exc)


class RunExecutor:
    """跑一筆 run。一個 executor 實例對應一筆單。"""

    def __init__(self, cfg: RunnerConfig, hub, usage_store=None,
                 locks: RepoLocks | None = None,
                 sleep: Callable[[float], Awaitable[None]] | None = None,
                 on_runner_limited: Callable[[str], None] | None = None,
                 prompt_dir: Path | None = None,
                 monotonic: Callable[[], float] | None = None) -> None:
        self.cfg = cfg
        self.hub = hub
        self.usage_store = usage_store
        self.locks = locks or RepoLocks()
        self.sleep = sleep or asyncio.sleep
        self.on_runner_limited = on_runner_limited
        self.prompt_dir = prompt_dir
        self.monotonic = monotonic or time.monotonic
        self.context_peak = 0
        self.turns = 0
        # 停滯判斷用：最後一次收到 stream 事件的單調時刻。主迴圈每個心跳讀它
        self.last_event_at = self.monotonic()
        self.events_seen = 0
        # pump 掛掉的原因（有值代表這一輪的 stream 沒讀完）
        self.pump_error = ""
        # 現在活著的 claude 子進程。收尾路徑要靠它殺乾淨
        self.live_proc = None
        # 等 repo 鎖時已經回報過一次 running（除錯報告 09/21）。
        # `_claude_run` 起跑前不用再報一次「running/spawn」——那會撞上
        # Hub 的 running→running 白名單，變成一句無害但誤導人的 409 警告
        self._pre_reported_running = False
        # 正在排隊等 repo 鎖：還沒起進程，不是「執行中沒輸出」。停滯偵測看
        # 這個旗標跳過；拿到鎖時清掉並 `mark_activity()`，無輸出從那刻起算
        self.waiting_for_lock = False

    def mark_activity(self) -> None:
        """記一次「這個 run 還活著」。stream 有事件、或退避睡完要續跑時呼叫。"""
        self.last_event_at = self.monotonic()
        self.events_seen += 1

    # ---------- 對外 ----------

    async def execute(self, run: dict,
                      cancel: asyncio.Event | None = None) -> RunOutcome:
        """執行一筆 run。**任何例外都在這裡收尾。**

        🚨 2026-09-17 事故：`_pump` 丟出的 `ValueError` 把執行任務整個帶走，
        子進程沒被殺、Hub 上那筆 run 停在 running，人類按取消也沒人處理。
        所以這一層是安全網——殺進程樹、回報一個有理由的 failed，然後才讓
        錯誤往上走給 log。少了它，一個未預期的例外＝一筆永遠不會收場的 run。
        """
        cancel = cancel or asyncio.Event()
        run_id = run["id"]
        try:
            return await self._execute(run, cancel)
        except asyncio.CancelledError:
            self.kill_live_proc()
            await self._report(run_id, RunOutcome(
                "cancelled", reason="cancel_requested",
                result="執行任務被取消，子進程已終止。"))
            raise
        except Exception as exc:
            self.kill_live_proc()
            log.error("run %s 的執行以未預期的例外收場", run_id, exc_info=exc)
            outcome = RunOutcome(
                "failed", reason=f"runner_error: {exc.__class__.__name__}",
                result=f"執行器發生未預期的例外："
                       f"{exc.__class__.__name__}: {exc}\n"
                       "子進程已終止，詳細堆疊在執行器的 log。")
            await self._report(run_id, outcome)
            return outcome

    def kill_live_proc(self) -> None:
        """把還活著的 claude 子進程樹殺掉。收尾路徑用，重複呼叫無害。"""
        proc = self.live_proc
        if proc is None or proc.returncode is not None:
            return
        log.warning("收尾：終止仍在跑的 claude 進程（pid %s）", proc.pid)
        kill_tree(proc.pid)

    async def _execute(self, run: dict,
                       cancel: asyncio.Event) -> RunOutcome:
        run_id = run["id"]
        try:
            # run["project"] 是 Hub 的 project key ＝ 本機工作區 key
            project = self.cfg.workspace(run["project"])
            # 上板的 repo 清單在 `spec.repos` 裡，不是單一個（契約 C5）
            repo = (None if run["kind"] in ("release", RELEASE_FIX_KIND)
                    else resolve_repo(run, project))
        except Exception as exc:
            outcome = RunOutcome("failed", reason="setup_error",
                                 result=str(exc))
            await self._report(run_id, outcome)
            return outcome

        if run["kind"] == "release":
            # 同 push：先回報 running，不然終局的 done／failed 會被 Hub 的
            # 狀態機擋成 409，而 409 在客戶端是「當成已套用」——上板做完了，
            # 面板上卻停在領走的樣子
            await self._report(run_id, RunOutcome("running",
                                                  reason="release_start"))
            keys = sorted(
                f"{project.key}/{name}"
                for name in release_repo_names(run, project))
            try:
                async with self.locks.hold(
                        keys, run_id=short_id(run_id),
                        timeout=project.wall_clock_seconds):
                    outcome = await self._release(run, project, cancel)
            except RepoLockTimeout as exc:
                return await self._report_lock_timeout(run_id, project, exc)
            await self._report(run_id, outcome)
            return outcome

        if run["kind"] == RELEASE_FIX_KIND:
            # 同 release：先回報 running，終局的 done／failed 才不會被 Hub 的
            # 狀態機擋成 409。鎖同一組 repo ⇒ 與同批的 release run 序列化
            await self._report(run_id, RunOutcome("running",
                                                  reason="release_fix_start"))
            keys = sorted(
                f"{project.key}/{name}"
                for name in release_repo_names(run, project))
            try:
                async with self.locks.hold(
                        keys, run_id=short_id(run_id),
                        timeout=project.wall_clock_seconds):
                    outcome = await self._release_fix(run, project, cancel)
            except RepoLockTimeout as exc:
                return await self._report_lock_timeout(run_id, project, exc)
            await self._report(run_id, outcome)
            return outcome

        if run["kind"] == "push":
            # 🚨 先回報 running 再推：Hub 的狀態機只讓 done 從 running 來，
            # 直接從 claimed 報 done 會吃 409，而 409 在客戶端是「當成已套用」
            # 的——推成功了，面板上卻還停在 claimed
            await self._report(run_id, RunOutcome("running",
                                                  reason="push_start"))
            async with self.locks.get(f"{project.key}/{repo.name}"):
                outcome = await self._push(run, repo)
            await self._report(run_id, outcome)
            return outcome

        if run["kind"] in WRITE_KINDS:
            # 寫入型 run 可以動專案底下**每一個** repo，所以鎖也要拿全部：
            # 只鎖主 repo 的話，兩筆主 repo 不同的 run 會同時寫同一個副 repo，
            # 而那是「同一個 repo 只允許一個寫入者」本來就要擋掉的事
            keys = [f"{project.key}/{item.name}"
                    for item in project_repos(project, repo)]

            if not single_writer(run):
                # 房間自己關掉了單一寫入者限制（Hub 從房間帶出這個欄位）：
                # claude 進程並行跑，不排隊。守衛（PreToolUse 的 git 與寫入
                # 範圍）一點都沒有變鬆，鬆掉的只有排隊這條規則。
                # 🚨 **派工前的同步仍然要序列化**（敏卡裁決 09/21）：兩筆同時
                # 在同一份工作樹上 fetch／merge 會搶 git 的鎖，輸的那筆以
                # sync_not_fast_forward 收場——那是並行的副作用，不是它自己的
                # 問題。同步完就放鎖，之後兩筆並行
                log.warning("run %s：%s", run_id, PARALLEL_WRITE_NOTE)
                try:
                    return await self._claude_run(run, project, repo, cancel,
                                                  sync_keys=keys)
                except RepoLockTimeout as exc:
                    return await self._report_lock_timeout(run_id, project,
                                                           exc)

            async def _on_wait(held_keys: list[str],
                               holders: dict[str, str]) -> None:
                blockers = "、".join(
                    holders.get(k) or k for k in held_keys)
                log.warning("run %s 等待 repo 鎖，卡在：%s", run_id, blockers)
                await self._report(run_id, RunOutcome(
                    "running", reason="repo_lock_wait",
                    result=f"等待同一 repo 的 run {blockers} 完成。"))
                self._pre_reported_running = True
                self.waiting_for_lock = True

            try:
                async with self.locks.hold(
                        keys, run_id=short_id(run_id),
                        timeout=project.wall_clock_seconds,
                        on_wait=_on_wait):
                    if self.waiting_for_lock:
                        # 排隊結束、真的要開始了：無輸出計時從這刻起算，
                        # 並讓 Hub 起算 started_at、發「開始執行」
                        self.waiting_for_lock = False
                        self.mark_activity()
                        await self._report(run_id, RunOutcome(
                            "running", reason="lock_acquired"))
                    return await self._claude_run(run, project, repo, cancel)
            except RepoLockTimeout as exc:
                return await self._report_lock_timeout(run_id, project, exc)
        return await self._claude_run(run, project, repo, cancel)

    async def _report_lock_timeout(self, run_id: str,
                                   project: WorkspaceConfig,
                                   exc: RepoLockTimeout) -> RunOutcome:
        """等 repo 鎖逾時的收場。整筆鎖與並行分支的同步鎖共用同一份訊息。"""
        blockers = "、".join(
            exc.holders.get(k) or k for k in exc.keys) or "未知"
        log.error("run %s 等 repo 鎖逾時（%s 秒），卡在：%s",
                  run_id, int(project.wall_clock_seconds), blockers)
        outcome = RunOutcome(
            "failed", reason="repo_lock_timeout",
            result=f"等待同一 repo 的 run {blockers} 完成，"
                   f"超過 {int(project.wall_clock_seconds)} 秒仍未"
                   "取得鎖，已收場。")
        await self._report(run_id, outcome)
        return outcome

    # ---------- push（不經模型，§5.6）----------

    async def _push(self, run: dict, repo) -> RunOutcome:
        brief = run.get("brief") or ""
        branch = self._push_branch(brief) or await gitops.current_branch(
            repo.path)
        if not repo.allows_push(branch):
            return RunOutcome(
                "failed", reason="push_branch_not_allowed",
                result=f"分支「{branch}」不在 {repo.name} 的可推清單裡，"
                       "沒有推送。可推："
                       f"{'、'.join(repo.push_branches) or '無'}。")
        # 🚨 先 fetch 再算未推送：不 fetch 的話比對的是上次 fetch 時的遠端
        # 位置，而那份清單同時是「按鈕的人看到什麼」的依據。fetch 失敗＝不知
        # 道遠端現在長什麼樣子，這時推上去是盲推
        fetched = await gitops.git(repo.path, *self._push_credential_args(),
                                   "fetch", "origin", branch)
        if not fetched.ok:
            return RunOutcome(
                "failed", reason="push_fetch_failed",
                result=f"git fetch origin {branch} 失敗，沒有推送："
                       f"{fetched.err or fetched.out}")
        expected = {s for s in _SHA_RE.findall(brief.lower())
                    if s != branch.lower()}
        if not expected:
            return RunOutcome(
                "failed", reason="push_sha_list_missing",
                result="這筆 push 沒有帶要推的 commit 清單，沒有推送。"
                       "請從儀表板重新按一次推送。")
        actual = [c.sha for c in await gitops.unpushed(repo.path, branch)]
        if not self._sha_sets_match(expected, actual):
            return RunOutcome(
                "failed", reason="push_sha_mismatch",
                result=(f"待推的 commit 與派工當下看到的不一致，沒有推送。\n"
                        f"現在是 {len(actual)} 顆："
                        f"{', '.join(a[:8] for a in actual) or '無'}\n"
                        f"派工時是 {len(expected)} 顆："
                        f"{', '.join(sorted(s[:8] for s in expected))}\n"
                        "請重新整理儀表板再按一次。"))
        cred = self._push_credential_args()
        sign = self._signing_args()
        head_before = await gitops.head_sha(repo.path)
        actions: list[str] = []
        res = None
        failure = ""
        merge_failed = False
        for attempt in range(1, PUSH_ATTEMPTS + 1):
            res = await gitops.git(repo.path, *cred, "push", "origin", branch)
            if res.ok:
                break
            last = res.err or res.out
            if not self._is_non_fast_forward(last) \
                    or attempt == PUSH_ATTEMPTS:
                if self._is_non_fast_forward(last):
                    failure = (f"推送 {PUSH_ATTEMPTS} 次都被拒"
                               f"（origin 一直在前進）：{last}")
                break
            # 被拒＝origin 在 sha 清單核對之後前進了：fetch、併進來再推。
            # 不經模型——撞衝突直接還原失敗，不叫 agent 解
            err = await self._integrate_origin_for_push(
                repo.path, branch, cred, sign, actions)
            if err:
                failure = err
                merge_failed = True
                break
        head_after = await gitops.head_sha(repo.path)
        git_fields = {"repo": repo.name, "branch": branch,
                      "head_before": head_before, "head_after": head_after}
        note = ("\n" + "\n".join(f"- {a}" for a in actions)) if actions else ""
        if failure or res is None or not res.ok:
            reason = merge_failed and "push_merge_failed" or "push_failed"
            text = failure or f"git push 失敗：{res.err or res.out}"
            return RunOutcome("failed", reason=reason,
                              result=text + note, git=git_fields)
        return RunOutcome(
            "done", reason="pushed",
            result=f"已推送 {repo.name} 的 {branch}，"
                   f"共 {len(actual)} 顆 commit。" + note,
            git=git_fields)

    async def _integrate_origin_for_push(self, path, branch: str,
                                         cred: list[str], sign: list[str],
                                         actions: list[str]) -> str:
        """push 被拒後 fetch 並把 origin/<branch> 併進本機。成功回空字串。

        能快轉就快轉，否則簽章 merge commit；衝突或任何失敗都還原到
        推送前 HEAD（不叫 agent）。
        """
        origin = f"origin/{branch}"
        fetched = await gitops.git(path, *cred, "fetch", "origin", branch)
        if not fetched.ok:
            return (f"push 被拒，重抓 {origin} 也失敗："
                    f"{fetched.err or fetched.out}")
        local = await gitops.head_sha(path)
        remote = await gitops.rev_parse(path, origin)
        if not remote or local == remote or await gitops.is_ancestor(
                path, remote, local):
            return ""
        if await gitops.is_ancestor(path, local, remote):
            ff = await gitops.merge_ff_only(path, origin, sign)
            if not ff.ok:
                return f"push 被拒後快轉到 {origin} 失敗：{ff.err or ff.out}"
            actions.append(f"push 被拒（origin 前進了），已快轉到 {origin}"
                           f"（{(await gitops.head_sha(path))[:8]}）")
            return ""
        merged = await gitops.merge_no_ff(
            path, origin,
            f"Merge remote-tracking branch '{origin}' into {branch}", sign)
        if merged.ok:
            actions.append(f"push 被拒（origin 前進了），已自動合併 {origin}"
                           f"（合併結果 {(await gitops.head_sha(path))[:8]}）")
            return ""
        conflicts = await gitops.conflicted_files(path)
        restored = await gitops.restore_head(path, local)
        text = (f"push 被拒，自動合併 {origin} 失敗，已還原到推送前"
                f"（{local[:8]}），沒有推送："
                f"{merged.err or merged.out}")
        if conflicts:
            text += "\n衝突檔案：" + "、".join(conflicts[:20])
        if not restored:
            text += "\n" + self._restore_warning(local)
        return text

    def _push_credential_args(self) -> list[str]:
        """push run 是唯一帶推送憑證的路徑（艾斯維爾裁決 09/16）。

        一般 run 的子進程環境把 ``credential.helper`` 清單清空，所以它對私有
        遠端拿不到憑證；這裡**明確**把執行器自己的 helper 加回來。不改 remote
        URL、不存任何 token——URL 裡帶 token 會留在 `git remote -v` 與 reflog
        上，而那是誰都讀得到的地方。
        """
        helper = self.cfg.push_credential_helper_name
        if not helper:
            # 沿用使用者既有的 git 設定：什麼都不加（見 config 的平台預設說明）
            return []
        return ["-c", f"credential.helper={helper}"]

    def _signing_args(self) -> list[str]:
        """release 的 git 簽章參數（`-c` 前綴，比照 `_push_credential_args`）。

        release 由 runner 進程自己跑 git，merge commit 與 annotated tag 會
        用本機設定的 GPG，遠端沒人按 pinentry 就卡死。`agent_signing_key`
        有值時改用 SSH 簽章；沒設就是空清單，行為不變。
        """
        args: list[str] = []
        for key, value in self._ssh_signing_config():
            args += ["-c", f"{key}={value}"]
        return args

    @staticmethod
    def _push_branch(brief: str) -> str:
        for raw in (brief or "").splitlines():
            line = raw.strip()
            if not line:
                continue
            if line.lower().startswith("branch:"):
                return line.split(":", 1)[1].strip()
            if not _SHA_RE.fullmatch(line.lower()) and " " not in line:
                return line
        return ""

    @staticmethod
    def _sha_sets_match(expected: set[str], actual: list[str]) -> bool:
        """sha 可能是短的。比對用前綴，但**兩邊的顆數必須一樣**。

        只比「每個期待的都找得到」的話，多出來的那幾顆會被一起推上去，
        而按鈕的人以為自己推的是畫面上那幾顆。
        """
        if len(expected) != len(actual):
            return False
        lowered = [a.lower() for a in actual]
        for want in expected:
            if not any(a.startswith(want) for a in lowered):
                return False
        return True

    # ---------- release（git 不經模型，契約 C5）----------

    async def _release(self, run: dict, project: WorkspaceConfig,
                       cancel: asyncio.Event) -> RunOutcome:
        """把週期的成果併進各 repo 的穩定分支（機械步驟，不經模型）。

        報告不在這裡發：每次上板 Hub 都會另外建一筆 `release_fix`，在這筆
        結束後被領走，由它讀結果、發報告，失敗時修復。

        🚨 **一個 repo 失敗不影響其他 repo**：上板是逐 repo 的動作，第一個
        撞衝突就整批不做的話，人類要重跑一次已經成功的那幾個。但整筆 run
        只要有一個失敗就是 `failed`（`release_partial`）——全綠才算全綠。
        """
        entries = release_entries(run)
        spec = run.get("spec") or {}
        tag = str(spec.get("tag") or "").strip()
        objective = str(spec.get("objective_title") or "")
        if not entries:
            return RunOutcome(
                "failed", reason="release_spec_missing",
                result="這筆上板沒有帶 repo 清單（spec.repos 是空的），"
                       "什麼都沒有做。")
        # 🚨 模式只認兩種：缺鍵（舊的整支合併）與 pick。不認得的值一律整筆
        # 不動——把挑選誤當成整支合併會把沒勾選的 commit 一起推上穩定分支
        mode = str(spec.get("mode") or "").strip()
        if mode not in ("", RELEASE_MODE_PICK):
            return RunOutcome(
                "failed", reason="release_mode_unsupported",
                result=f"這筆上板的 mode「{mode}」執行器不認得，什麼都沒有做。")
        pick_mode = mode == RELEASE_MODE_PICK
        if not pick_mode and any(e.get("commits") for e in entries):
            # 🚨 fail closed：清單帶了要挑的 commit，模式卻不是 pick——當成
            # 整支合併會把沒勾選的 commit 一起推上穩定分支
            return RunOutcome(
                "failed", reason="release_mode_mismatch",
                result="這筆上板的 repo 帶了要挑選的 commits，但 spec 的 mode "
                       "不是 pick，什麼都沒有做。")
        results: list[RepoReleaseResult] = []
        skipped_by_cancel: list[str] = []
        for index, entry in enumerate(entries):
            name = str(entry.get("name"))
            # 🚨 每個 repo 開工**之前**看一次取消（審查 09/22）：人類按下取消
            # 的那一刻 heartbeat 會把這個 event 設起來，而上板是逐 repo 的
            # merge／push。不看的話，剩下的 repo 照樣一個一個被推上 origin——
            # 按取消的人以為自己停住了它，實際上只停住了畫面
            if cancel.is_set():
                skipped_by_cancel = [str(e.get("name"))
                                     for e in entries[index:]]
                break
            repo = project.projects.get(name)
            if repo is None:
                results.append(RepoReleaseResult(
                    name=name, status="failed",
                    reason="release_repo_unknown",
                    detail=f"{name} 不在工作區 {project.key} 的專案清單裡。"))
                continue
            commits = entry.get("commits")
            # move_tag：repo 項目內與 spec 頂層任一為 true 即算（缺鍵＝false）
            move_tag = (spec.get("move_tag") is True
                        or entry.get("move_tag") is True)
            results.append(await self._release_repo(
                repo, entry, project, tag, objective, run, cancel,
                pick=((list(commits) if isinstance(commits, list) else [])
                      if pick_mode else None),
                move_tag=move_tag))

        failed = [r for r in results if r.status == "failed"]
        lines = [self._release_line(r) for r in results]
        git_fields = {
            # 契約 C3：release 的 repo 是逗號串，head 欄位留空（多個 repo
            # 擠不進一組 sha，逐 repo 的 sha 寫在 result 裡）
            "repo": ",".join(r.name for r in results),
            "branch": "", "head_before": "", "head_after": ""}
        # push 失敗的 repo 把「失敗當下本機穩定分支的 HEAD」結構化帶回去：
        # 下一次重試要靠它證明本機領先 origin 的那幾顆就是這次留下的
        # （Hub 轉成 spec.repos[].resume_head）。沒有失敗就不帶這個鍵
        push_failed = [{"repo": r.name, "branch": r.stable,
                        "head_before": r.head_before,
                        "head_after": r.head_after}
                       for r in results
                       if r.reason == "release_push_failed"
                       and r.head_after]
        repos_report = list(push_failed)
        if pick_mode:
            # 挑選模式：推上穩定分支的 repo 也逐個回報，帶原始 sha 的
            # `picked`（Hub 靠它標記哪些 commit 已上版）。推送沒成功的不帶
            repos_report += [
                {"repo": r.name, "branch": r.stable,
                 "head_before": r.head_before, "head_after": r.head_after,
                 "picked": list(r.picked)}
                for r in results if r.picked]
        if repos_report:
            git_fields["repos"] = repos_report
        if skipped_by_cancel:
            # 已經推上 origin 的**不回滾**：推送不可逆，替人反推比停在這裡
            # 危險得多。如實寫「動到哪裡為止」
            lines.append(
                f"⚠️ 處理完 {len(results)} 個 repo 之後收到取消："
                f"上面那 {len(results)} 個已經照結果動過（成功的已經推上"
                " origin，不會回滾），後面的 "
                + "、".join(skipped_by_cancel)
                + f" 共 {len(skipped_by_cancel)} 個完全沒動。")
            return RunOutcome(
                "cancelled", reason="cancel_requested",
                result="\n".join(lines), git=git_fields)
        if failed:
            return RunOutcome(
                "failed", reason="release_partial",
                result="\n".join(lines), git=git_fields)
        return RunOutcome("done", reason="released",
                          result="\n".join(lines), git=git_fields)

    # ---------- release_fix（每次上板都派的報告＋修復 agent）----------

    async def _release_fix(self, run: dict, project: WorkspaceConfig,
                           cancel: asyncio.Event) -> RunOutcome:
        """每次上板都另外派的 agent：讀同一批 release 的機械結果——成功就發
        上板報告；失敗就在獨立 worktree 裡解決（merge 遠端、解衝突、簽章、
        push 穩定分支與 tag）後發報告；真的嚴重無法上板時把週期打回、在其下
        開阻擋階段、在房裡報告並 mention 人類。

        順序由 Hub 保證（`claim_run` 讓它等同一批的 release run 結束才領），
        repo 鎖是第二道（兩者鎖同一組 repo）。

        🚨 **成功與否不由 agent 說了算**：收工後逐 repo 機械驗證——來源分支
        的內容已經在 origin 的穩定分支裡（祖先，或合併進去不再有變更，後者
        涵蓋 squash）、tag 已在 origin。全部過才回 done；Hub 把 done 的
        release_fix 視為上板成功（`_release_state`）。agent 報告寫「已推送」
        但實際沒推上去，這裡會是 failed。
        """
        works: list[tuple[ProjectConfig, Path, Path]] = []
        try:
            outcome = await self._release_fix_run(run, project, cancel, works)
        finally:
            # 🚨 暫存 worktree 一律清掉；清不掉＝這筆 run 失敗
            leftovers = []
            for repo, wt, root in works:
                left = await self._remove_release_worktree(repo, wt, root)
                if left:
                    leftovers.append(f"{repo.name}：{left}")
        if leftovers:
            outcome = RunOutcome(
                "failed", reason="release_worktree_cleanup_failed",
                result="暫存 worktree 清除失敗，請人工清理："
                       + "；".join(leftovers)
                       + f"\n（修復本身的結果：{outcome.status}／"
                         f"{outcome.reason}）\n{outcome.result}")
        return outcome

    async def _release_fix_run(self, run: dict, project: WorkspaceConfig,
                               cancel: asyncio.Event,
                               works: list) -> RunOutcome:
        run_id = run["id"]
        entries = release_entries(run)
        spec = run.get("spec") or {}
        tag = str(spec.get("tag") or "").strip()
        objective = str(spec.get("objective_title") or "")
        objective_id = str(spec.get("objective_id") or "")
        if not entries:
            return RunOutcome(
                "failed", reason="release_spec_missing",
                result="這筆上板修復沒有帶 repo 清單（spec.repos 是空的），"
                       "什麼都沒有做。")
        mode = str(spec.get("mode") or "").strip()
        if mode not in ("", RELEASE_MODE_PICK):
            return RunOutcome(
                "failed", reason="release_mode_unsupported",
                result=f"這筆上板修復的 mode「{mode}」執行器不認得，"
                       "什麼都沒有做。")
        pick_mode = mode == RELEASE_MODE_PICK
        if not pick_mode and any(e.get("commits") for e in entries):
            return RunOutcome(
                "failed", reason="release_mode_mismatch",
                result="這筆上板修復的 repo 帶了要挑選的 commits，但 spec 的 "
                       "mode 不是 pick，什麼都沒有做。")
        cred = self._push_credential_args()
        items: list[dict] = []
        problems: list[str] = []
        roots: list[Path] = []
        for entry in entries:
            name = str(entry.get("name"))
            repo = project.projects.get(name)
            stable = str(entry.get("stable_branch")
                         or (repo.stable_branch if repo else "")).strip()
            source = str(entry.get("source_branch") or "").strip()
            if repo is None:
                problems.append(f"{name}：不在工作區 {project.key} 的專案清單裡")
                continue
            bad = [v for v in (stable, source, tag)
                   if v and not gitops.valid_ref_name(v)]
            if not stable or not source or bad:
                problems.append(f"{name}：穩定分支／來源分支／tag 沒設或名稱不合法")
                continue
            fetched = await gitops.fetch_origin(repo.path, cred)
            if not fetched.ok:
                problems.append(
                    f"{name}：git fetch origin 失敗：{fetched.err or fetched.out}")
                continue
            start = (await gitops.rev_parse(repo.path, f"origin/{stable}")
                     or await gitops.rev_parse(
                         repo.path, f"refs/heads/{stable}"))
            if not start:
                problems.append(f"{name}：本機與 origin 都沒有分支 {stable}")
                continue
            await gitops.worktree_prune(repo.path)
            root = Path(tempfile.mkdtemp(prefix="chatroom-release-fix-"))
            wt = root / name
            # 先登記再建：建到一半失敗，finally 也找得到要清的目錄
            works.append((repo, wt, root))
            added = await gitops.worktree_add_detached(repo.path, wt, start)
            if not added.ok:
                problems.append(
                    f"{name}：建立暫存 worktree 失敗：{added.err or added.out}")
                continue
            roots.append(wt)
            values = {"source": source, "stable": stable,
                      "objective": objective,
                      "date": datetime.now().strftime("%m/%d"),
                      "tag": tag, "repo": name}
            commits = entry.get("commits")
            items.append({
                "name": name, "worktree": str(wt), "stable": stable,
                "source": source, "tag": tag,
                # 挑選模式才有：這個 repo 這次要上版的原始 sha
                "commits": ([str(c).strip().lower() for c in commits]
                            if pick_mode and isinstance(commits, list)
                            else []),
                "origin_stable": await gitops.rev_parse(
                    repo.path, f"origin/{stable}"),
                "source_local": await gitops.rev_parse(
                    repo.path, f"refs/heads/{source}"),
                "source_remote": await gitops.rev_parse(
                    repo.path, f"origin/{source}"),
                "resume_head": str(entry.get("resume_head") or ""),
                "merge_message": render_template(
                    project.release.merge_message, values),
                "tag_message": render_template(
                    project.release.tag_message, values) or objective,
            })
        if problems or not items:
            return RunOutcome(
                "failed", reason="release_fix_setup_failed",
                result="上板修復沒有開始：\n"
                       + "\n".join(f"- {p}" for p in problems))

        agent_note = await self._release_fix_agent(
            run, project, items, roots, works[0][0], spec, tag,
            objective, objective_id, cancel)
        if cancel.is_set():
            return RunOutcome("cancelled", reason="cancel_requested",
                              result="上板修復被取消。" + agent_note)
        # 驗證要在 worktree 清掉之前或之後都行（看的是 origin）；先驗，
        # 這樣清不掉時 result 仍然有驗證結果
        lines = []
        ok_all = True
        for item in items:
            repo = project.projects[item["name"]]
            if pick_mode:
                good, why = await self._verify_pick_landed(
                    repo, item, tag, cred)
            else:
                good, why = await self._verify_release_landed(
                    repo, item, tag, cred)
            ok_all = ok_all and good
            lines.append(f"- {item['name']}：{'已上板' if good else '未上板'}"
                         f"（{why}）")
        result = "\n".join(lines) + ("\n" + agent_note if agent_note else "")
        if not ok_all:
            return RunOutcome(
                "failed", reason="release_fix_incomplete",
                result="修復後驗證仍有 repo 沒上板：\n" + result)
        return RunOutcome("done", reason="release_verified", result=result)

    async def _verify_release_landed(self, repo: ProjectConfig, item: dict,
                                     tag: str, cred: list[str]
                                     ) -> tuple[bool, str]:
        """一個 repo 的來源內容是否已在 origin 的穩定分支（與 tag 是否在 origin）。"""
        stable, source = item["stable"], item["source"]
        fetched = await gitops.fetch_origin(repo.path, cred)
        if not fetched.ok:
            return False, f"驗證前 fetch 失敗：{fetched.err or fetched.out}"
        target = f"origin/{stable}"
        if not await gitops.ref_exists(repo.path, target):
            return False, f"origin 沒有 {stable}"
        tips = [t for t in (
            await gitops.rev_parse(repo.path, f"refs/heads/{source}"),
            await gitops.rev_parse(repo.path, f"origin/{source}")) if t]
        if not tips:
            return False, f"本機與 origin 都沒有來源分支 {source}"
        for tip in dict.fromkeys(tips):
            if not await gitops.merge_is_noop(repo.path, target, tip):
                return False, (f"來源 {source}（{tip[:8]}）的內容還沒進 "
                               f"origin/{stable}")
        if tag:
            exists = await gitops.remote_tag_exists(repo.path, tag, cred)
            if exists is None:
                return False, f"查不到 origin 的 tag {tag}（網路？）"
            if not exists:
                return False, f"來源已在 origin/{stable}，但 tag {tag} 不在 origin"
        return True, f"origin/{stable} 已含 {source}" + (
            f"，tag {tag} 在 origin" if tag else "")

    async def _verify_pick_landed(self, repo: ProjectConfig, item: dict,
                                  tag: str, cred: list[str]
                                  ) -> tuple[bool, str]:
        """挑選模式的驗證：這次要上版的每一顆原始 commit 都已在 origin 的穩定
        分支（祖先、出處行指到它、或內容已在）、tag 在 origin。

        🚨 不能用整支合併那條的「來源分支整個進了穩定分支」——挑選模式下沒
        勾選的 commit 本來就留在來源分支，那條在這裡永遠不會過。清單缺漏或
        格式不對一律當作沒上板。
        """
        stable = item["stable"]
        wanted = [c for c in dict.fromkeys(item.get("commits") or [])]
        if not wanted or any(not _PICK_SHA_RE.match(c) for c in wanted):
            return False, "spec 沒有帶挑選清單（或不是完整 sha），無法驗證"
        fetched = await gitops.fetch_origin(repo.path, cred)
        if not fetched.ok:
            return False, f"驗證前 fetch 失敗：{fetched.err or fetched.out}"
        target = f"origin/{stable}"
        if not await gitops.ref_exists(repo.path, target):
            return False, f"origin 沒有 {stable}"
        missing: list[str] = []
        for sha in wanted:
            state = await self._already_picked(repo.path, target, sha)
            if state is None:
                return False, f"讀不出 origin/{stable} 上 {sha[:8]} 的狀態"
            if not state:
                missing.append(sha[:8])
        if missing:
            return False, (f"挑選的 commit 還沒進 origin/{stable}："
                           + "、".join(missing[:10]))
        if tag:
            exists = await gitops.remote_tag_exists(repo.path, tag, cred)
            if exists is None:
                return False, f"查不到 origin 的 tag {tag}（網路？）"
            if not exists:
                return False, (f"挑選的 commit 已在 origin/{stable}，但 tag "
                               f"{tag} 不在 origin")
            # 🚨 tag 只能指到 origin/<stable> 可達的 commit：挑選模式的修復
            # agent 若把它指到別處（例如來源分支）推上去，不算上板成功
            pointed = await gitops.remote_tag_target(repo.path, tag, cred)
            if not pointed or not await gitops.is_ancestor(
                    repo.path, pointed, target):
                return False, (f"tag {tag} 指到的 commit（"
                               f"{(pointed or '?')[:8]}）不在 origin/"
                               f"{stable} 的歷史裡")
        return True, (f"origin/{stable} 已含挑選的 {len(wanted)} 顆"
                      + (f"，tag {tag} 在 origin" if tag else ""))

    async def _release_fix_agent(self, run: dict, project: WorkspaceConfig,
                                 items: list[dict], roots: list[Path],
                                 primary: ProjectConfig, spec: dict,
                                 tag: str, objective: str, objective_id: str,
                                 cancel: asyncio.Event) -> str:
        """起審查＋修復 agent（cwd 是第一個 repo 的暫存 worktree）。
        回一句要接在 result 後面的附註。"""
        run_id = run["id"]
        run_dir = self.cfg.runs_dir / run_id
        run_dir.mkdir(parents=True, exist_ok=True)
        first = Path(items[0]["worktree"])
        work = replace(primary, path=first)
        pick_mode = str(spec.get("mode") or "").strip() == RELEASE_MODE_PICK
        # 🚨 挑選模式的修復 agent **不准推穩定分支**：整支合併的修復做法是
        # 把來源分支併進去，在這裡會把沒勾選的 commit 一起推上線。守衛的
        # 分支白名單給空，只留 tag
        stables = [] if pick_mode else sorted({i["stable"] for i in items})
        self._write_run_files(
            run_dir, run, work, project, repo_roots=roots,
            release_push={"branches": stables,
                          "tags": [tag] if tag else [],
                          # 挑選模式：守衛另外拒絕 merge／commit／checkout／
                          # switch，agent 沒辦法把來源分支或別的東西弄進
                          # worktree 再打 tag 推出去
                          **({"pick": True} if pick_mode else {})})
        env = self._child_env(run, run_dir)
        room_id = str(spec.get("room_id") or run.get("room_id", ""))
        release_result = run.get("release_result") or {}
        fields = {
            "run_id": run_id, "room_id": room_id, "kind": RELEASE_FIX_KIND,
            "project": project.key, "ref": objective_id,
            "repo": primary.name, "cwd": str(first),
            "branch": "分離 HEAD（暫時的 worktree）",
            "allowed_branches": "、".join(primary.allowed_branches),
            "repos_block": prompts.repos_block([
                {"name": i["name"], "path": i["worktree"],
                 "branch": "", "allowed_branches": [i["stable"]],
                 "primary": i["name"] == primary.name} for i in items]),
            "repo_names": "、".join(i["name"] for i in items),
            "objective_title": objective or objective_id,
            "release_run_id": str(spec.get("release_run_id") or ""),
            # 同批 release 的機械結果（Hub 在領單時附上 `release_result`）
            "release_status": str(release_result.get("status") or "?"),
            "release_reason": str(release_result.get("reason") or "?"),
            "release_result": (str(release_result.get("result") or "").strip()
                               or "（執行器沒有留下結果文字。）"),
            "release_tag": tag or "無",
            "release_fix_repos": prompts.release_fix_repos_block(items),
            "pick_mode_block": (prompts.pick_mode_block(spec, items)
                                if pick_mode else ""),
            "skills_block": "",
            "primary_skill_block": prompts.primary_skill_block(
                project.primary_skill),
            "livetest_block": "",
        }
        try:
            prompt = prompts.build(RELEASE_FIX_KIND, fields,
                                   run.get("brief", ""), self.prompt_dir)
            contract = prompts.build_contract(fields, self.prompt_dir)
        except FileNotFoundError as exc:
            log.error("run %s 的上板修復模板讀不到：%s", run_id, exc)
            return f"（模板讀不到，agent 沒有啟動：{exc}）"
        argv = self._argv(prompt, contract, project, run_dir, "",
                          RELEASE_FIX_KIND)
        watcher = StreamWatcher(
            project.context_soft_limit_tokens,
            rate_limit_threshold=self.cfg.rate_limit_retry_threshold,
            monotonic=self.monotonic, on_event=self.mark_activity)
        code, stop = await self._spawn(argv, first, env, watcher, run_dir,
                                       project.wall_clock_seconds, cancel)
        state = watcher.state
        self.context_peak = max(self.context_peak, state.peak_context_tokens)
        self._record_usage(run_id, state)
        if code != 0 or stop != "exited" or state.is_error:
            return (f"修復 agent 沒有正常收工（exit {code}、{stop}）。")
        return "修復 agent 已收工，細節在房裡的報告。"

    @staticmethod
    def _release_line(r: RepoReleaseResult) -> str:
        label = {"ok": "成功", "skipped": "跳過", "failed": "失敗"}.get(
            r.status, r.status)
        head = f"- {r.name}：{label}"
        if r.reason:
            head += f"（{r.reason}）"
        head += (f"，{r.source} → {r.stable}，"
                 f"{(r.head_before or '?')[:8]} → {(r.head_after or '?')[:8]}")
        if r.tag:
            head += f"，tag {r.tag}"
        if r.picked:
            head += f"，已上版 {len(r.picked)} 顆挑選的 commit"
        for action in r.actions:
            head += f"\n    - 自主動作：{action}"
        if r.detail:
            head += f"\n    - {r.detail}"
        return head

    async def _release_repo(self, repo: ProjectConfig, entry: dict,
                            project: WorkspaceConfig, tag: str,
                            objective: str, run: dict | None = None,
                            cancel: asyncio.Event | None = None,
                            pick: list | None = None,
                            move_tag: bool = False
                            ) -> RepoReleaseResult:
        """一個 repo 的上板。``pick`` 不是 None ＝ 挑選模式（要撿的完整 sha
        清單，順序不具意義）。**切回原分支放在 finally**：中途失敗時工作樹
        留在穩定分支上，下一輪 run 會在一條沒有人打算工作的分支上動工。"""
        stable = str(entry.get("stable_branch")
                     or repo.stable_branch or "").strip()
        source = str(entry.get("source_branch") or "").strip()
        res = RepoReleaseResult(name=repo.name, stable=stable, source=source)
        resume_head = str(entry.get("resume_head") or "").strip()
        if not stable:
            res.reason = "release_stable_not_set"
            res.detail = f"{repo.name} 沒有設穩定分支，沒有上板。"
            return res
        if not source:
            res.reason = "release_source_not_set"
            res.detail = f"{repo.name} 沒有指定來源分支，沒有上板。"
            return res
        if source == stable:
            res.reason = "release_source_is_stable"
            res.detail = f"來源分支與穩定分支同為 {stable}，沒有上板。"
            return res
        # 🚨 這三個值會原樣進 git argv（merge／tag／push／rev-parse），前面
        # 沒有 `--` 擋著：`-` 開頭的值就是一個 git 參數。組任何 git 指令
        # **之前**先擋掉，白名單與 Hub 端 `_GIT_REF_PATTERN` 同一條
        bad = [(label, value)
               for label, value in (("stable_branch", stable),
                                    ("source_branch", source),
                                    ("tag", tag))
               if value and not gitops.valid_ref_name(value)]
        if bad:
            res.reason = "release_ref_invalid"
            res.detail = ("名稱不合法（不能以 `-` 開頭、不能含 `..` 或"
                          "其他字元），沒有上板：" + "、".join(
                              f"{label}＝{value}" for label, value in bad))
            return res

        cred = self._push_credential_args()
        fetched = await gitops.fetch_origin(repo.path, cred)
        if not fetched.ok:
            res.reason = "release_fetch_failed"
            res.detail = f"git fetch origin 失敗：{fetched.err or fetched.out}"
            return res

        # 🚨 上板在 runner 自己建的暫存 worktree 裡做，使用者的工作樹一個字
        # 都不碰（未提交與未追蹤的檔案原樣留著，只上已提交的變更）。
        # worktree 停在分離 HEAD：穩定分支常常正被使用者的工作樹檢出，同一條
        # 分支不能同時在兩個 worktree 裡。起點是本機穩定分支（沒有就用
        # origin 的）——與過去「checkout 穩定分支」的起點相同，後面的對齊
        # （`_reconcile_stable`、resume_head、備份 ref）因此原樣沿用
        if pick is not None:
            # 🚨 挑選模式：起點一律是 fetch 之後的 origin/<stable>。不採用
            # resume_head（那是上次撿好但沒推的結果，這次沒勾的會被一起推出
            # 去），也不採用本機穩定分支（可能領先使用者沒推的 commit）。
            # 重按的冪等靠「已在起點」的判斷，不靠 resume
            res.pick_mode = True
            res.move_tag = move_tag
            resume_head = ""
            base = await gitops.rev_parse(repo.path, f"origin/{stable}")
        else:
            base = await self._release_base(repo, stable, resume_head)
        if not base:
            res.reason = "release_stable_missing"
            res.detail = (f"origin 沒有分支 {stable}，沒有上板。"
                          if pick is not None else
                          f"本機與 origin 都沒有分支 {stable}，沒有上板。")
            return res
        local_before = await gitops.rev_parse(repo.path,
                                              f"refs/heads/{stable}")
        await gitops.worktree_prune(repo.path)
        root = Path(tempfile.mkdtemp(prefix="chatroom-release-"))
        wt_path = root / "wt"
        try:
            added = await gitops.worktree_add_detached(repo.path, wt_path,
                                                       base)
            if not added.ok:
                res.reason = "release_worktree_failed"
                res.detail = ("建立上板用的暫存 worktree 失敗，沒有上板："
                              f"{added.err or added.out}")
                return res
            work = replace(repo, path=wt_path)
            try:
                await self._release_on_stable(work, project, res, tag,
                                              objective, cred, resume_head,
                                              run, cancel, pick)
            finally:
                # 每一條離開路徑都要確保沒有 MERGE_HEAD／CHERRY_PICK_HEAD
                await self._clear_merge_state(work, res)
                await self._align_local_stable(repo, work, res, local_before)
        finally:
            # 🚨 worktree 清不掉＝這個 repo 算失敗：留著的 worktree 會佔著
            # 磁碟、也會讓 repo 的 worktree 清單越積越多
            left = await self._remove_release_worktree(repo, wt_path, root)
            if left:
                self._fail_for_leftover(res, left)
        return res

    async def _release_base(self, repo: ProjectConfig, stable: str,
                            resume_head: str) -> str:
        """暫存 worktree 的起點 sha；本機與 origin 都沒有穩定分支回空字串。

        ``resume_head`` 是上次 push 失敗時本機穩定分支的 HEAD。本機穩定分支
        正被使用者檢出時，上次沒辦法把它移到那一顆（見 `_align_local_stable`），
        所以這裡在它是本機的後代時改從它起算，補推才接得上。
        """
        local = await gitops.rev_parse(repo.path, f"refs/heads/{stable}")
        base = local or await gitops.rev_parse(repo.path, f"origin/{stable}")
        if base and resume_head:
            resumed = await gitops.rev_parse(repo.path, resume_head)
            if (resumed and resumed != base
                    and await gitops.is_ancestor(repo.path, base, resumed)):
                return resumed
        return base

    async def _align_local_stable(self, repo: ProjectConfig,
                                  work: ProjectConfig, res: RepoReleaseResult,
                                  local_before: str) -> None:
        """worktree 收工後，把本機穩定分支對齊到它的 HEAD。

        只在有東西值得留時才動：成功／跳過，或已併進來但 push 失敗（下次
        補推要靠本機領先的那幾顆，語義同過去）。合併失敗等已還原的情況不動。
        用 compare-and-swap：本機穩定分支在上板途中被別人動過就不覆蓋。
        穩定分支正被某個工作樹檢出時**不移動它**（移動會讓那邊的工作樹看起來
        被反向修改）；push 失敗的殘留改存成備份 ref，補推時由 resume_head
        找回來。
        """
        stable = res.stable
        keep = (res.status in ("ok", "skipped")
                or (res.status == "failed" and bool(res.head_after)))
        if not keep:
            return
        target = await gitops.head_sha(work.path)
        if not target:
            return
        current = await gitops.rev_parse(repo.path, f"refs/heads/{stable}")
        if current == target:
            return
        push_failed = res.reason == "release_push_failed"
        if res.pick_mode and current:
            # 挑選模式的結果是從 origin 起算的，本機穩定分支可能領先使用者
            # 還沒推的 commit：搬過去會把它們丟掉。只在「本機是結果的祖先」
            # （純快轉）且這次推成功時才搬，其餘一律不動、在 actions 註明
            ahead = not await gitops.is_ancestor(repo.path, current, target)
            if push_failed or ahead:
                why = ("本機有未推送的 commit，原樣保留、沒有被推出去"
                       if ahead else "推送失敗，結果只存在備份 ref")
                note = (f"挑選模式沒有移動本機 {stable}（{why}）；"
                        f"上板結果在 {target[:8]}")
                if push_failed:
                    backup = await gitops.backup_ref(repo.path, stable, target)
                    note += f"，備份 ref {backup or '（建立失敗）'}"
                res.actions.append(note)
                return
        if current and await gitops.branch_checked_out_elsewhere(repo.path,
                                                                 stable):
            note = (f"本機 {stable} 正被工作樹檢出，沒有移動它"
                    f"（上板結果在 {target[:8]}）")
            if push_failed:
                backup = await gitops.backup_ref(repo.path, stable, target)
                note += f"；未推送的結果存在備份 ref {backup or '（建立失敗）'}"
            res.actions.append(note)
            return
        if current != local_before:
            res.actions.append(
                f"上板途中本機 {stable} 被別人動過，沒有覆蓋它"
                f"（上板結果在 {target[:8]}）")
            if push_failed:
                await gitops.backup_ref(repo.path, stable, target)
            return
        moved = await gitops.update_ref_cas(
            repo.path, f"refs/heads/{stable}", target, current)
        if not moved.ok:
            res.actions.append(
                f"本機 {stable} 對齊失敗：{moved.err or moved.out}")
            return
        if not current:
            # 本機原本沒有穩定分支：比照過去的 `checkout -b … origin/…`
            await gitops.git(repo.path, "branch",
                             f"--set-upstream-to=origin/{stable}", stable)

    async def _remove_release_worktree(self, repo: ProjectConfig, wt: Path,
                                       root: Path) -> str:
        """清掉暫存 worktree（`worktree remove --force` ＋ prune ＋ 刪目錄）。
        成功回空字串，清不掉回原因。"""
        problems: list[str] = []
        remove_error = ""
        if wt.exists() or await gitops.worktree_registered(repo.path, wt):
            removed = await gitops.worktree_remove(repo.path, wt)
            if not removed.ok:
                remove_error = (
                    f"git worktree remove 失敗：{removed.err or removed.out}")
        await gitops.worktree_prune(repo.path)

        def _retry(func, path, _exc):
            os.chmod(path, stat.S_IWRITE)
            func(path)

        for _ in range(3):
            if not root.exists():
                break
            try:
                if sys.version_info >= (3, 12):
                    shutil.rmtree(root, onexc=_retry)
                else:
                    shutil.rmtree(root, onerror=lambda f, p, e: _retry(f, p, e))
            except OSError:
                await self.sleep(0.2)
        # 目錄被強制刪掉之後登記才會變成殘留，再 prune 一次收掉它
        await gitops.worktree_prune(repo.path)
        # 只看**最終狀態**：remove 失敗但後面的強制刪目錄＋prune 已經收乾淨，
        # 就不算清除失敗——否則一次成功的上板會被誤判成失敗，擋住週期完成
        if root.exists():
            problems.append(f"暫存目錄 {root} 刪不掉")
        if await gitops.worktree_registered(repo.path, wt):
            problems.append("worktree 仍登記在 repo 的清單裡")
        if problems and remove_error:
            problems.insert(0, remove_error)
        if not problems and remove_error:
            log.warning("暫存 worktree %s：%s，但已用強制刪除收乾淨", wt,
                        remove_error)
        return "；".join(problems)

    @staticmethod
    def _fail_for_leftover(res: RepoReleaseResult, left: str) -> None:
        """worktree 清不掉：這個 repo 的結果改成失敗。

        已經是失敗的保留原本的 reason（尤其是 `release_push_failed`，Hub 靠
        它記 resume_head），只在 detail 補一句；成功／跳過的才改 reason，
        並把「上板本身做完了什麼」留在 detail。
        """
        text = f"暫存 worktree 清除失敗：{left}，請人工清理。"
        if res.status != "failed":
            done = res.detail
            res.status = "failed"
            res.reason = "release_worktree_cleanup_failed"
            res.detail = ("上板本身已完成"
                          + (f"（{done}）" if done else "")
                          + f"，但{text}")
        else:
            res.detail = (res.detail + "\n" if res.detail else "") \
                + f"⚠️ {text}"

    async def _release_on_stable(self, repo: ProjectConfig,
                                 project: WorkspaceConfig,
                                 res: RepoReleaseResult, tag: str,
                                 objective: str, cred: list[str],
                                 resume_head: str = "",
                                 run: dict | None = None,
                                 cancel: asyncio.Event | None = None,
                                 pick: list | None = None) -> None:
        """已經站在穩定分支上之後的步驟。結果寫回 ``res``。

        ``pick`` 不是 None ＝ 挑選模式：不整支合併，只把清單裡的 commit 一顆
        一顆 cherry-pick 上來（`_release_pick`）。``merge_method`` 與
        ``merge_message`` 在這個模式**不適用**；tag 照舊。

        ``resume_head``：上一次 push 失敗時本機穩定分支的 HEAD（Hub 從同一
        週期最近一筆 failed 的上板帶來）。本機只領先、HEAD 又等於它時照舊
        補推；其餘本機與 origin 不一致的情況走 `_reconcile_stable`。

        🚨 無人值守時上板要自己收斂：每一個自主動作（重建本機穩定分支、
        自動合併、agent 解衝突、push 重試）都寫進 ``res.actions``，事後看
        結果的人才知道執行器替他做了什麼。
        """
        stable, source = res.stable, res.source
        run = run or {"id": "release"}
        cancel = cancel or asyncio.Event()
        sign = self._signing_args()
        values = {"source": source, "stable": stable, "objective": objective,
                  "date": datetime.now().strftime("%m/%d"), "tag": tag,
                  "repo": repo.name}

        # 先記一次：後面任何一步失敗，結果裡的 sha 都不會是空的
        res.head_before = await gitops.head_sha(repo.path)
        # 1. 來源分支：本機與 origin 分岔時先併成一顆暫時的合併結果
        resolved = await gitops.resolve_branch(repo.path, source)
        source_ref = resolved.ref
        if resolved.diverged:
            source_ref = await self._heal_diverged_source(
                repo, project, run, cancel, res, resolved, sign)
            if not source_ref:
                return
        if not source_ref:
            res.reason = "release_source_missing"
            res.detail = f"本機與 origin 都沒有分支 {source}，沒有上板。"
            return
        # 挑選模式：事前驗證在**任何會動到 repo 的步驟之前**（對齊穩定分支也
        # 算）——清單有一顆不對，這個 repo 就什麼都不做
        plan: list[str] | None = None
        if pick is not None:
            plan = await self._pick_plan(repo, res, source_ref, pick)
            if plan is None:
                return

        if plan is not None:
            # 挑選模式的起點就是 origin/<stable>（見 `_release_repo`），沒有
            # 本機領先或 resume 要對齊，所以不走 `_reconcile_stable`
            res.head_before = await gitops.head_sha(repo.path)
            await self._release_pick(repo, project, res, tag, objective,
                                     cred, run, cancel, sign, values,
                                     source_ref, plan)
            return

        # 2. 本機穩定分支與 origin 對齊
        if not await self._reconcile_stable(repo, project, run, cancel, res,
                                            cred, source_ref, resume_head,
                                            sign):
            return
        res.head_before = await gitops.head_sha(repo.path)

        # 本機穩定分支領先 origin ＝ 有東西會被這次的 push 一起帶出去（補推、
        # 保留下來的非冗餘 commit、對齊時產生的合併，或合併後的推送）
        leftover = await gitops.count_commits(repo.path, f"origin/{stable}",
                                              "HEAD")
        ahead = await gitops.count_commits(repo.path, "HEAD", source_ref)
        if ahead == 0:
            # 🚨 這不是失敗：來源分支已經整個在穩定分支裡，沒有東西可併
            res.status = "skipped"
            res.reason = "release_nothing_to_merge"
            res.head_after = res.head_before
            landed = f"{source} 沒有 {stable} 以外的新 commit"
            res.detail = landed + "。"
            # 🚨 上一次「已併進本機但 push 失敗」的殘留：本機穩定分支領先
            # origin，來源分支卻已經整個在裡面，ahead 永遠是 0。不補推的話
            # 重試只會回報「沒東西可併」，那幾顆永遠到不了 origin
            if leftover > 0:
                err = await self._push_stable(repo, project, run, cancel, res,
                                              cred, sign)
                if err:
                    res.status = "failed"
                    res.reason = "release_push_failed"
                    res.detail = (f"{stable} 在本機領先 origin {leftover} 顆"
                                  f"（上次沒推上去），補推失敗：{err}")
                    return
                landed = (f"{stable} 在本機領先 origin {leftover} 顆"
                          "（上次沒推上去），已補推")
                res.status = "ok"
                res.reason = ""
                res.detail = landed + "。"
                if not tag:
                    return
                if not await self._release_tag(repo, project, res, tag,
                                               values, objective, cred,
                                               landed):
                    res.status = "failed"
                    return
                res.detail = f"{landed}，已打 tag {tag}。"
                return
            if not tag:
                return
            # 穩定分支的 HEAD 已經包含來源分支了 ⇒ tag 照打。沒有東西可併
            # 不代表這個週期不需要一個指得回去的名字
            if await self._release_tag(repo, project, res, tag, values,
                                       objective, cred, landed):
                res.reason = "release_nothing_to_merge"
                res.detail = f"{landed}，已打 tag {tag}。"
            else:
                res.status = "failed"
            return
        commits = await gitops.log_oneline(repo.path, "HEAD", source_ref)

        method = project.release.merge_method
        message = render_template(project.release.merge_message, values)
        ff_note = ""
        if method == "ff_only":
            merged = await gitops.merge_ff_only(repo.path, source_ref, sign)
            if not merged.ok:
                # 快轉不了（穩定分支自己前進過）不再放棄：退回簽章 merge
                # commit 照樣上板，並把「為什麼不是快轉」註記在結果裡
                restored = await gitops.restore_head(repo.path,
                                                     res.head_before)
                if not restored:
                    res.reason = "release_merge_failed"
                    res.detail = (f"{source} 沒辦法快轉進 {stable}，退回合併"
                                  "前還原失敗：" + (merged.err or merged.out)
                                  + self._restore_warning(res.head_before))
                    return
                ff_note = (f"merge_method 是 ff_only，但 {source} 無法快轉進 "
                           f"{stable}，已退回簽章 merge commit 上板")
                method = "merge"
        if method != "ff_only":
            step = await self._merge_into_head(
                repo, project, run, cancel, theirs=source_ref,
                message=message, squash=method == "squash",
                purpose=f"把來源分支 {source} 合進穩定分支 {stable}",
                restore_to=res.head_before, sign=sign)
            if not step.ok:
                res.reason = ("release_merge_failed"
                              if step.reason == "merge_failed"
                              else "release_merge_conflict")
                res.detail = f"合併失敗，已還原 {stable}：{step.detail}"
                if step.conflicts:
                    res.detail += ("\n    - 衝突檔案："
                                   + "、".join(step.conflicts[:20]))
                if not step.restored:
                    res.detail += self._restore_warning(res.head_before)
                return
            if step.agent:
                res.actions.append(step.agent)
        if ff_note:
            res.actions.append(ff_note)
            res.detail = ff_note + "。"
        res.head_after = await gitops.head_sha(repo.path)
        res.commits = commits

        err = await self._push_stable(repo, project, run, cancel, res, cred,
                                      sign)
        if err:
            res.reason = "release_push_failed"
            res.detail = f"已在本機併進 {stable}，但 git push 失敗：{err}"
            return
        if not tag:
            res.status = "ok"
            return
        if await self._release_tag(repo, project, res, tag, values, objective,
                                   cred, f"已併進 {stable} 並推送"):
            res.status = "ok"

    # ---------- 挑選上版（spec.mode == "pick"）----------

    async def _pick_plan(self, repo: ProjectConfig, res: RepoReleaseResult,
                         source_ref: str, commits: list) -> list[str] | None:
        """事前驗證要撿的清單，回**依來源分支拓樸序**排好的完整 sha 清單。

        🚨 任何一條不過就回 ``None``、原因寫進 ``res``，這個 repo 什麼都不動：
        清單為空；格式不是完整 sha 或 repo 裡沒有這顆；不是來源分支的祖先；
        是 merge commit（撿 merge 要指定 parent，這裡不替人猜）。
        順序**在當下從 git 取**（`rev-list --topo-order --reverse`），不信
        spec 給的順序——它不具意義。
        """
        path = repo.path
        wanted: list[str] = []
        bad: list[str] = []
        for raw in commits:
            sha = str(raw or "").strip().lower()
            if not _PICK_SHA_RE.match(sha):
                bad.append(str(raw)[:40])
            elif sha not in wanted:
                wanted.append(sha)
        if bad:
            res.reason = "release_pick_commit_invalid"
            res.detail = ("挑選清單裡有不是完整 sha 的項目，沒有上板："
                          + "、".join(bad[:10]))
            return None
        if not wanted:
            res.reason = "release_pick_empty"
            res.detail = "挑選清單是空的，沒有上板。"
            return None
        missing: list[str] = []
        outside: list[str] = []
        merges: list[str] = []
        for sha in wanted:
            if await gitops.rev_parse(path, sha) != sha:
                missing.append(sha[:8])
            elif not await gitops.is_ancestor(path, sha, source_ref):
                outside.append(sha[:8])
            elif len(await gitops.commit_parents(path, sha)) > 1:
                merges.append(sha[:8])
        for reason, items, text in (
                ("release_pick_commit_missing", missing,
                 "repo 裡找不到這幾顆 commit"),
                ("release_pick_not_in_source", outside,
                 f"這幾顆不是來源分支 {res.source} 的祖先"),
                ("release_pick_merge_commit", merges,
                 "這幾顆是 merge commit，不能挑選")):
            if items:
                res.reason = reason
                res.detail = f"{text}，沒有上板：{'、'.join(items[:10])}"
                return None
        listed = await gitops.rev_list(path, "--topo-order", "--reverse",
                                       source_ref)
        if listed is None:
            res.reason = "release_pick_order_failed"
            res.detail = (f"算不出 {res.source} 的 commit 順序"
                          "（git rev-list 失敗），沒有上板。")
            return None
        want = set(wanted)
        ordered = [s.lower() for s in listed if s.lower() in want]
        if len(ordered) != len(wanted):
            res.reason = "release_pick_order_failed"
            res.detail = "來源分支的歷史裡排不齊要撿的 commit，沒有上板。"
            return None
        return ordered

    async def _restore_pick(self, path, before: str) -> bool:
        """cherry-pick 的任何失敗路徑：收掉 cherry-pick 狀態並把 HEAD 硬退回
        ``before``（**所有**已撿的都退掉，這個 repo 什麼都不推），回有沒有
        確實乾淨地回去。"""
        await gitops.cherry_pick_abort(path)
        restored = await gitops.restore_head(path, before)
        return restored and not await gitops.cherry_pick_in_progress(path)

    async def _verify_resolved_pick(self, path, pre: str,
                                    sha: str) -> list[str]:
        """agent 收工後、``--continue`` 之前的機械驗證，回不過的項目。

        agent 只該解檔與 `git add`：還停在這次 cherry-pick 裡、HEAD 沒動、
        沒有未解的衝突、工作樹沒有未暫存或未追蹤的東西、索引裡沒有新帶進來
        的衝突標記。
        """
        problems: list[str] = []
        if not await gitops.cherry_pick_in_progress(path):
            problems.append("cherry-pick 已經不在進行中（agent 自己 commit、"
                            "abort 或 skip 了）")
        if await gitops.head_sha(path) != pre:
            problems.append("HEAD 被動過")
        left = await gitops.conflicted_files(path)
        if left:
            problems.append("還有未解的衝突：" + "、".join(left[:10]))
        loose = await gitops.unstaged_entries(path)
        if loose:
            problems.append(f"有未暫存或未追蹤的變更（{len(loose)} 項："
                            + "、".join(loose[:5]) + "）")
        marked = await gitops.introduced_staged_conflict_markers(
            path, [pre, sha])
        if marked:
            problems.append("追蹤檔內有衝突標記：" + "、".join(marked[:10]))
        return problems

    async def _verify_picked_commit(self, path, pre: str,
                                    sha: str) -> list[str]:
        """撿完一顆之後：HEAD 是新的一顆、單一 parent 是撿之前的 HEAD、訊息
        帶 ``-x`` 的出處行、repo 開了簽章時有簽章。"""
        problems: list[str] = []
        head = await gitops.head_sha(path)
        if head == pre:
            problems.append("HEAD 沒動（沒有產生 commit）")
            return problems
        if await gitops.commit_parents(path) != [pre]:
            problems.append("新 commit 的 parent 不是撿之前的 HEAD")
        message = await gitops.git(path, "log", "-1", "--format=%B", "HEAD")
        if f"(cherry picked from commit {sha})" not in message.out:
            problems.append("commit 訊息沒有 cherry-pick 出處行（-x）")
        if (await gitops.signing_enabled(path)
                and not await gitops.commit_is_signed(path)):
            problems.append("commit 沒有簽章")
        return problems

    async def _release_pick(self, repo: ProjectConfig,
                            project: WorkspaceConfig, res: RepoReleaseResult,
                            tag: str, objective: str, cred: list[str],
                            run: dict, cancel: asyncio.Event,
                            sign: list[str], values: dict, source_ref: str,
                            ordered: list[str]) -> None:
        """挑選上版：把 ``ordered``（已驗證、拓樸序）一顆顆 `cherry-pick -x`
        到暫存 worktree 的 HEAD，全部撿完才推、才打 tag。

        🚨 任何一顆失敗（衝突 agent 沒解完、驗證不過、簽章失敗…）整個 repo
        退回撿之前的 HEAD、什麼都不推。

        已經在起點上的不再撿但算進 ``picked``：起點是祖先的、或起點到
        merge-base 之後的歷史裡有 ``(cherry picked from commit <sha>)`` 指到
        它的——「撿完但 push 失敗，之後重按」時 resume_head 上已經有它們，
        再撿會變空 commit 或重複。內容已經在穩定分支上的空 cherry-pick 以
        `--skip` 收掉，不產生空 commit，同樣算已撿。
        """
        stable, source = res.stable, res.source
        path = repo.path
        head0 = res.head_before
        want = set(ordered)

        async def fail(reason: str, detail: str,
                       conflicts: list[str] | None = None) -> None:
            restored = await self._restore_pick(path, head0)
            res.reason = reason
            res.detail = f"挑選失敗，已還原 {stable}、沒有推送：{detail}"
            if conflicts:
                res.detail += ("\n    - 衝突檔案："
                               + "、".join(conflicts[:20]))
            if not restored:
                res.detail += self._restore_warning(head0)
            res.head_after = ""

        # 起點是 origin/<stable>：已在起點上的（祖先、出處行對得上而且內容
        # 對得上、或內容已經在）不再撿但算進 picked
        present: list[str] = []
        todo: list[str] = []
        for sha in ordered:
            state = await self._already_picked(path, "HEAD", sha)
            if state is None:
                res.reason = "release_pick_scan_failed"
                res.detail = (f"讀不出 {stable} 上 {sha[:8]} 是不是已經撿過"
                              "（git 失敗），沒有上板。")
                return
            (present if state else todo).append(sha)

        # 🚨 同名 tag：在撿任何 commit、推任何東西之前先查 origin。已存在而
        # 使用者沒有確認過移動（move_tag）就整個 repo 失敗、origin 完全不動
        remote_tag = ""  # origin 上這個 tag 目前指到的 commit（空＝不存在）
        if tag:
            exists = await gitops.remote_tag_exists(path, tag, cred)
            if exists is None:
                return await fail("release_tag_check_failed",
                                  f"查不到 origin 的 tag {tag}（網路？）")
            if exists:
                remote_tag = await gitops.remote_tag_target(
                    path, tag, cred) or ""
                at_result = bool(remote_tag) and not todo and remote_tag == head0
                if not at_result and not res.move_tag:
                    return await fail(
                        "release_tag_exists",
                        f"tag {tag} 已經在 origin 上（指在 "
                        f"{(remote_tag or '?')[:8]}），沒有上板。重新上板時"
                        "選擇移動 tag 或換一個名稱")

        emptied: list[str] = []
        for sha in todo:
            pre = await gitops.head_sha(path)
            step = await gitops.cherry_pick(path, sha, sign)
            if step.ok:
                problems = await self._verify_picked_commit(path, pre, sha)
                if problems:
                    return await fail(
                        "release_pick_failed",
                        f"cherry-pick {sha[:8]} 後驗證不過：" + "；".join(problems))
                continue
            if not await gitops.cherry_pick_in_progress(path):
                return await fail(
                    "release_pick_failed",
                    f"cherry-pick {sha[:8]} 失敗：{step.err or step.out}")
            conflicts = await gitops.conflicted_files(path)
            if not conflicts:
                # 沒有衝突卻停下來：內容已經在穩定分支（空的結果）才收，
                # 其他原因（簽章、hook）一律當失敗
                if await gitops.index_matches_head(path):
                    if await self._skip_empty_pick(path, pre, sign):
                        emptied.append(sha)
                        continue
                return await fail(
                    "release_pick_failed",
                    f"cherry-pick {sha[:8]} 失敗：{step.err or step.out}")
            agent_ok, why = await self._run_conflict_agent(
                repo, project, run, cancel, theirs=sha, message="",
                squash=False,
                purpose=(f"把來源分支 {source} 的 commit {sha[:8]} "
                         f"cherry-pick 進穩定分支 {stable}"),
                pre=pre, conflicts=conflicts, pick=True)
            if not agent_ok:
                return await fail("release_pick_conflict",
                                  f"{sha[:8]} 撞衝突，解衝突 agent 沒有完成："
                                  f"{why}", conflicts)
            problems = await self._verify_resolved_pick(path, pre, sha)
            if problems:
                return await fail(
                    "release_pick_conflict",
                    f"{sha[:8]} 撞衝突，agent 解完但機械驗證不過："
                    + "；".join(problems), conflicts)
            if await gitops.index_matches_head(path):
                # 解完之後整顆變成空的（內容其實已經在了）
                if not await self._skip_empty_pick(path, pre, sign):
                    return await fail(
                        "release_pick_failed",
                        f"{sha[:8]} 解衝突後是空的，但 --skip 失敗")
                emptied.append(sha)
                res.actions.append(
                    f"agent 解 {sha[:8]} 的衝突後內容已在 {stable}，略過")
                continue
            cont = await gitops.cherry_pick_continue(path, sign)
            if not cont.ok:
                return await fail(
                    "release_pick_failed",
                    f"{sha[:8]} 解完衝突後 cherry-pick --continue 失敗："
                    f"{cont.err or cont.out}", conflicts)
            problems = await self._verify_picked_commit(path, pre, sha)
            if problems:
                return await fail(
                    "release_pick_failed",
                    f"{sha[:8]} 解完衝突後驗證不過：" + "；".join(problems),
                    conflicts)
            res.actions.append(
                f"agent 解衝突（cherry-pick {sha[:8]}）：commit "
                f"{(await gitops.head_sha(path))[:8]}，衝突檔案 "
                + "、".join(conflicts[:20]))
        for sha in emptied:
            res.actions.append(
                f"cherry-pick {sha[:8]} 的內容已在 {stable}（空的結果），"
                "沒有產生 commit，視為已撿")

        head = await gitops.head_sha(path)
        moved = head != head0
        if moved:
            # 🚨 推送前再驗一次：origin/<stable>..HEAD 之間的每一顆都必須是
            # 這次清單某顆的 cherry-pick（出處行對得上），否則不推
            rng = await gitops.range_commits(path, f"origin/{stable}", "HEAD")
            foreign = (None if rng is None
                       else gitops.foreign_in_range(rng, want))
            if foreign is None or foreign:
                return await fail(
                    "release_pick_foreign_commits",
                    "推送範圍裡有不是這次挑選的 commit："
                    + ("讀不出範圍（git 失敗）" if foreign is None
                       else "、".join(foreign[:10])))
        notes: list[str] = []
        done_new = len(todo) - len(emptied)
        if done_new:
            notes.append(f"撿了 {done_new} 顆")
        if present:
            notes.append(f"{len(present)} 顆已在 {stable} 上而略過")
        if emptied:
            notes.append(f"{len(emptied)} 顆內容已在而略過")
        summary = "、".join(notes) or "沒有要撿的"
        if not moved:
            # 🚨 不是失敗：要撿的全都已經在穩定分支上（與整支合併的
            # release_nothing_to_merge 同一個語意，tag 照打）
            res.status = "skipped"
            res.reason = "release_nothing_to_merge"
            res.head_after = head0
            res.picked = list(ordered)
            landed = f"挑選的 {len(ordered)} 顆都已在 {stable}（{summary}）"
            res.detail = landed + "。"
            if not tag:
                return
            if await self._pick_tag(repo, project, res, tag, values, objective,
                                    cred, landed, remote_tag):
                res.detail = f"{landed}，{self._pick_tag_text(res, tag)}。"
            else:
                res.status = "failed"
            return
        res.head_after = head
        if moved:
            res.commits = await gitops.log_oneline(path, head0, "HEAD")
        err = await self._push_stable(repo, project, run, cancel, res, cred,
                                      sign)
        if err:
            res.reason = "release_push_failed"
            res.detail = (f"已在本機撿進 {stable}（{summary}），但 git push "
                          f"失敗：{err}")
            return
        # 推上穩定分支了：picked 從這裡起算數（之後 tag 的失敗不改變它）
        res.picked = list(ordered)
        landed = f"已撿進 {stable} 並推送（{summary}）"
        res.detail = landed + "。"
        if not tag:
            res.status = "ok"
            return
        if await self._pick_tag(repo, project, res, tag, values, objective,
                                cred, landed, remote_tag):
            res.status = "ok"
            res.detail = f"{landed}，{self._pick_tag_text(res, tag)}。"

    @staticmethod
    def _pick_tag_text(res: RepoReleaseResult, tag: str) -> str:
        return (f"tag {tag} 已指在本次結果" if res.tag_at_result
                else f"已移動 tag {tag}" if res.tag_moved
                else f"已打 tag {tag}")

    async def _pick_tag(self, repo: ProjectConfig, project: WorkspaceConfig,
                        res: RepoReleaseResult, tag: str, values: dict,
                        objective: str, cred: list[str], landed: str,
                        remote_tag: str) -> bool:
        """挑選模式的 tag。``remote_tag`` 是事前查到、origin 上這個 tag 指到
        的 commit（空＝origin 沒有）。

        - origin 沒有：與整支合併相同（`_release_tag`）。
        - origin 有、而且已經指在這次結果：什麼都不做。
        - origin 有、指在別處：只有 ``move_tag`` 確認過才會走到這裡（事前
          檢查已擋掉其餘）；本機 ``tag -f``、只強推這一個 ``refs/tags/<tag>``。
        """
        if not remote_tag:
            return await self._release_tag(repo, project, res, tag, values,
                                           objective, cred, landed)
        head = await gitops.rev_parse(repo.path, "HEAD")
        if remote_tag == head:
            res.tag = tag
            res.tag_at_result = True
            return True
        if not res.move_tag:
            # 事前檢查已擋過；這裡是第二道，絕不在沒確認時強推
            res.reason = "release_tag_exists"
            res.detail = f"{landed}，但 tag {tag} 已存在，沒有移動。"
            return False
        message = render_template(project.release.tag_message,
                                  values) or objective
        tagged = await gitops.tag_annotated(
            repo.path, tag, message, self._signing_args(), force=True)
        if not tagged.ok:
            res.reason = "release_tag_failed"
            res.detail = (f"{landed}，但移動 tag 失敗："
                          f"{tagged.err or tagged.out}")
            return False
        pushed = await gitops.push_tag_force(repo.path, tag, cred)
        if not pushed.ok:
            res.tag = tag
            res.reason = "release_tag_push_failed"
            res.detail = (f"{landed}，tag {tag} 在本機移動了，但強推 tag 失敗："
                          f"{pushed.err or pushed.out}")
            return False
        res.tag = tag
        res.tag_moved = True
        res.actions.append(
            f"已把 tag {tag} 從 {remote_tag[:8]} 移到 {head[:8]}"
            "（使用者確認過移動 tag，只強推這一個 tag）")
        return True

    async def _already_picked(self, path, target: str,
                              sha: str) -> bool | None:
        """``sha`` 這顆的內容是不是已經在 ``target`` 上。git 答不出來回 ``None``
        （呼叫端當失敗）。

        三種算數：它本身是 ``target`` 的祖先；``target`` 的歷史裡有一顆
        **最後一行出處**指到它、而且 patch-id 與它相同（出處行可以被訊息
        內文偽造，所以光有出處行不算）；或把它撿到 ``target`` 上不會改任何
        東西（內容已經在）。
        """
        if await gitops.is_ancestor(path, sha, target):
            return True
        pickers = await gitops.pickers_of(path, target, sha)
        if pickers is None:
            return None
        if pickers:
            mine = await gitops.patch_id(path, sha)
            if mine:
                for other in pickers:
                    if await gitops.patch_id(path, other) == mine:
                        return True
        return await gitops.pick_is_noop(path, target, sha)

    async def _skip_empty_pick(self, path, pre: str,
                               sign: list[str]) -> bool:
        """停在空結果的 cherry-pick：`--skip` 收掉。成功＝狀態乾淨、HEAD 沒動。

        不用 `--empty=drop`：那要 git 2.45，舊版會整條指令報錯。`--skip`
        從 2.23 就有，而「空」由呼叫端先驗（無衝突、索引與工作樹等於 HEAD）。
        """
        skipped = await gitops.cherry_pick_skip(path, sign)
        return (skipped.ok
                and not await gitops.cherry_pick_in_progress(path)
                and await gitops.head_sha(path) == pre
                and not await gitops.status_porcelain(path))

    @staticmethod
    def _restore_warning(expected: str) -> str:
        return (f"\n    - ⚠️ 還原失敗：HEAD 沒有確實回到 {expected[:8] or '?'}"
                "，或還留著合併狀態／未提交變更，請人工檢查這個 repo。")

    async def _clear_merge_state(self, repo: ProjectConfig,
                                 res: RepoReleaseResult) -> None:
        """離開 repo 之前保證沒有 MERGE_HEAD／CHERRY_PICK_HEAD（每一條離開
        路徑都走這裡）。"""
        if await gitops.merge_in_progress(repo.path):
            await gitops.merge_abort(repo.path)
            if await gitops.merge_in_progress(repo.path):
                res.detail = (res.detail + "\n" if res.detail else "") + (
                    "⚠️ 離開時 repo 仍停在合併狀態（merge --abort 沒收掉），"
                    "請人工處理。")
        if await gitops.cherry_pick_in_progress(repo.path):
            await gitops.cherry_pick_abort(repo.path)
            if await gitops.cherry_pick_in_progress(repo.path):
                res.detail = (res.detail + "\n" if res.detail else "") + (
                    "⚠️ 離開時 repo 仍停在 cherry-pick 狀態（cherry-pick "
                    "--abort 沒收掉），請人工處理。")

    async def _heal_diverged_source(self, repo: ProjectConfig,
                                    project: WorkspaceConfig, run: dict,
                                    cancel: asyncio.Event,
                                    res: RepoReleaseResult, resolved,
                                    sign: list[str]) -> str:
        """來源分支本機與 origin 分岔：把 origin 併進本機那一顆，回合併結果的 sha。

        做法是在**分離 HEAD**上合併（暫時的合併結果），再切回穩定分支：
        本機的來源分支不動（人的開發分支不該被上板偷偷多一顆 commit），也不
        推送；那顆結果只被穩定分支的合併拿去當 source_ref。失敗回空字串，
        原因已寫進 ``res``。
        """
        source, stable = res.source, res.stable
        start = await gitops.head_sha(repo.path)
        co = await gitops.checkout_detach(repo.path, resolved.local_sha)
        if not co.ok:
            res.reason = "release_source_merge_failed"
            res.detail = (f"{source} 的本機與 origin 已分岔，切不到本機那一顆"
                          f"做合併：{co.err or co.out}")
            return ""
        merged_sha = ""
        step = None
        back_failed = ""
        try:
            step = await self._merge_into_head(
                repo, project, run, cancel, theirs=resolved.remote_sha,
                message=f"Merge remote-tracking branch 'origin/{source}' "
                        f"into {source}",
                squash=False,
                purpose=f"來源分支 {source} 的本機與 origin 分岔，"
                        f"把 origin/{source} 併進本機 {source}（暫時結果，"
                        "不會推送）",
                restore_to=resolved.local_sha, sign=sign)
            if step.ok:
                merged_sha = step.head
        finally:
            back = await gitops.checkout_detach(repo.path, start)
            if not back.ok:
                back_failed = (f"⚠️ 切回 {stable} 的起點失敗："
                               f"{back.err or back.out}")
                merged_sha = ""
        if not merged_sha:
            res.reason = "release_source_merge_failed"
            why = (step.detail if step is not None and not step.ok
                   else back_failed)
            res.detail = (
                f"{source} 的本機與 origin 已分岔（本機 "
                f"{resolved.local_sha[:8]}、origin/{source} "
                f"{resolved.remote_sha[:8]}），自動合併失敗，沒有上板：{why}")
            if step is not None and step.conflicts:
                res.detail += ("\n    - 衝突檔案："
                               + "、".join(step.conflicts[:20]))
            if step is not None and not step.restored:
                res.detail += self._restore_warning(resolved.local_sha)
            if back_failed and why != back_failed:
                res.detail += "\n    - " + back_failed
            return ""
        res.actions.append(
            f"來源分支 {source} 的本機與 origin 分岔，已自動合併 "
            f"origin/{source}，用暫時結果 {merged_sha[:8]} 上板"
            f"（本機 {source} 沒動、不推送）")
        if step.agent:
            res.actions.append(step.agent)
        return merged_sha

    async def _reconcile_stable(self, repo: ProjectConfig,
                                project: WorkspaceConfig, run: dict,
                                cancel: asyncio.Event,
                                res: RepoReleaseResult, cred: list[str],
                                source_ref: str, resume_head: str,
                                sign: list[str]) -> bool:
        """本機穩定分支與 origin/<stable> 對齊。成功回 True，失敗寫 ``res`` 回 False。

        - 落後：快轉。
        - 只領先且 HEAD 就是 ``resume_head``：上次這個週期沒推上去的成果，
          保留（補推）。
        - 其餘（分岔，或領先卻不能證明出處）：先把本機存成備份 ref，再看
          ``<stable> ^origin/<stable> ^<source_ref> --no-merges``——
          - 空：本機獨有的全是已經在來源分支裡的內容（例如簽章逾時留下的殘留
            merge commit），``reset --hard origin/<stable>`` 重建。
          - 非空：有來源分支沒有的內容。只領先時沒有東西要合，原樣保留、
            隨上板一併推送；分岔時以 origin 為基礎把本機那一邊併進來
            （衝突交給解衝突 agent），失敗才還原並以失敗收場。
        """
        stable, source = res.stable, res.source
        path = repo.path
        origin = f"origin/{stable}"
        if not await gitops.ref_exists(path, origin):
            return True
        local = await gitops.head_sha(path)
        remote = await gitops.rev_parse(path, origin)
        if local == remote:
            return True
        if await gitops.is_ancestor(path, local, remote):
            # 暫存 worktree 是分離 HEAD，沒有分支可 pull；fetch 已在上板開頭做過
            pulled = await gitops.merge_ff_only(path, origin, sign)
            if not pulled.ok:
                res.reason = "release_pull_failed"
                res.detail = (f"快轉到 origin/{stable} 失敗："
                              f"{pulled.err or pulled.out}")
                return False
            return True
        ahead_only = await gitops.is_ancestor(path, remote, local)
        if ahead_only and resume_head and local == resume_head:
            return True

        def fail(detail: str) -> bool:
            res.reason = "release_stable_reconcile_failed"
            res.detail = detail
            return False

        backup = await gitops.backup_ref(path, stable, local)
        if not backup:
            return fail(f"本機 {stable} 與 origin 不一致，但備份 ref 建不起來，"
                        "沒有動本機。")
        unique = await gitops.rev_list(path, local, f"^{remote}",
                                       f"^{source_ref}", "--no-merges")
        total = await gitops.rev_list(path, local, f"^{remote}")
        if unique is None or total is None:
            return fail(f"本機 {stable} 與 origin 不一致，但 git rev-list "
                        f"算不出差異，沒有動本機（備份 ref {backup}）。")
        if not unique:
            reset = await gitops.reset_hard(path, remote)
            if not reset.ok or await gitops.head_sha(path) != remote:
                await gitops.restore_head(path, local)
                return fail(f"本機 {stable} 重建自 origin 失敗："
                            f"{reset.err or reset.out}（備份 ref {backup}）")
            res.actions.append(
                f"本機穩定分支重建自 origin，捨棄本機 {len(total)} 顆 commit"
                f"（內容皆已在 {source}）（備份 ref {backup}）")
            return True
        listed = "；".join(await gitops.commit_subjects(path, unique))
        if ahead_only:
            res.actions.append(
                f"本機 {stable} 領先 origin {len(total)} 顆，其中 "
                f"{len(unique)} 顆內容不在 {source}（{listed}），已保留並隨"
                f"這次上板一起推送（備份 ref {backup}）")
            return True
        reset = await gitops.reset_hard(path, remote)
        step = None
        if reset.ok:
            step = await self._merge_into_head(
                repo, project, run, cancel, theirs=local,
                message=f"Merge local {stable} into {origin}",
                squash=False,
                purpose=f"本機 {stable} 與 {origin} 分岔，本機有 "
                        f"{len(unique)} 顆內容不在 {source}；以 {origin} "
                        "為基礎把本機那一邊併進來",
                restore_to=local, sign=sign)
        if step is None or not step.ok:
            restored = await gitops.restore_head(path, local)
            why = (step.detail if step is not None
                   else f"reset --hard {origin} 失敗：{reset.err or reset.out}")
            detail = (f"本機 {stable} 與 {origin} 分岔，本機獨有 "
                      f"{len(unique)} 顆內容不在 {source}（{listed}），"
                      f"自動合併失敗，已還原本機（備份 ref {backup}）：{why}")
            if step is not None and step.conflicts:
                detail += ("\n    - 衝突檔案："
                           + "、".join(step.conflicts[:20]))
            if not restored or (step is not None and not step.restored):
                detail += self._restore_warning(local)
            return fail(detail)
        res.actions.append(
            f"本機 {stable} 與 origin 分岔，已自動合併（本機獨有 "
            f"{len(unique)} 顆內容不在 {source}：{listed}；合併結果 "
            f"{step.head[:8]}；備份 ref {backup}）")
        if step.agent:
            res.actions.append(step.agent)
        return True

    @staticmethod
    def _is_non_fast_forward(text: str) -> bool:
        """push 被拒是不是因為 origin 比本機新（可以 fetch 合併後重推）。

        遠端 hook 擋下（`remote rejected`）重推也一樣會被擋，不算。
        """
        low = (text or "").lower()
        if "remote rejected" in low:
            return False
        return any(key in low for key in (
            "non-fast-forward", "fetch first",
            "tip of your current branch is behind"))

    async def _push_stable(self, repo: ProjectConfig,
                           project: WorkspaceConfig, run: dict,
                           cancel: asyncio.Event, res: RepoReleaseResult,
                           cred: list[str], sign: list[str]) -> str:
        """推穩定分支。成功回空字串，失敗回錯誤文字。

        被拒（origin 在這段時間前進了）時 fetch、把 origin/<stable> 合進本機
        （衝突交給解衝突 agent）再推，最多 ``PUSH_ATTEMPTS`` 次。每次合併後
        ``res.head_after`` 跟著更新：推失敗時 Hub 記下的就是這一顆。
        """
        stable = res.stable
        last = ""
        for attempt in range(1, PUSH_ATTEMPTS + 1):
            pushed = await gitops.push_head(repo.path, stable, cred)
            if pushed.ok:
                if attempt > 1:
                    res.actions.append(
                        f"push 被拒後 fetch 並合併 origin/{stable}，"
                        f"重試後成功（共推送 {attempt} 次）")
                return ""
            last = pushed.err or pushed.out
            if not self._is_non_fast_forward(last):
                return last
            if attempt == PUSH_ATTEMPTS:
                break
            fetched = await gitops.fetch_origin(repo.path, cred)
            if not fetched.ok:
                return (f"push 被拒，重抓 origin 也失敗："
                        f"{fetched.err or fetched.out}")
            err = await self._integrate_origin(repo, project, run, cancel, res,
                                               sign)
            if err:
                return err
        return f"推送 {PUSH_ATTEMPTS} 次都被拒（origin 一直在前進）：{last}"

    async def _integrate_origin(self, repo: ProjectConfig,
                                project: WorkspaceConfig, run: dict,
                                cancel: asyncio.Event,
                                res: RepoReleaseResult,
                                sign: list[str]) -> str:
        """push 被拒之後把 origin/<stable> 併進本機。成功回空字串。"""
        path, stable = repo.path, res.stable
        origin = f"origin/{stable}"
        local = await gitops.head_sha(path)
        remote = await gitops.rev_parse(path, origin)
        if not remote or local == remote or await gitops.is_ancestor(
                path, remote, local):
            return ""
        if await gitops.is_ancestor(path, local, remote):
            ff = await gitops.merge_ff_only(path, origin, sign)
            if not ff.ok:
                return f"push 被拒後快轉到 {origin} 失敗：{ff.err or ff.out}"
            res.head_after = await gitops.head_sha(path)
            res.actions.append(f"push 被拒，已快轉到 {origin}（"
                               f"{res.head_after[:8]}）")
            return ""
        step = await self._merge_into_head(
            repo, project, run, cancel, theirs=remote,
            message=f"Merge remote-tracking branch '{origin}' into {stable}",
            squash=False,
            purpose=f"push 被拒（origin 在上板途中前進了），"
                    f"把 {origin} 併進本機 {stable}",
            restore_to=local, sign=sign)
        if not step.ok:
            return (f"push 被拒後自動合併 {origin} 失敗，已還原到推送前："
                    f"{step.detail}"
                    + ("" if step.restored else self._restore_warning(local))
                    + ("\n    - 衝突檔案：" + "、".join(step.conflicts[:20])
                       if step.conflicts else ""))
        res.head_after = step.head
        res.actions.append(
            f"push 被拒，已自動合併 {origin}（合併結果 {step.head[:8]}）")
        if step.agent:
            res.actions.append(step.agent)
        return ""

    async def _merge_into_head(self, repo: ProjectConfig,
                               project: WorkspaceConfig, run: dict,
                               cancel: asyncio.Event, *, theirs: str,
                               message: str, squash: bool, purpose: str,
                               restore_to: str,
                               sign: list[str]) -> "MergeStep":
        """把 ``theirs`` 合進目前的 HEAD；撞衝突時派 agent 解。

        🚨 任何一條失敗路徑（merge／commit 失敗或逾時、agent 失敗、被取消、
        機械驗證不過）都在 finally 裡 ``reset --hard`` 回 ``restore_to`` 並驗證
        HEAD 確實回去。只靠 `merge --abort` 不夠：commit 已經產生（例如簽章
        逾時才被殺）時它沒有東西可收，那顆 commit 會殘留在本機分支上。
        """
        path = repo.path
        pre = await gitops.head_sha(path)
        step = MergeStep(False)
        ok = False
        try:
            if squash:
                merged = await gitops.merge_squash(path, theirs, sign)
                if merged.ok:
                    merged = await gitops.commit(path, message, sign)
            else:
                merged = await gitops.merge_no_ff(path, theirs, message, sign)
            if merged.ok:
                ok = True
                step.ok = True
                step.head = await gitops.head_sha(path)
                return step
            conflicts = await gitops.conflicted_files(path)
            step.conflicts = conflicts
            if not conflicts:
                step.reason = "merge_failed"
                step.detail = f"{merged.err or merged.out}"
                return step
            agent_ok, why = await self._run_conflict_agent(
                repo, project, run, cancel, theirs=theirs, message=message,
                squash=squash, purpose=purpose, pre=pre, conflicts=conflicts)
            if not agent_ok:
                step.reason = "agent_failed"
                step.detail = f"解衝突 agent 沒有完成：{why}"
                return step
            problems = await self._verify_resolved_merge(
                path, pre, theirs, squash, conflicts)
            if problems:
                step.reason = "verify_failed"
                step.detail = ("agent 解完衝突，但機械驗證不過："
                               + "；".join(problems))
                return step
            ok = True
            step.ok = True
            step.head = await gitops.head_sha(path)
            step.agent = (f"agent 解衝突（{purpose}）：commit "
                          f"{step.head[:8]}，衝突檔案 "
                          + "、".join(conflicts[:20]))
            return step
        finally:
            if not ok:
                step.restored = await gitops.restore_head(path, restore_to)

    async def _run_conflict_agent(self, repo: ProjectConfig,
                                  project: WorkspaceConfig, run: dict,
                                  cancel: asyncio.Event, *, theirs: str,
                                  message: str, squash: bool, purpose: str,
                                  pre: str, conflicts: list[str],
                                  pick: bool = False) -> tuple[bool, str]:
        """起解衝突 agent（cwd 是該 repo）。回 ``(正常收工, 沒收工的原因)``。

        ``pick``：撞的是 cherry-pick（``theirs`` 是那一顆的 sha）。用另一份
        prompt 與系統提示，agent 只解檔與 `git add`，`--continue` 是執行器的事。

        同一份工具白名單、wall clock、預算與
        `_child_env`（簽章環境）。取消與逾時都由 `_spawn` 殺進程，這裡只把
        原因講出來；還原由呼叫端的 finally 做。
        """
        run_id = run["id"]
        run_dir = self.cfg.runs_dir / run_id
        run_dir.mkdir(parents=True, exist_ok=True)
        # 解衝突 agent 的 cwd 是上板用的暫存 worktree（repo.path 已指向它），
        # 可寫範圍也只有它——使用者的真工作樹不在白名單裡
        self._write_run_files(run_dir, run, repo, project,
                              repo_roots=[repo.path])
        env = self._child_env(run, run_dir)
        branch = await gitops.current_branch(repo.path)
        fields = {
            "run_id": run_id, "kind": RELEASE_CONFLICT_KIND,
            "project": project.key, "repo": repo.name,
            "cwd": str(repo.path),
            "branch": (f"`{branch}`" if branch and branch != "HEAD"
                       else "分離 HEAD（暫時的合併，不要切換分支）"),
            "allowed_branches": "、".join(repo.allowed_branches),
            "purpose": purpose, "mode": "squash" if squash else "merge",
            "theirs": theirs, "pre_head": pre, "message": message,
            "conflicts": "\n".join(f"- `{name}`" for name in conflicts),
        }
        if pick:
            subject = await gitops.git(repo.path, "log", "-1", "--format=%s",
                                       theirs)
            fields["mode"] = "cherry-pick"
            fields["pick_subject"] = subject.out if subject.ok else ""
            fields["branch"] = "分離 HEAD（暫時的 cherry-pick，不要切換分支）"
        try:
            prompt = prompts.build(
                RELEASE_PICK_CONFLICT_TEMPLATE if pick
                else RELEASE_CONFLICT_KIND, fields, "", self.prompt_dir)
        except FileNotFoundError as exc:
            log.error("run %s 的解衝突模板讀不到：%s", run_id, exc)
            return False, f"模板讀不到（{exc}）"
        argv = self._argv(
            prompt,
            RELEASE_PICK_CONFLICT_CONTRACT if pick else RELEASE_CONFLICT_CONTRACT,
            project, run_dir, "", RELEASE_CONFLICT_KIND)
        watcher = StreamWatcher(
            project.context_soft_limit_tokens,
            rate_limit_threshold=self.cfg.rate_limit_retry_threshold,
            monotonic=self.monotonic, on_event=self.mark_activity)
        code, stop = await self._spawn(argv, repo.path, env, watcher,
                                       run_dir, project.wall_clock_seconds,
                                       cancel)
        state = watcher.state
        self.context_peak = max(self.context_peak, state.peak_context_tokens)
        self._record_usage(run_id, state)
        if stop == "cancelled":
            return False, "收到取消"
        if stop == "wall_clock":
            return False, f"超過 wall clock（{project.wall_clock_seconds:g} 秒）"
        if code != 0 or state.is_error:
            return False, f"沒有正常收工（exit {code}）"
        return True, ""

    async def _verify_resolved_merge(self, path, pre: str, theirs: str,
                                     squash: bool,
                                     conflicts: list[str]) -> list[str]:
        """agent 收工後的機械驗證，回「不過的項目」（空清單＝全過）。

        1. 沒有 MERGE_HEAD；2. 工作樹乾淨；3. 追蹤檔沒有這次新帶進來的衝突
        標記；4. HEAD 是這次合併的 commit：merge 模式兩個 parent 正好是
        合併前的 HEAD 與 ``theirs``；squash 模式單一 parent 是合併前的 HEAD，
        而且 ``theirs`` 相對共同祖先改過的檔案（衝突檔除外）都有進到 HEAD；
        5. repo 開了 ``commit.gpgsign`` 時 commit 要有簽章。
        """
        problems: list[str] = []
        if await gitops.merge_in_progress(path):
            problems.append("還留著 MERGE_HEAD（合併沒有完成）")
        dirty = await gitops.status_porcelain(path)
        if dirty:
            problems.append(f"工作樹不乾淨（{len(dirty)} 項："
                            + "、".join(d.strip() for d in dirty[:5]) + "）")
        head = await gitops.head_sha(path)
        if head == pre:
            problems.append("沒有產生合併 commit（HEAD 沒動）")
            return problems
        theirs_sha = await gitops.rev_parse(path, theirs)
        parents = await gitops.commit_parents(path)
        if squash:
            if parents != [pre]:
                problems.append("squash commit 的 parent 不是單一一顆合併前的 HEAD")
            else:
                base = await gitops.merge_base(path, pre, theirs_sha)
                missing = []
                for name in await gitops.changed_paths(path, base or pre,
                                                       theirs_sha):
                    if name in conflicts:
                        continue
                    pre_blob = await gitops.blob_id(path, pre, name)
                    theirs_blob = await gitops.blob_id(path, theirs_sha, name)
                    if (theirs_blob != pre_blob
                            and await gitops.blob_id(path, head, name)
                            == pre_blob):
                        missing.append(name)
                if missing:
                    problems.append("來源分支的變更沒有進到 commit："
                                    + "、".join(missing[:10]))
        elif parents != [pre, theirs_sha]:
            problems.append(
                "HEAD 不是這次合併的 merge commit（parent 應為合併前的 HEAD "
                f"{pre[:8]} 與 {theirs_sha[:8]}，實際 "
                f"{'、'.join(p[:8] for p in parents) or '無'}）")
        marked = await gitops.introduced_conflict_markers(path,
                                                          [pre, theirs_sha])
        if marked:
            problems.append("追蹤檔內有衝突標記：" + "、".join(marked[:10]))
        if (await gitops.signing_enabled(path)
                and not await gitops.commit_is_signed(path)):
            problems.append("commit 沒有簽章")
        return problems

    async def _release_tag(self, repo: ProjectConfig,
                           project: WorkspaceConfig, res: RepoReleaseResult,
                           tag: str, values: dict, objective: str,
                           cred: list[str], landed: str) -> bool:
        """打 tag 並推 tag。成功回 ``True``，失敗把原因寫進 ``res`` 回 False。

        ``landed`` 是「git 這邊已經做完什麼」的一句話：tag 的失敗要**如實**
        寫出穩定分支被動過了沒，只報「失敗」的話，看報告的人會以為什麼都
        沒發生。
        """
        if await gitops.tag_exists(repo.path, tag):
            # 已存在且指向現在的 HEAD ＝ 上次打了但沒推成（或整個已完成）：
            # 不重打、只補推（對 origin 已有的同一顆是 no-op）。指到別處才
            # 是真的撞名
            head = await gitops.rev_parse(repo.path, "HEAD")
            if not head or await gitops.rev_parse(repo.path, tag) != head:
                res.reason = "release_tag_exists"
                res.detail = f"{landed}，但 tag {tag} 早就存在，沒有重打。"
                return False
        else:
            tag_message = render_template(
                project.release.tag_message, values) or objective
            tagged = await gitops.tag_annotated(
                repo.path, tag, tag_message, self._signing_args())
            if not tagged.ok:
                res.reason = "release_tag_failed"
                res.detail = (f"{landed}，但打 tag 失敗："
                              f"{tagged.err or tagged.out}")
                return False
        tag_pushed = await gitops.push_ref(repo.path, tag, cred)
        if not tag_pushed.ok:
            res.tag = tag
            res.reason = "release_tag_push_failed"
            res.detail = (f"{landed}，tag {tag} 也打了，但推 tag 失敗："
                          f"{tag_pushed.err or tag_pushed.out}")
            return False
        res.tag = tag
        return True

    # ---------- claude run ----------

    async def _sync_worktree(self, repo) -> str:
        """派工前把常駐工作樹更新到最新，回一句要寫進收工摘要的 note。

        run 之間共用同一份工作樹，不先同步的話 agent 會在上一輪留下的舊基礎
        上動工。幾種情況各自有代價，所以分開處理：

        - 工作樹髒：**不 pull**。別人（或上一輪）未提交的東西比「最新」重要，
          照常執行，只在摘要裡講清楚這一輪沒同步。
        - fetch 失敗：多半是網路，不值得擋掉整筆 run。
        - 不能快轉但確實分岔（本機領先又落後）：自動 merge upstream。上一輪
          在本機 commit 了、runner 不會自動推送，別人又推了新的上去，就會
          走到這裡。merge commit 與 agent 的 commit 走同一套簽章
          （`_signing_args`），不繞過 hooks。**失敗**（衝突、hook、簽章…）就
          `merge --abort` 還原到原 HEAD，再以 `sync_not_fast_forward` 失敗。
        - 其他原因的快轉失敗：維持失敗，往下跑等於在錯的基礎上做事。訊息
          照實際的領先／落後講（`_sync_failure`）。
        """
        dirty = await gitops.status_porcelain(repo.path)
        if dirty:
            return "工作樹有未提交變更，未同步遠端。"
        if not await gitops.has_upstream(repo.path):
            return "目前分支沒有 upstream，未同步遠端。"
        fetched = await gitops.fetch(repo.path)
        if not fetched.ok:
            log.warning("同步 %s 時 fetch 失敗：%s", repo.name,
                        fetched.err or fetched.out)
            return "fetch 失敗，於本機現況執行。"
        pulled = await gitops.pull_ff(repo.path)
        if pulled.ok:
            return pulled.summary
        counts = await gitops.ahead_behind(repo.path)
        if counts is None or counts[0] <= 0 or counts[1] <= 0:
            raise _SyncBlocked(
                f"{_sync_failure(counts)}\n"
                f"git merge --ff-only：{_tail(pulled.summary)}")
        ahead, behind = counts
        merged = await gitops.merge_upstream(repo.path, self._signing_args())
        if not merged.ok:
            detail = _tail(merged.summary)
            raise _SyncBlocked(
                f"分支與遠端分岔（本機 {ahead} 顆未推送、遠端新增 {behind} "
                "顆），自動合併失敗，請先手動處理。\n"
                + ("" if merged.restored
                   else "⚠️ 還原合併前狀態也失敗，工作樹可能不乾淨。\n")
                + f"git merge：{detail}")
        head = await gitops.short_head(repo.path)
        return (f"分支與遠端分岔，已自動合併遠端 {behind} 顆（本機 {ahead} "
                f"顆未推送），合併後 HEAD {head}。")

    async def _claude_run(self, run: dict, project: WorkspaceConfig, repo,
                          cancel: asyncio.Event,
                          sync_keys: list[str] | None = None) -> RunOutcome:
        run_id = run["id"]
        run_dir = self.cfg.runs_dir / run_id
        run_dir.mkdir(parents=True, exist_ok=True)
        # 一次派工可以動專案底下**每一個** repo（主工作目錄仍是被選中的那個），
        # 所以分支檢查、同步與快照都要對全部做：只顧主 repo 的話，另一個 repo
        # 會在沒有檢查、沒有同步、也沒有人記得它動過什麼的狀態下被改
        repos = project_repos(project, repo)
        branches: dict[str, str] = {}
        for item in repos:
            branch = await gitops.current_branch(item.path)
            branches[item.name] = branch
            if not item.allows(branch):
                outcome = RunOutcome(
                    "failed", reason="branch_not_allowed",
                    result=f"{item.name} 目前在分支「{branch}」，不在允許清單裡。"
                           f"允許的分支：{'、'.join(item.allowed_branches)}。")
                await self._report(run_id, outcome)
                return outcome
        branch = branches[repo.name]

        # 🚨 同步要在快照**之前**：pull／merge 帶進來的變更不是 agent 改的，
        # 先拍快照的話那些檔案會被算進「這一輪動了什麼」
        sync_notes: dict[str, str] = {}

        async def _sync_all() -> str:
            """全部 repo 同步一輪。回傳空字串或要收場的失敗說明。"""
            for item in repos:
                try:
                    sync_notes[item.name] = await self._sync_worktree(item)
                except _SyncBlocked as exc:
                    return (f"{item.name}：{exc}" if len(repos) > 1
                            else str(exc))
            return ""

        # `sync_keys` 有值 ＝ 這筆 run 不排整筆的 repo 鎖（房間關掉了單一寫入
        # 者限制），但**同步這一段仍然要獨佔**：兩筆同時 fetch／merge 同一份
        # 工作樹會對撞。拿完就放，claude 進程照樣並行。等這一段
        # 不回報 running（通常只有幾秒，報了反而多一筆雜訊），但 log 要留得到
        if sync_keys:
            if any(self.locks.is_held(k) for k in set(sync_keys)):
                log.info("run %s 等 repo 鎖以完成派工前同步（並行模式）", run_id)
            async with self.locks.hold(sync_keys, run_id=short_id(run_id),
                                       timeout=project.wall_clock_seconds):
                detail = await _sync_all()
        else:
            detail = await _sync_all()
        if detail:
            outcome = RunOutcome("failed", reason="sync_not_fast_forward",
                                 result=detail)
            await self._report(run_id, outcome)
            return outcome

        before = {item.name: await gitops.snapshot(item.path)
                  for item in repos}
        # investigate 才有留言權；票號名單由 Hub 領單回的卡標題與簡述決定，
        # 這一筆 run 之後不會再變（guard.json 與 allowedTools 都用這一份）
        jira_keys = (extract_jira_keys(run.get("card_title") or "",
                                       run.get("brief") or "")
                     if run.get("kind") == INVESTIGATE_KIND else [])
        fields = {
            "run_id": run_id, "room_id": run.get("room_id", ""),
            "kind": run["kind"], "project": project.key,
            "ref": run.get("ref", ""), "repo": repo.name,
            "cwd": str(repo.path), "branch": branch,
            "allowed_branches": "、".join(repo.allowed_branches),
            "repos_block": prompts.repos_block([
                {"name": item.name, "path": str(item.path),
                 "branch": branches[item.name],
                 "allowed_branches": list(item.allowed_branches),
                 "primary": item.name == repo.name}
                for item in repos]),
            "repo_names": "、".join(item.name for item in repos),
            "skills_block": prompts.skills_block(
                project.skills_for(run["kind"])),
            "primary_skill_block": prompts.primary_skill_block(
                project.primary_skill),
            "livetest_block": prompts.livetest_block(
                project.allow_browser_livetest),
            # 要問人時問誰（Hub 領單時算好，stage／ticket／investigate 才有）
            "ask_human_block": prompts.ask_human_block(
                run.get("ask_human")),
            "jira_comment_block": prompts.jira_comment_block(
                jira_keys, run.get("jira_comments_posted") or [],
                run_id=run_id, ref=run.get("ref", ""),
                draft_dir=(run_dir / DOWNLOADS_DIR_NAME).as_posix()),
        }
        prompt = prompts.build(run["kind"], fields, run.get("brief", ""),
                               self.prompt_dir)
        contract = prompts.build_contract(fields, self.prompt_dir)
        self._write_run_files(run_dir, run, repo, project,
                              jira_comment_keys=jira_keys)
        env = self._child_env(run, run_dir)

        # 等 repo 鎖時已經報過一次 running（`_on_wait`）：這裡再報 spawn
        # 會是 running→running 且 reason 不在 Hub 的同狀態白名單裡，
        # 送出去只換一句無害但誤導人的 409 警告
        # 開跑前看一眼 acli 的登入方式（只告警、不擋；附註沿用 running 回報）
        acli_note = await acli_auth_warning(env)
        if not self._pre_reported_running:
            # 並行寫入時附註要帶一句：面板上只看得到回報，看不到執行器的 log，
            # 而「這筆 run 沒有獨佔工作樹」是看結果的人需要知道的前提
            note = ("" if single_writer(run) or run["kind"] not in WRITE_KINDS
                    else PARALLEL_WRITE_NOTE)
            if acli_note:
                note = f"{note} {acli_note}".strip()
            await self._report(run_id, RunOutcome("running", reason="spawn",
                                                  result=note))

        resume: str = ""
        backoffs = list(self.cfg.backoff_minutes)
        attempt = 0
        mcp_attempt = 0
        # 最後一次 bridge 探測的附註。重試耗盡時的收工附註要帶這句，不然只
        # 看得到「pending」，看不到「為什麼」（探測到的 import 錯誤、連線
        # 被拒等）——見 09/21 run 57c3ae48 的除錯
        last_mcp_probe = ""
        outcome = RunOutcome("failed", reason="never_ran")
        while True:
            # 每一輪（含退避後的 --resume）重新起算：剛起的進程還沒吐東西，
            # 不該立刻被上一輪的沉默判成停滯
            self.mark_activity()
            # chatroom 開場沒連上時由這個事件把子進程叫停。每一輪一個新的：
            # 上一輪立過的旗子不能讓這一輪一起跑就被判死
            mcp_not_ready = asyncio.Event()
            watcher = StreamWatcher(
                project.context_soft_limit_tokens,
                on_soft_limit=lambda n, d=run_dir: self._raise_handoff(d, n),
                rate_limit_threshold=self.cfg.rate_limit_retry_threshold,
                monotonic=self.monotonic,
                on_event=self.mark_activity,
                on_init_mcp=lambda servers, ev=mcp_not_ready, rid=run_id:
                    self._check_init_mcp(servers, ev, rid))
            argv = self._argv(prompt, contract, project, run_dir,
                              resume, run["kind"], jira_keys)
            code, stop_reason = await self._spawn(argv, repo.path, env,
                                                  watcher, run_dir,
                                                  project.wall_clock_seconds,
                                                  cancel, mcp_not_ready)
            state = watcher.state
            self.context_peak = max(self.context_peak,
                                    state.peak_context_tokens)
            self.turns = state.num_turns
            self._record_usage(run_id, state)
            if (stop_reason == "mcp_not_ready"
                    and mcp_attempt < self.cfg.mcp_retries
                    and not cancel.is_set()):
                mcp_attempt += 1
                wait_seconds = self._mcp_backoff(mcp_attempt)
                probe = await self._probe_bridge(env)
                last_mcp_probe = probe
                # 🚨 reason 一定要落在 Hub 的同狀態白名單（`stalled`／
                # `resumed`）：這裡是 running→running 的同狀態回報，帶別的
                # reason（曾經是 `mcp_retry_N`）一律撞 409 run_bad_transition
                # （實測 09/20 run 5ba6caa5、09/21 run 57c3ae48）。回報本身
                # 無害（`hub.report` 早就把這種 409 當成已套用），但每次重試
                # 都在 log 裡留一則看起來像失敗的警告，混淆了真正的根因
                # ——重試細節照樣寫在 result 裡，房裡看得到
                await self._report(run_id, RunOutcome(
                    "running", reason="resumed",
                    result=f"chatroom MCP 開場未連上"
                           f"（{self._mcp_status_text(state)}），"
                           f"{wait_seconds:g} 秒後重起，"
                           f"第 {mcp_attempt} 次重試。{probe}"))
                await self.sleep(wait_seconds)
                if cancel.is_set():
                    outcome = RunOutcome("cancelled",
                                         reason="cancel_requested",
                                         result="等待 chatroom MCP 期間收到取消。")
                    break
                # 重起是**全新的一輪**：上一輪連房都沒進，沒有值得續的 session
                resume = ""
                continue
            outcome = self._classify(state, code, stop_reason, run_dir,
                                     watcher.rate_limited)
            after = {item.name: await gitops.snapshot(item.path)
                     for item in repos}
            outcome.result = self._compose_result(state, run_dir, before,
                                                  after, sync_notes)
            # 契約 C3：終局回報帶結構化的 git 欄位。單一那組是主工作目錄
            # （舊 Hub 只讀它）；`repos` 是工作區每個 repo 各一格——一輪可以
            # 在好幾個 repo 各做 commit，Hub 用它逐 repo 算上板候選
            outcome.git = {
                "repo": repo.name,
                "branch": after[repo.name].branch,
                "head_before": before[repo.name].head,
                "head_after": after[repo.name].head,
                "repos": [{"repo": item.name,
                           "branch": after[item.name].branch,
                           "head_before": before[item.name].head,
                           "head_after": after[item.name].head}
                          for item in repos]}
            await self._attach_commits(outcome.git["repos"], repos)
            if outcome.reason == MCP_UNAVAILABLE_REASON:
                outcome.result = (
                    f"chatroom MCP 在 {mcp_attempt + 1} 次嘗試內都沒有連上"
                    f"（{self._mcp_status_text(state)}）。"
                    "進房是這筆 run 的前置條件——沒有進房就讀不到卡與階段素材，"
                    "整輪只會是盲做，因此已中止，沒有執行任何工作。"
                    # pending 多半是 bridge 冷啟動比 MCP 逾時慢，跟「進房被拒」
                    # 是兩回事：join 403 發生在 agent 自己呼叫 chatroom_join
                    # 的那一步，早於這裡看到的 init 快照，這裡探不到那句話。
                    # 能帶出來的只有 bridge 起得來起不來——一樣要講，不然只
                    # 看得到 pending，看不到「為什麼」
                    + (f"（{last_mcp_probe}）" if last_mcp_probe else "")
                    + "\n\n" + outcome.result)
            if outcome.reason != "rate_limit" or not backoffs:
                break
            wait_minutes = backoffs.pop(0)
            attempt += 1
            await self._report(run_id, RunOutcome(
                "limited", reason=f"rate_limit_backoff_{wait_minutes}m",
                result=f"已達額度上限，{wait_minutes} 分鐘後續跑，"
                       f"第 {attempt} 次退避。",
                claude_session_id=state.session_id))
            await self.sleep(wait_minutes * 60)
            if cancel.is_set():
                outcome = RunOutcome("cancelled", reason="cancel_requested",
                                     result="退避等待期間收到取消。")
                break
            resume = state.session_id
            await self._report(run_id, RunOutcome(
                "running", reason="resume_after_backoff",
                claude_session_id=state.session_id))

        if outcome.reason == "rate_limit":
            # 退避用完了還是撞牆：交給人類，不要無限續下去
            outcome = RunOutcome(
                "failed", reason="rate_limit_exhausted",
                result=outcome.result, usage=outcome.usage,
                claude_session_id=outcome.claude_session_id)
        await self._report(run_id, outcome)
        if outcome.runner_limit_reason and self.on_runner_limited:
            self.on_runner_limited(outcome.runner_limit_reason)
        return outcome

    async def _attach_commits(self, entries: list[dict], repos) -> None:
        """對 HEAD 變過的 repo 補上 ``commits``（每顆 commit 的追蹤，規格 5a）。

        **只多記資料**：任何失敗都只記 log、該 repo 不帶 ``commits``，絕不讓
        run 因此失敗或改變回報的其餘欄位。
        """
        paths = {item.name: item.path for item in repos}
        for entry in entries:
            before, after = entry.get("head_before"), entry.get("head_after")
            path = paths.get(entry.get("repo", ""))
            if not before or not after or before == after or path is None:
                continue
            try:
                found = await gitops.commits_between(path, before, after)
            except Exception as exc:  # noqa: BLE001 - 附帶資料不得拖垮 run
                log.warning("repo %s 取不到 commit 清單：%s",
                            entry.get("repo"), exc)
                continue
            if found is None:
                log.warning("repo %s 取不到 commit 清單（git 失敗）：%s..%s",
                            entry.get("repo"), before[:8], after[:8])
                continue
            entry.update(found)

    # ---------- 子進程 ----------

    def _argv(self, prompt: str, contract: str, project: WorkspaceConfig,
              run_dir: Path, resume: str, kind: str = "",
              jira_comment_keys: list[str] | None = None) -> list[str]:
        # 優先載入的 skill 不分 kind 都要授權，否則契約叫它就卡權限提示
        # Jira 附件腳本可能在 skill 目錄，也可能在專案的 repo 裡
        jira_roots = [*project.skill_dirs,
                      *(p.path for p in project.projects.values())]
        tools = allowed_tools(kind, self.cfg.extra_allowed_tools,
                              project.all_skills_for(kind),
                              self.cfg.allowed_mcp_servers, jira_roots,
                              jira_comment_keys,
                              run_dir / DOWNLOADS_DIR_NAME)
        denied = kind_disallowed_tools(kind, self.cfg.allowed_mcp_servers,
                                       self.cfg.extra_allowed_tools)
        argv = list(self.cfg.claude_bin) + [
            "-p", prompt,
            # stream-json **必須配 --verbose**，否則 CLI 直接 exit 1
            "--output-format", "stream-json", "--verbose",
            "--permission-mode", "auto",
            # 見 BASE_ALLOWED_TOOLS：`auto` 不會自動放行 MCP 工具
            "--allowedTools", ",".join(tools),
            "--model", project.model,
            "--max-budget-usd", str(project.max_budget_usd),
            "--mcp-config", str(run_dir / "mcp.json"),
            "--settings", str(run_dir / "settings.json"),
            "--append-system-prompt", contract,
        ]
        for extra_dir in project.skill_dirs:
            # 專案的 skill 常常放在 cwd 的上一層（cwd 自己是子 repo，skill
            # 發現只往上找到 git root 就停）。`--add-dir` 進來的目錄其
            # `.claude/skills/` 會載入——沒有這一行，契約叫的 skill 根本不存在
            argv += ["--add-dir", str(extra_dir)]
        if denied:
            # 第二道：把連接器的工具從 context 移除。第一道是 settings 的
            # `deniedMcpServers`（伺服器根本不載入），見 KNOWN_CLAUDE_AI_SERVERS
            argv += ["--disallowedTools", ",".join(denied)]
        if project.max_turns > 0:
            # 預設不設：輪數不是硬限制，context 才是（config.DEFAULT_MAX_TURNS）
            argv += ["--max-turns", str(project.max_turns)]
        if resume:
            argv += ["--resume", resume]
        return argv

    def _child_env(self, run: dict, run_dir: Path) -> dict[str, str]:
        env = dict(os.environ)
        env.update({
            # 獨立設定目錄：不加就會載入使用者全域的 hooks（persona 注入等）
            "CLAUDE_CONFIG_DIR": str(self.cfg.claude_config_dir),
            "CHATROOM_URL": self.cfg.hub_url,
            "CHATROOM_TOKEN": self.cfg.agent_token,
            "CHATROOM_SESSION_KEY": f"claude-run-{run['id']}",
            # 名字留空＝讓 Hub 從名字池發一個名號。塞 `<label>-<run 短碼>`
            # 的話，房間成員列上顯示的就是一串 id；run 的識別本來就在
            # `participant.run_id`，不必靠名字帶。
            # **空字串是必要的**：不寫這一鍵會沿用執行器自己的
            # CHATROOM_DEFAULT_NAME（`env = dict(os.environ)`），run 會頂著
            # 執行器的代稱進房。bridge 的 .env 載入也只補「不在 env 裡」的鍵。
            "CHATROOM_DEFAULT_NAME": "",
            "CHATROOM_RUNNER_RUN_DIR": str(run_dir),
            "CHATROOM_DOWNLOAD_DIR": str(run_dir / DOWNLOADS_DIR_NAME),
        })
        if self.cfg.jira_env_file:
            # Jira 附件腳本讀的憑證檔（JIRA_EMAIL／JIRA_API_TOKEN 放在裡面）。
            # 只透傳檔案路徑，不把值放進環境；檔案本身列入守衛的保護路徑
            env["JIRA_ENV_FILE"] = self.cfg.jira_env_file
        # 子 claude 的執行旗標。放進程環境：啟動當下就在，不必依賴 run 的
        # settings.json `env` 何時套用。一律蓋掉執行器本身環境帶進來的同名值
        env.update(CHILD_CLAUDE_ENV)
        if self.cfg.mcp_startup_timeout_ms > 0:
            # MCP 伺服器的啟動／連線逾時（docs/en/mcp「Timeouts &
            # Performance」，單位毫秒，stdio 也適用）。第一道防線：bridge
            # 冷啟動比預設的等待久時，拉長等待比事後重起便宜
            env["MCP_TIMEOUT"] = str(self.cfg.mcp_startup_timeout_ms)
        is_release_fix = run.get("kind") == RELEASE_FIX_KIND
        helper = self.cfg.push_credential_helper_name
        env.update(self._git_credential_isolation(
            env, self._ssh_signing_config(),
            helper if is_release_fix else "",
            # release_fix 在「沿用使用者設定」的平台（helper 空）不能清空清單，
            # 否則它推送時一個 helper 都沒有
            inherit_helper=is_release_fix and not helper))
        return env

    def _ssh_signing_config(self) -> list[tuple[str, str]]:
        """暫時措施：run 的 commit 改用 SSH key 簽章。

        艾斯維爾外出期間 GPG passphrase 快取會過期，run 的 commit 會卡在
        pinentry。只在 `agent_signing_key` 有值時產生；清空即停用。本機 git
        設定與互動 session 不受影響。
        """
        if not self.cfg.agent_signing_key:
            return []
        pairs = [
            ("gpg.format", "ssh"),
            ("user.signingkey", self.cfg.agent_signing_key),
            ("gpg.ssh.program", self.cfg.ssh_keygen_program),
        ]
        if self.cfg.agent_allowed_signers:
            pairs.append(("gpg.ssh.allowedSignersFile",
                          self.cfg.agent_allowed_signers))
        return pairs

    @staticmethod
    def _git_credential_isolation(
            env: dict[str, str],
            extra: list[tuple[str, str]] | None = None,
            push_helper: str = "",
            inherit_helper: bool = False) -> dict[str, str]:
        """把推送憑證擋在 run 進程外（艾斯維爾裁決 09/16）。

        ``GIT_CONFIG_*`` 是**這個進程**的覆寫，本機 git 設定一個字都沒動：
        helper 清單被清空，run 裡的 push／fetch 對私有遠端拿不到憑證就失敗。
        再關掉終端提示與 askpass，否則它會停在一個沒有人能回答的問句上。

        ``extra`` 是要排在 ``credential.helper`` 之前的其他覆寫（SSH 簽章）。

        ``inherit_helper``：release_fix 在沒有指定 helper 的平台（Linux 預設）
        不清空 helper 清單，讓使用者既有的 git 設定照常生效。

        ``push_helper`` 只給 release_fix：它要自己 push 到穩定分支，所以把
        執行器的 helper 加回來；能推到哪裡由守衛限制（只有
        `HEAD:<穩定分支>` 與該次的 tag，見 guard.release_push）。

        ⚠️ 已經有別的 ``GIT_CONFIG_COUNT`` 用途時**接在後面**，不是覆蓋：
        直接寫 1 會把前面那幾條設定連號一起吃掉。
        """
        try:
            count = int(env.get("GIT_CONFIG_COUNT", "") or 0)
        except ValueError:
            count = 0
        count = max(count, 0)
        out: dict[str, str] = {}
        pairs = [*(extra or [])]
        if not inherit_helper:
            pairs.append(("credential.helper", push_helper))
        for key, value in pairs:
            out[f"GIT_CONFIG_KEY_{count}"] = key
            out[f"GIT_CONFIG_VALUE_{count}"] = value
            count += 1
        out.update({
            "GIT_CONFIG_COUNT": str(count),
            "GIT_TERMINAL_PROMPT": "0",
            "GIT_ASKPASS": str(ASKPASS_SCRIPT),
            "SSH_ASKPASS": str(ASKPASS_SCRIPT),
        })
        return out

    def _bridge_dir(self) -> Path:
        """bridge（`chatroom_mcp`）的模組路徑。run 的 mcp.json 也用同一份。"""
        return self.cfg.bridge_path or (
            Path(__file__).resolve().parents[2] / "bridge")

    def _mcp_backoff(self, attempt: int) -> float:
        """第 ``attempt`` 次重試前等幾秒。用完最後一段就一直沿用它。"""
        waits = [float(x) for x in self.cfg.mcp_retry_backoff_seconds]
        if not waits:
            return 0.0
        return waits[min(attempt, len(waits)) - 1]

    @staticmethod
    def _mcp_status_text(state) -> str:
        servers = state.mcp_servers or {}
        status = servers.get(REQUIRED_MCP_SERVER)
        if status is None:
            return f"init 事件裡沒有 {REQUIRED_MCP_SERVER}"
        return f"{REQUIRED_MCP_SERVER}：{status}"

    def _check_init_mcp(self, servers: dict[str, str],
                        event: asyncio.Event, run_id: str) -> None:
        """init 的 MCP 快照 ⇒ 這一輪還能不能跑。

        ``connected`` 以外的任何狀態（``pending``／``failed``／根本沒列出來）
        都當作不能跑：**開場沒連上就不會有第二個事件來更正**，而 agent 看到
        工具不在時會自己找路走，那條路上沒有卡、沒有房、也沒有人在看。
        """
        status = servers.get(REQUIRED_MCP_SERVER)
        if status == "connected":
            return
        log.warning("run %s：chatroom MCP 開場狀態為 %s，中止這一輪",
                    run_id, status or "（未列出）")
        event.set()

    async def _probe_bridge(self, env: dict) -> str:
        """重試前探一次 bridge 能不能 import。回一句要寫進回報的附註。

        探得過不代表下一輪一定連得上（那是啟動時序），但探不過就**確定**連不
        上——那時重試多少次都一樣，把原因寫出來比再等 30 秒有用。
        順帶把 bytecode 快取熱起來，下一次 import 會快一點。
        """
        probe_env = dict(env)
        probe_env["PYTHONPATH"] = str(self._bridge_dir())
        try:
            proc = await asyncio.create_subprocess_exec(
                sys.executable, "-c", "import chatroom_mcp",
                env=probe_env,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE, **no_window_kwargs(),
                **new_session_kwargs())
        except OSError as exc:
            return f"（bridge 探測起不來：{exc}）"
        try:
            _, err = await asyncio.wait_for(
                proc.communicate(), timeout=BRIDGE_PROBE_TIMEOUT_SECONDS)
        except asyncio.TimeoutError:
            kill_tree(proc.pid)
            return "（bridge 探測逾時）"
        if proc.returncode == 0:
            return ""
        detail = err.decode("utf-8", "replace").strip().splitlines()
        return f"（bridge 探測失敗：{detail[-1] if detail else proc.returncode}）"

    async def _spawn(self, argv: list[str], cwd: Path, env: dict,
                     watcher: StreamWatcher, run_dir: Path,
                     wall_clock: float,
                     cancel: asyncio.Event,
                     mcp_not_ready: asyncio.Event | None = None
                     ) -> tuple[int, str]:
        """起進程並逐行吃 stream。回 ``(exit_code, 停止原因)``。"""
        # 長效 token 每起一次進程就重讀一次：同一筆 run 的 --resume／MCP
        # 重試也吃得到人剛換上的 token。複製一份，不改呼叫端那份 env
        env = apply_oauth_token(dict(env), self.cfg.state_dir)
        proc = await asyncio.create_subprocess_exec(
            *argv, cwd=str(cwd), env=env,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
            limit=STREAM_LINE_LIMIT, **no_window_kwargs(),
            **new_session_kwargs())
        self.live_proc = proc
        # 每次起進程重新起算：上一輪（resume／重試）的失敗不能算到這一輪
        self.pump_error = ""
        pump = asyncio.create_task(self._pump(proc, watcher, run_dir))
        err_pump = asyncio.create_task(self._pump_stderr(proc, watcher))
        waiter = asyncio.create_task(proc.wait())
        canceller = asyncio.create_task(cancel.wait())
        # chatroom 開場沒連上時由這一條把進程叫停（見 REQUIRED_MCP_SERVER）
        mcp_waiter = (asyncio.create_task(mcp_not_ready.wait())
                      if mcp_not_ready is not None else None)
        stop = "exited"
        try:
            waits = {waiter, canceller, pump}
            if mcp_waiter is not None:
                waits.add(mcp_waiter)
            deadline = (time.monotonic() + wall_clock
                        if wall_clock > 0 else None)
            while True:
                done, _ = await asyncio.wait(
                    waits,
                    timeout=(max(0.0, deadline - time.monotonic())
                             if deadline is not None else None),
                    return_when=asyncio.FIRST_COMPLETED)
                if waiter in done:
                    break
                if canceller in done:
                    # 取消優先：人按了取消就是取消，即使 MCP 也沒連上
                    stop = "cancelled"
                elif mcp_waiter is not None and mcp_waiter in done:
                    stop = "mcp_not_ready"
                elif pump in done:
                    # pump 正常讀到 EOF 不代表要殺（進程可能還在收尾）；
                    # 但它丟了例外、或自己吞掉並記了 pump_error，就是
                    # 沒人在看 stream 了——不能讓進程自己睡到牆鐘上限
                    if pump.cancelled() or (
                            pump.exception() is None and not self.pump_error):
                        waits.discard(pump)
                        continue
                    stop = "pump_failed"
                else:
                    stop = "wall_clock"
                break
            if waiter not in done:
                kill_tree(proc.pid)
                try:
                    await asyncio.wait_for(waiter, timeout=30)
                except asyncio.TimeoutError:  # pragma: no cover
                    proc.kill()
                    await waiter
        finally:
            canceller.cancel()
            if mcp_waiter is not None:
                mcp_waiter.cancel()
            try:
                await asyncio.wait_for(pump, timeout=30)
            except (asyncio.TimeoutError, asyncio.CancelledError):
                # pragma: no cover - 讀不完就算了，狀態已經夠判斷
                pump.cancel()
            try:
                await asyncio.wait_for(err_pump, timeout=5)
            except (asyncio.TimeoutError, asyncio.CancelledError):
                # pragma: no cover - 同上
                err_pump.cancel()
            self.live_proc = None
        return proc.returncode or 0, stop

    async def _pump_stderr(self, proc, watcher: StreamWatcher) -> None:
        """stderr 逐行交給 watcher 看登入失效，**不落檔**。

        以前 stderr 開了 PIPE 卻沒人讀：CLI 的認證錯誤只印在這裡時看不到，
        印得多的話管線塞滿還會把子進程卡住。例外一律吞掉（理由同 `_pump`）。
        """
        try:
            while True:
                raw = await proc.stderr.readline()
                if not raw:
                    break
                watcher.feed_stderr(raw.decode("utf-8", "replace"))
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            log.warning("stderr 讀取中斷（%s）", exc.__class__.__name__)

    async def _pump(self, proc, watcher: StreamWatcher, run_dir: Path) -> None:
        """stdout 逐行進 watcher，同時原樣落檔（事後要有得看）。

        🚨 **這裡的例外一律吞掉並記錄**（2026-09-17 事故）：pump 是一個獨立的
        task，它丟出去的例外會把 `_spawn` 的 `wait_for` 一起帶走，整個執行任務
        死在半路——子進程還活著、Hub 上那筆 run 停在 running，而沒有任何人會去
        收它。讀不完的 stream 只代表「後面的事件看不到」，那比停屍好處理。
        """
        path = run_dir / "stream.jsonl"
        try:
            with path.open("a", encoding="utf-8") as fh:
                while True:
                    raw = await proc.stdout.readline()
                    if not raw:
                        break
                    line = raw.decode("utf-8", "replace")
                    fh.write(line if line.endswith("\n") else line + "\n")
                    fh.flush()
                    watcher.feed_line(line)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self.pump_error = f"{exc.__class__.__name__}: {exc}"
            log.error("stream 讀取中斷（%s）；後續事件不會被看到",
                      self.pump_error, exc_info=exc)

    def _raise_handoff(self, run_dir: Path, tokens: int) -> None:
        """立旗標。下一次工具呼叫會被 `PreToolUse` 擋下並要求交接（§5.4）。"""
        (run_dir / "handoff.flag").write_text(
            json.dumps({"context_tokens": tokens}, ensure_ascii=False),
            encoding="utf-8")

    # ---------- 判定與回報 ----------

    def _classify(self, state, code: int, stop_reason: str, run_dir: Path,
                  rate_limited: bool) -> RunOutcome:
        sid = state.session_id
        usage = dict(state.usage or {})
        usage.update({"total_cost_usd": state.total_cost_usd,
                      "num_turns": state.num_turns,
                      "context_peak_tokens": state.peak_context_tokens})
        if stop_reason == "cancelled":
            # 收尾請求逾時被硬殺的，理由要說得出是**哪一件事**把它殺掉的：
            # 都報 `cancel_requested` 的話，事後看到的是一筆「有人按了取消」，
            # 而實際上沒有人按過
            reason = ("soft_stop_timeout"
                      if (run_dir / SOFT_STOP_TIMEOUT_FLAG_NAME).exists()
                      else "cancel_requested")
            return RunOutcome("cancelled", reason=reason,
                              usage=usage, claude_session_id=sid)
        if stop_reason == "wall_clock":
            return RunOutcome("failed", reason="wall_clock", usage=usage,
                              claude_session_id=sid)
        if stop_reason == "pump_failed":
            return RunOutcome("failed",
                              reason=f"pump_failed: {self.pump_error}"
                                     if self.pump_error else "pump_failed",
                              usage=usage, claude_session_id=sid)
        if stop_reason == "mcp_not_ready":
            # 重試已經在 `_claude_run` 用完了；走到這裡就是前置條件不成立
            return RunOutcome("failed", reason=MCP_UNAVAILABLE_REASON,
                              usage=usage, claude_session_id=sid)
        failed = code != 0 or state.is_error or not state.saw_result
        if failed and state.login_expired:
            # 登入失效：這筆 failed，**整台也停收**（`runner_limit_reason`
            # 交給主迴圈）。不然佇列裡的票會一張接一張變成同樣的 failed
            return RunOutcome("failed", reason=LOGIN_EXPIRED_REASON,
                              usage=usage, claude_session_id=sid,
                              runner_limit_reason=LOGIN_EXPIRED_REASON)
        if state.weekly_limit:
            return RunOutcome("limited", reason="weekly_limit", usage=usage,
                              claude_session_id=sid,
                              runner_limit_reason="weekly_limit")
        if failed and (rate_limited
                       or state.subtype == "error_during_execution"
                       and state.rate_limit_retries > 0):
            return RunOutcome("limited", reason="rate_limit", usage=usage,
                              claude_session_id=sid)
        if (run_dir / "handoff.flag").exists():
            return RunOutcome("handoff", reason="context_soft_limit",
                              usage=usage, claude_session_id=sid)
        if state.subtype == "error_max_turns":
            return RunOutcome("failed", reason="max_turns", usage=usage,
                              claude_session_id=sid)
        if state.subtype == "error_max_budget_usd":
            return RunOutcome("failed", reason="max_budget_usd", usage=usage,
                              claude_session_id=sid)
        if failed:
            # 🚨 exit code 與 is_error 是主判準，subtype 只是補充：實測未登入時
            # subtype 仍是 success，只看它會把一個什麼都沒做的 run 標成完成
            reason = (state.subtype if state.subtype.startswith("error")
                      else f"exit_{code}")
            return RunOutcome("failed", reason=reason, usage=usage,
                              claude_session_id=sid)
        return RunOutcome("done", reason=state.subtype or "success",
                          usage=usage, claude_session_id=sid)

    def _compose_result(self, state, run_dir: Path,
                        before: dict[str, gitops.RepoSnapshot],
                        after: dict[str, gitops.RepoSnapshot],
                        sync_notes: dict[str, str] | None = None) -> str:
        """收工附註。``before``／``after`` 以 repo 名為 key，**主 repo 排第一**。

        單 repo 專案維持原本的平鋪格式；多 repo 時每個 repo 一節，只列有變動
        或有新 commit 的——全都沒動就只列主 repo，讓讀的人知道那一節不是漏掉。
        """
        sync_notes = dict(sync_notes or {})
        names = list(before)
        primary = names[0] if names else ""
        diffs = {name: gitops.diff_snapshots(before[name], after[name])
                 for name in names}
        lines = [state.result_text.strip()] if state.result_text.strip() else []
        if (run_dir / SOFT_STOP_FLAG_NAME).exists():
            # 擺在最前面：看報告的人要先知道這一份**不是做完才停的**，
            # 後面那些「沒做的事」才讀得出是被請下來的，不是漏掉的
            lines.insert(0, "（依收尾請求提前結束）")
        # 🚨 附註走 **markdown 條列**，不是逐行純文字：App 端用 GFM 算繪，
        # 單一個換行會被吃掉，整段附註在手機上黏成一條讀不出欄位的長句
        lines.append("")
        lines.append("— 執行器附註 —")
        lines.append("")
        lines.append(f"- turns：{state.num_turns}")
        lines.append(f"- 成本：${state.total_cost_usd:.4f}")
        lines.append(f"- context 峰值：{state.peak_context_tokens} tokens")
        if len(names) <= 1:
            lines.extend(_repo_diff_lines(diffs[primary], "- ") if primary
                         else [])
        else:
            shown = [name for name in names if _repo_touched(diffs[name])]
            if not shown:
                shown = [primary]
            for name in shown:
                lines.append(f"- {name}")
                lines.extend(_repo_diff_lines(diffs[name], "    - "))
        if state.pending_mcp_servers:
            lines.append("- 開場時未就緒的 MCP："
                         + "、".join(state.pending_mcp_servers))
        for name in names:
            note = sync_notes.get(name, "")
            if not note:
                continue
            # 同步的結果不跟著「有沒有變動」走：fetch 失敗或工作樹本來就髒的
            # repo 照樣要說出來，那正是「這一輪不是在最新的基礎上做的」
            label = "工作樹同步" if len(names) <= 1 else f"工作樹同步（{name}）"
            lines.append(f"- {label}：{note}")
        if (run_dir / "compacted").exists():
            lines.append("- 這一輪被自動壓縮過，摘要中前段的敘述是二手的。")
        tool_log = run_dir / "tool.log"
        if tool_log.exists():
            n = sum(1 for _ in tool_log.open(encoding="utf-8"))
            lines.append(f"- 工具呼叫 {n} 次，完整紀錄：`{tool_log}`")
        return "\n".join(lines).strip()[:8000]

    def _record_usage(self, run_id: str, state) -> None:
        if self.usage_store is None:
            return
        self.usage_store.record(run_id, state.total_tokens(),
                                state.total_cost_usd)

    async def _report(self, run_id: str, outcome: RunOutcome) -> bool:
        """回報狀態。**送不出去就落地**（審查 09/16）。

        🚨 一次 HubError 就放棄的話，那筆 run 的結果只存在於一個即將結束的
        process 的記憶體裡：房裡永遠停在 running，而本機一行紀錄都沒有。
        重試三次（退避 2／5 秒），還是不行就寫進 run 目錄，由下一次 heartbeat
        重送。
        """
        last: Exception | None = None
        for attempt in range(1, REPORT_ATTEMPTS + 1):
            try:
                await self.hub.report(
                    run_id, outcome.status, result=outcome.result,
                    reason=outcome.reason,
                    claude_session_id=outcome.claude_session_id,
                    usage=outcome.usage or None,
                    git=outcome.git or None)
                return True
            except HubError as exc:
                last = exc
                log.warning("run %s 回報 %s 失敗（第 %d 次）：%s", run_id,
                            outcome.status, attempt, exc)
                if attempt < REPORT_ATTEMPTS:
                    await self.sleep(REPORT_BACKOFF_SECONDS[attempt - 1])
        self._land_report(run_id, outcome, last)
        return False

    def _land_report(self, run_id: str, outcome: RunOutcome,
                     error: Exception | None) -> None:
        run_dir = self.cfg.runs_dir / run_id
        payload = {"run_id": run_id, "status": outcome.status,
                   "reason": outcome.reason, "result": outcome.result,
                   "claude_session_id": outcome.claude_session_id,
                   "usage": outcome.usage or None,
                   # 落地的回報補送時也要帶 git 欄位，不然重送回去的那一筆
                   # 會把 Hub 上的欄位洗成空的
                   "git": outcome.git or None,
                   "error": str(error) if error else ""}
        try:
            run_dir.mkdir(parents=True, exist_ok=True)
            (run_dir / REPORT_FAILED_NAME).write_text(
                json.dumps(payload, ensure_ascii=False, indent=2),
                encoding="utf-8")
        except OSError as exc:  # pragma: no cover - 連本機都寫不了就只剩 log
            log.error("run %s 的回報連落地都失敗：%s", run_id, exc)
            return
        log.error("run %s 的 %s 回報送不出去，已落地到 %s，等下一次 heartbeat "
                  "重送", run_id, outcome.status, run_dir / REPORT_FAILED_NAME)

    # ---------- run 目錄 ----------

    def _write_run_files(self, run_dir: Path, run: dict, repo,
                         project: WorkspaceConfig | None = None,
                         *, repo_roots: list[Path] | None = None,
                         release_push: dict | None = None,
                         jira_comment_keys: list[str] | None = None) -> None:
        python = sys.executable
        hook = str(HOOKS_DIR / "pretooluse.py")
        precompact = str(HOOKS_DIR / "precompact.py")
        denied_servers = denied_mcp_servers(self.cfg.allowed_mcp_servers,
                                            self.cfg.extra_allowed_tools)
        denied_tools = kind_disallowed_tools(
            str(run.get("kind") or ""), self.cfg.allowed_mcp_servers,
            self.cfg.extra_allowed_tools)
        settings = {
            # 關掉 commit 的 `Co-Authored-By` 署名尾註：它與使用者「commit 不得
            # 提及 Claude」的規則不符。另外觀察到歷史上被 auto 模式分類器擋下
            # 的 commit 都帶這條尾註，但因果未證實（與多段 `-m`、here-string
            # 的寫法高度重疊）
            "includeCoAuthoredBy": False,
            # 跟著登入進來的 claude.ai 連接器：預設拒絕。
            # `deniedMcpServers` 讓它們連載入都不載入，`permissions.deny`
            # 是萬一伺服器仍然到齊時的第二道。見 KNOWN_CLAUDE_AI_SERVERS
            "deniedMcpServers": denied_servers,
            "permissions": {"deny": denied_tools},
            "hooks": {
                "PreToolUse": [{
                    # ⚠️ 一定要含 PowerShell：Windows 上模型預設選它，
                    # 只擋 Bash 的話 `echo hi` 直接跑過去
                    "matcher": TOOL_MATCHER,
                    # timeout（秒）明設：預設是 600。Claude Code 的 hook 逾時
                    # 是**非阻斷**（不擋工具、照常走權限流程），所以守衛自己
                    # 有 25 秒的時限、到了就 exit 2；這個值是更外層的保險
                    "hooks": [{"type": "command", "timeout": HOOK_TIMEOUT_SECONDS,
                               "command": f'"{python}" "{hook}"'}],
                }],
                "PreCompact": [{
                    "matcher": "",
                    "hooks": [{"type": "command", "timeout": HOOK_TIMEOUT_SECONDS,
                               "command": f'"{python}" "{precompact}"'}],
                }],
            }
        }
        (run_dir / "settings.json").write_text(
            json.dumps(settings, ensure_ascii=False, indent=2),
            encoding="utf-8")

        bridge = self._bridge_dir()
        mcp = {"mcpServers": {"chatroom": {
            "command": python,
            "args": ["-m", "chatroom_mcp"],
            # 🚨 模組搜尋路徑走 env.PYTHONPATH，**不要靠 `cwd` 欄位**
            #（實測不生效，會 No module named chatroom_mcp）
            "env": {
                "PYTHONPATH": str(bridge),
                "CHATROOM_URL": self.cfg.hub_url,
                "CHATROOM_TOKEN": self.cfg.agent_token,
                "CHATROOM_SESSION_KEY": f"claude-run-{run['id']}",
                # 同 `_child_env`：留空讓 Hub 的名字池取名，不要把 run id
                # 當名字。這一鍵不能省——省掉會沿用外層的代稱
                "CHATROOM_DEFAULT_NAME": "",
                # 附件落在 run 目錄底下，不是 cwd。bridge 預設會寫
                # `./.chatroom/downloads/`，那個「.」是被派工的 repo
                "CHATROOM_DOWNLOAD_DIR": str(run_dir / DOWNLOADS_DIR_NAME),
                # 不帶這個 bridge 會落回 other，成員列顯示 OTHER
                "CHATROOM_AGENT_KIND": AGENT_KIND,
            },
        }}}
        # 允許清單勾到的全域伺服器（fff、mempal 這種）：定義原樣複製進來，
        # 不然 run 用的是執行器的設定目錄，那裡根本沒有它們。chatroom 永遠
        # 是上面那一份，不被全域同名的蓋掉
        for name, spec in global_mcp_definitions(
                self.cfg.allowed_mcp_servers, reserved=("chatroom",)).items():
            mcp["mcpServers"].setdefault(name, spec)
        (run_dir / "mcp.json").write_text(
            json.dumps(mcp, ensure_ascii=False, indent=2), encoding="utf-8")

        # 下載目錄先建起來：guard 的放行是比對路徑，但 bridge 要寫得進去
        downloads = run_dir / DOWNLOADS_DIR_NAME
        downloads.mkdir(parents=True, exist_ok=True)

        ctx = GuardContext(
            cwd=repo.path,
            # 專案底下所有 repo 都可以動，主工作目錄只是其中一個
            repo_roots=(list(repo_roots) if repo_roots
                        else [r.path for r in project_repos(project, repo)]
                        if project else [repo.path]),
            allowed_branches=list(repo.allowed_branches),
            allowed_domains=list(self.cfg.allowed_domains),
            protected_paths=[self.cfg.state_dir, self.cfg.claude_config_dir,
                             HOOKS_DIR.parent,
                             # SSH 簽章私鑰（暫時措施）：路徑經 GIT_CONFIG_*
                             # 交給了 run，Read／Write 要精確擋下
                             *([Path(self.cfg.agent_signing_key)]
                               if self.cfg.agent_signing_key else []),
                             # Jira 憑證檔：腳本自己讀，agent 不必也不該讀
                             *([Path(self.cfg.jira_env_file)]
                               if self.cfg.jira_env_file else [])],
            # run 目錄整個在 state_dir 底下，本來會被「執行器自己的目錄」擋掉。
            # 附件是 agent 自己要來的，讀得到才有意義——只鑿這一個洞
            downloads_dir=downloads,
            # 設定檔替這個專案放行的額外寫入目錄（skill 要求的產出落在 repo
            # 外面時）。敏感檔名的檢查照走
            extra_write_dirs=list(project.extra_write_dirs) if project
            else [],
            # 只有 release_fix 會帶：push／tag／merge 的放寬範圍
            release_push=dict(release_push or {}),
            # 起 claude 時 `--add-dir` 的 skill 目錄：它們底下的
            # `.claude/skills/` 可讀、可執行（寫入與其餘 .claude 照擋）
            skill_dirs=list(project.skill_dirs) if project else [],
            # investigate 的 acli 專用守衛（見 guard._check_acli）；
            # 其他 kind 這兩欄是預設值，行為不變
            investigate=run.get("kind") == INVESTIGATE_KIND,
            jira_comment_keys=list(jira_comment_keys or []),
            # stage run 的 commit 缺 `Chatroom-Card` 時只提醒、不擋
            stage_run=run.get("kind") == "stage",
        )
        (run_dir / "guard.json").write_text(
            json.dumps(ctx.to_dict(), ensure_ascii=False, indent=2),
            encoding="utf-8")
