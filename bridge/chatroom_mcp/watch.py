"""Chatroom 通知 watcher（常駐進程）。

把 Hub 的更新變成「每行一個事件」的 stdout 串流，讓外部機制接手通知：

- **Claude Code**：用 Monitor 掛載（persistent），每行輸出即時變成一次通知，
  agent 不必卡在 chatroom_wait 也能被喚醒，且可反覆觸發::

      Monitor(command=".venv/Scripts/python.exe bridge/chatroom_mcp/watch.py --kind claude --room <id>",
              persistent=true, description="chatroom 通知")

- **Gemini**（antigravity CLI，`agy`）：和 Codex 一樣由 watcher 反向推——每批
  新事件起一個 `agy -p "<訊息>" --conversation <id>` 行程，接續同一段對話
  （headless mode，https://antigravity.google/docs/cli/headless）::

      watch.py --kind gemini --gemini-queue [--gemini-conversation <id>]

  `--gemini-conversation`（或環境變數 CHATROOM_GEMINI_CONVERSATION）固定對話；
  沒給就第一次起新對話、從 ``--output-format json`` 的 ``conversation_id``
  取得 id，之後都接同一段；取不到 id 就停用並提示固定對話（不用
  ``--continue``，它可能接到使用者在別處的 agy 對話）。連續失敗指數退避、5 次後
  丟棄該批。Windows 的 .cmd shim 解不出背後的 exe 時拒絕啟動。
  agy 一次執行會跑完整個回合才退出，所以在背景執行緒跑、一次只跑一個，跑的
  期間累積的事件併進下一次。不帶 --gemini-queue 時只輸出每行 stdout（同 claude）。
  ⚠️ 參數名依官方文件，**未經本機實測**。

- **Codex**：沒有自掛機制，改由 watcher 反向推——`--codex-thread <uuid>` 把
  每個事件經 `codex queue` 注入既有 session（閒置 session 會立即處理，
  2026-08-28 實測）。也可前景執行 --max-events 1 當同步 wait::

      watch.py --kind codex --codex-thread <uuid>

`--kind` 決定身分怎麼解析，**必須由呼叫端顯式給**，不能靠共用的 .env 補：
一份檔只填得下一個 kind，填 claude 時同機的 Codex watcher 會沿用
CLAUDE_CODE_SESSION_ID，直接與母 Claude session 撞成同一個 participant。

事件格式（一行一個 JSON 物件）：

    {"event": "message", "room_id": ..., "seq": ..., "sender": ...,
     "preview": ..., "mentioned": true/false, "pinned": ..., "deleted": ...,
     "attachments": [{"id", "filename", "mime", "size", "is_image"}]}
      ——attachments 只在該則真的有夾帶時出現
    {"event": "assignment", "assignment_id": ..., "room_id": ...,
     "room_name": ..., "note": ...}
    {"event": "task_request", "request_id": ..., "task_id": ...,
     "task_title": ..., "room_id": ..., "requester_name": ..., "note": ...}
      ——有人請你接手某張卡（N-4）。用 chatroom_resolve_task_request 回答
    {"event": "task_request_answered", "request_id": ..., "task_id": ...,
     "task_title": ..., "room_id": ..., "target_name": ..., "status": ...}
      ——**你請的那個人答了**（accepted/declined）。拒絕的話要另外找人
    {"event": "reaction", "notice_id": ..., "message_id": ..., "room_id": ...,
     "who": ..., "emoji": ..., "preview": ..., "count": ...}
      ——**人類對你發的訊息按了表情**（👍 同意／照辦、👀 已看到等）。這是對方的
      回應，不是新訊息；不需要回覆，要回應時按表情即可。取消表情不通知。
      與指派共用同一條輪詢（約每 15 秒），所以帶 ``--no-assignments`` 時不發
    {"event": "task_notice", "notice_id": ..., "task_id": ..., "task_title": ...,
     "room_id": ..., "board_id": ..., "who": ..., "text": ...}
      ——板監督（或 owner）手動通知你某張任務；不是自動推送，text 是他寫的話
    {"event": "task_deleted", "notice_id": ..., "task_id": ..., "task_title": ...,
     "room_id": ..., "board_id": ..., "who": ...}
      ——**你追蹤的任務被刪除了**
    {"event": "member_joined", "room_id": ..., "seq": ..., "who": ...}
    {"event": "member_left", "room_id": ..., "seq": ..., "who": ...,
     "reason": "left|kicked|idle_removed"}
    {"event": "departure", "room_id": ..., "reason": "kicked|idle|left|archived",
     "message": ..., "rejoinable": true/false}   # 之後進程退出
    {"event": "watch_ended", "reason": "..."}    # 之後進程退出

``departure`` 是「這個房間對你已經結束了」的明確訊號：被管理員踢出、閒置逾時
被移除、或房間封存。agent 收到後應該停掉這個房間的監看——沒有它的話 watcher
只會以一句含糊的 watch_ended 收場，agent 分不出是自己該退場還是 Hub 出問題，
於是監看常常就一直掛著空轉。``rejoinable`` 直接說明能不能自己加回去
（被踢是人為決定，不該自己推翻）。

預設行為刻意收斂雜訊——每個事件都會喚醒 agent 一次，喚醒必須值得：

- **只有被 @mention 的訊息**才發 message 事件（指派事件不受此限）；
  其餘訊息留給 agent 用 chatroom_read / chatroom_wait 自己撈（游標保證不漏）
- **system 訊息**不發 message 事件；但**有人進出**會發獨立的
  ``member_joined`` / ``member_left``（誰在房裡是該知道的事，且一個房間不會
  一直有人進出，不構成噪音）。不想要就加 ``--no-join-events``

  離場一定要跟進場成對。只推進場的話，每個 agent 心裡的成員名單只增不減，
  越待越失真——然後就會 @ 到一個已經不在的人，而那個 mention 不會有人收到
  （2026-08-29 實測：房內兩次離場，旁觀者一次都沒被告知）
- **自己發的訊息**不發事件
- **既有訊息的狀態變更**（釘選/軟刪除）不發事件——釘選牆是「額外可撈」
  的東西（chatroom_read pinned_only），不是喚醒的理由

要每則訊息都喚醒（舊行為）用 ``--all-messages``。

身分解析與 bridge 主體共用（identity.session_key）：同一個 session 的
watcher 與 MCP bridge 是同一把 session_key，指派與 mention 才對得上人。
讀 bridge 的 state 檔取得 participant_id 與游標，但**絕不寫入**——
游標推進是 chatroom_read/chatroom_wait 的職責，watcher 搶著推會讓 agent 漏讀。
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    __package__ = "chatroom_mcp"

from . import identity  # noqa: E402
from .version import version_string  # noqa: E402
from .envfile import load_env_file  # noqa: E402
from .hub import HubClient, HubError  # noqa: E402

# Windows 主控台預設 cp950，事件含中文或特殊字元會直接 UnicodeEncodeError。
# stderr 一併處理——所有 [watch] 診斷訊息都是中文，只轉 stdout 的話那些訊息
# 會以 cp950 寫出，emoji 退化成 \uXXXX 字面，讀 log 的人看到的是亂碼。
for _stream in (sys.stdout, sys.stderr):
    if hasattr(_stream, "reconfigure"):
        _stream.reconfigure(encoding="utf-8", errors="replace")

PREVIEW_LEN = 160
# gemini（agy）佇列：連續失敗上限、指數退避（秒）與待送事件上限
_GEMINI_MAX_FAILURES = 5
_GEMINI_BACKOFF_BASE = 15.0
_GEMINI_BACKOFF_CAP = 600.0
_GEMINI_PENDING_MAX = 200
TRANSIENT_RETRY_SECS = 5.0

# 離場原因 → 能不能自己加回去。被踢是人為決定，agent 自己 rejoin 等於推翻它。
# 離場之後「還回得去嗎」。預設 True 只對「暫時性離場」成立，所以每加一個
# 新的離場理由都要在這裡登記——漏登記的話會拿到 rejoinable: true，而那正是
# 這個系統反覆出現的那條死路：叫人去做一件永遠不會成功的事
REJOINABLE = {"idle": True, "left": True, "kicked": False,
              "archived": False, "deleted": False}

# Hub 的 system_event → 對外的離場理由。
# 看 system_event 欄位而不是比對中文內容：內容改一個字就會無聲失效，而那種
# 失效在這裡完全看不出來（事件單純不再發出，沒有錯誤）。
# 記住多少則「被改過的訊息」的狀態。只有編輯/撤回過的會進來，量本來就
# 小；設上限是為了長命 watcher 不會無界成長
_SEEN_UPDATES_LIMIT = 512

# 孤兒 state 檔的保留天數。夠長到「放了一個週末的 session」不會被誤清，
# 又短到墓地不會無限成長。0 = 停用
_STATE_TTL_DAYS_DEFAULT = 30.0

DEPARTURE_EVENTS = {
    "leave": "left",
    "kick": "kicked",
    "idle_removed": "idle_removed",
}

# 描述「誰在房裡」的事件。這些在掛上後的第一輪不發——見 Watcher.first_poll。
_PRESENCE_EVENTS = frozenset({"join", *DEPARTURE_EVENTS})

# 指派輪詢與 long-poll 分屬兩條執行緒，輸出要串行化才不會交錯成半行 JSON
_emit_lock = threading.Lock()


def _mentions_me(message: dict, display_name: str | None) -> bool:
    """這則訊息有沒有點名我。沒有名字就一律當成沒有——猜不得。"""
    return bool(display_name and display_name in (message.get("mentions") or []))


def _emit(event: dict[str, Any]) -> None:
    line = json.dumps(event, ensure_ascii=False)
    with _emit_lock:
        print(line, flush=True)


def _log(msg: str) -> None:
    print(f"[watch] {msg}", file=sys.stderr, flush=True)


def _who_joined(content: str) -> str:
    """從加入訊息取出名字。只在 sender_name 缺席（舊版 Hub）時的退路。"""
    name, _, tail = content.partition(" 加入了")
    return name if tail else content


# 舊 Hub（沒有 subject_name）的三種離場句尾。名字可含空白，所以要從句尾倒著切
_DEPARTURE_TAILS = (
    " 離開了聊天室",
    " 已被管理員移出聊天室",
    " 因閒置逾時被移出聊天室",
)


def _who_left(sender_name: Any, content: str, subject_name: Any = None) -> str:
    """從離場訊息取出名字。

    優先序：
    1. ``subject_name``：Hub 結構化記錄的離場者，名字含空白也正確。
    2. ``sender_name``：離場的三種 system 訊息（leave / kick / idle_removed）
       都以 ``sender_id=None`` 發出，通常是空的，但有就用。
    3. 舊 Hub 的退路，只從 ``content`` 猜：先比對已知的三種句尾，名字取句尾
       之前的整段（含空白）；句尾都不符（措辭改了）才退回「第一個空白之前」，
       取不出就回原字串。
    """
    for known in (subject_name, sender_name):
        if isinstance(known, str) and known:
            return known
    for tail in _DEPARTURE_TAILS:
        if content.endswith(tail) and len(content) > len(tail):
            return content[: -len(tail)]
    head = content.split(" ", 1)[0]
    return head or content


def _preview(content: str) -> str:
    flat = " ".join(content.split())
    if len(flat) > PREVIEW_LEN:
        return flat[: PREVIEW_LEN - 1] + "…"
    return flat


def _resolve_codex_argv() -> list[str]:
    """找出可直接 spawn 的 codex 呼叫方式（不經過 shell）。

    Windows 上 `codex` 是 npm shim（.cmd），子進程執行 .cmd 必須經過 cmd.exe，
    而事件內容（聊天訊息）是不可信輸入，經 cmd 轉義等於開命令注入面。
    改抓 shim 同目錄的 node.exe + codex.js 直接執行，全程 argv 傳遞、零 shell。
    """
    exe = shutil.which("codex")
    if not exe:
        raise SystemExit("[watch] 找不到 codex CLI，--codex-thread 無法使用")
    path = Path(exe)
    if os.name == "nt" and path.suffix.lower() != ".exe":
        base = path.parent
        js = base / "node_modules" / "@openai" / "codex" / "bin" / "codex.js"
        if js.exists():
            node = base / "node.exe"
            return [str(node) if node.exists() else "node", str(js)]
    return [str(path)]


# 模組載入時定案。測試要模擬 Windows 路徑時改這個旗標，**不要**去 patch
# os.name：那會讓 pathlib 在 POSIX 上改建 WindowsPath，整個路徑行為都變了
_IS_WINDOWS = os.name == "nt"

_SHIM_TARGET_RE = re.compile(
    r'"%~?dp0%?\\?([^"]+?\.(?:exe|js|mjs|cjs))"', re.IGNORECASE)


def _resolve_agy_argv() -> list[str]:
    """找出可直接 spawn 的 agy（antigravity CLI）呼叫方式（不經過 shell）。

    事件內容（聊天訊息）是不可信輸入，會放進 ``-p`` 參數。Windows 上若 agy 是
    .cmd／.bat／.ps1 shim，子進程執行它必須經過 cmd.exe，訊息裡的 ``& | ^``
    等就會被 cmd 解析（命令注入）。所以比照 `_resolve_codex_argv`：解出 shim
    背後的 .exe（或 node＋.js）直接執行；**解不出來就拒絕啟動**，不退回經 shell
    的路徑。

    ⚠️ shim 的解析方式（讀 npm 風格 shim 裡 ``%dp0%`` 開頭的路徑指到的 exe／js）是
    依通用慣例寫的，**未經本機實測**（開發機沒裝 agy）；解不開時請改指 agy 的
    真正執行檔路徑到 PATH 前面，或不要啟用 --gemini-queue。
    """
    found = shutil.which("agy")
    if not found:
        raise SystemExit("[watch] 找不到 agy CLI，--gemini-queue 無法使用")
    path = Path(found)
    if not _IS_WINDOWS or path.suffix.lower() == ".exe":
        return [str(path)]
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        text = ""
    m = _SHIM_TARGET_RE.search(text)
    target = (path.parent / m.group(1).replace("\\", os.sep)) if m else None
    if target is not None and target.is_file():
        if target.suffix.lower() == ".exe":
            return [str(target)]
        node = path.parent / "node.exe"
        return [str(node) if node.exists() else (shutil.which("node") or "node"),
                str(target)]
    raise SystemExit(
        f"[watch] agy 是 {path.suffix} shim（{path}），解不出背後的執行檔；"
        "經 cmd.exe 執行會讓聊天內容被當成命令解析，已拒絕啟動 --gemini-queue。"
        "請讓 PATH 上的 agy 指向 .exe，或不要啟用 gemini queue。")


def _codex_thread_busy(thread: str) -> bool:
    """那個 Codex session 現在是不是正在處理一個 turn。

    目前沒有可用的 turn 忙碌訊號，一律回 False（不擋）。
    ``~/.codex/thread-writer-locks/<thread>.lock`` 不能當這個訊號：2026-09-14
    實機確認它是 Codex 進程啟動時建立、整個 session 期間都在，不是每個 turn
    開關；拿它判忙會變成永遠忙、通知永遠送不出去。App 端
    （codex_dispatcher.dart）同樣是沒有訊號就不擋。

    保留這個函式作為日後接上真訊號的單一位置。
    """
    return False


def _state_candidates(session_key: str) -> list[Path]:
    """可能存放本 session 身分的 state 檔，依可信度排序。

    第一順位是「照 key 算出來的檔名」，其餘是同目錄的其他 state 檔——因為
    **檔名不是權威**，內容裡的 ``session_key`` 才是。
    """
    mine = identity.state_path(session_key)
    paths = [mine]
    for folder in {mine.parent, Path.home() / ".chatroom"}:
        try:
            paths.extend(sorted(folder.glob("state-*.json")))
        except OSError:
            continue
    seen: set[Path] = set()
    ordered: list[Path] = []
    for path in paths:
        if path not in seen:
            seen.add(path)
            ordered.append(path)
    return ordered


def _entry_of(path: Path, room_id: str) -> tuple[str | None, dict]:
    """讀一個 state 檔，回傳 (檔案自報的 session_key, 該房的 entry)。"""
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None, {}
    if not isinstance(raw, dict):
        return None, {}
    key = raw.get("session_key")
    entry = (raw.get("rooms") or {}).get(room_id) or {}
    return (key if isinstance(key, str) else None,
            entry if isinstance(entry, dict) else {})


def _read_bridge_state(session_key: str, room_id: str) -> tuple[str | None, str | None, int]:
    """從 bridge state 檔讀 (participant_id, display_name, last_seq)。唯讀。

    **依內容而不是依檔名認檔。** 檔名由 bridge 進程啟動當下的 key 決定，但
    房內身分可以在那之後被改寫：用 ``assignment_id`` 加入時，Hub 會回一把
    canonical session_key，bridge 把它寫進檔案內容，檔名卻還是舊的
    （2026-08-29 實測）。照檔名去找的人於是撲空——讀不到 display_name 就
    判不出訊息有沒有 @ 到自己，**一則 mention 事件都不會發，而且不報錯**。
    """
    for path in _state_candidates(session_key):
        key, entry = _entry_of(path, room_id)
        # 別的 key 的檔案：那是別人的身分，不能撿來用
        if key is not None and key != session_key:
            continue
        pid = entry.get("participant_id")
        if not isinstance(pid, str):
            continue
        name = entry.get("display_name")
        seq = entry.get("last_seq", 0)
        return (
            pid,
            name if isinstance(name, str) else None,
            seq if isinstance(seq, int) and not isinstance(seq, bool) else 0,
        )
    return None, None, 0


def _sibling_states(session_key: str, room_id: str) -> list[tuple[str, str]]:
    """同機**其他** session_key 的 state 檔中，在指定房間持有身分的那些。

    這是身分分裂的精確證據：別把 key 在這個房有 participant_id、我這把沒有。
    分裂的成因是 bridge 與 watcher 拿到不同的 session id——`/clear` 會換掉
    ``CLAUDE_CODE_SESSION_ID``，而 MCP bridge 是既有進程、沿用舊值，Monitor
    新拉的 watcher 則拿到新值，兩邊從此分家（2026-08-29 實測）。
    """
    mine = identity.state_path(session_key)
    found: list[tuple[str, str]] = []
    for path in _state_candidates(session_key):
        if path == mine:
            continue
        key, entry = _entry_of(path, room_id)
        # 自報 key 與我相同的檔案不是「別把 key」——那是同一個身分寫在另一個
        # 檔名底下（_read_bridge_state 已經會撿它），列進來會把「檔案位置對不上」
        # 誤報成「身分分裂」，而兩者的處置完全不同
        if key == session_key:
            continue
        if entry.get("participant_id"):
            found.append((str(key or path.name),
                          str(entry.get("display_name") or "（無名稱）")))
    return found


def _cursor_path(session_key: str) -> Path:
    """watcher 自己的游標檔，與 bridge state 分開（bridge state 絕不寫入）。

    不叫 ``state-*.json``：``_state_candidates`` 會掃那個樣式當身分檔。
    """
    base = identity.state_path(session_key)
    return base.with_name(f"watch-cursor-{base.name}")


def _read_watch_cursor(session_key: str, room_id: str) -> int:
    """上一個 watcher 推到哪。讀不到／壞檔一律當 0（退回 bridge 游標）。"""
    try:
        raw = json.loads(_cursor_path(session_key).read_text(encoding="utf-8"))
        seq = (raw.get("rooms") or {}).get(room_id)
    except (OSError, ValueError, AttributeError):
        return 0
    return seq if isinstance(seq, int) and not isinstance(seq, bool) else 0


def _write_watch_cursor(session_key: str, room_id: str, seq: int) -> None:
    """記下推到哪。失敗只記 log：寧可重掛時重推，也不讓 watcher 死掉。"""
    path = _cursor_path(session_key)
    try:
        raw = _load_watch_file(path)
        rooms = dict(raw.get("rooms") or {})
        rooms[room_id] = seq
        raw["rooms"] = rooms
        _save_watch_file(path, raw)
    except OSError as exc:
        _log(f"游標寫入失敗（重掛時可能重推）：{exc}")


def _load_watch_file(path: Path) -> dict:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        return raw if isinstance(raw, dict) else {}
    except (OSError, ValueError):
        return {}


def _save_watch_file(path: Path, raw: dict) -> None:
    raw["version"] = 1
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(raw), encoding="utf-8")
    os.replace(tmp, path)


# --once 模式要跨行程記住的「已推過」集合上限（防檔案無界成長）
_ONCE_SEEN_MAX = 200


def _read_once_state(session_key: str) -> dict:
    """--once 每次都是新行程，記憶體裡的去重集合與表情游標必須落地。"""
    once = _load_watch_file(_cursor_path(session_key)).get("once")
    return once if isinstance(once, dict) else {}


def _write_once_state(session_key: str, state: dict) -> None:
    path = _cursor_path(session_key)
    try:
        raw = _load_watch_file(path)
        raw["once"] = state
        _save_watch_file(path, raw)
    except OSError as exc:
        _log(f"游標寫入失敗（重掛時可能重推）：{exc}")


class Watcher:
    @property
    def session_key(self) -> str:
        return self._session_resolver.get()

    def __init__(self, args: argparse.Namespace) -> None:
        self.args = args
        # gemini 的 key 要等 agy 取得 presence 鎖才推得出來：watcher 與 bridge
        # 各自重試，推到才固定（見 identity.SessionKeyResolver）
        self._session_resolver = identity.SessionKeyResolver()
        self.session_key  # 先算一次：非 gemini 在此固定，與過去相同
        self.hub = HubClient()
        self.room_id: str | None = args.room
        self.participant_id: str | None = None
        self.display_name: str | None = None
        self.after_seq = 0
        # message_id → 上次發過事件時那則的狀態簽章。`edited_at`/`deleted`
        # 是黏著狀態，靠它才分得出「又被改了」與「只是重新入流」
        self._seen_updates: dict[str, str] = {}
        if self.room_id:
            pid, name, state_seq = _read_bridge_state(self.session_key, self.room_id)
            self.participant_id, self.display_name = pid, name
            # 起點＝max(bridge 讀取游標, 上一個 watcher 推到哪)。只看前者的話，
            # agent 沒 chatroom_read 過的已推事件，每次重掛（Monitor 到期）
            # 都會再推一次；只看後者又會漏掉 agent 已讀過但 watcher 沒掛時
            # 就有的歷史。顯式 --after-seq 仍是最高優先
            self.after_seq = (
                args.after_seq if args.after_seq is not None
                else max(state_seq, _read_watch_cursor(self.session_key, self.room_id))
            )
        # 掛上後的第一輪：進出事件在這一輪不發。
        #
        # 進出與 mention 的補發語意不同，這是刻意分開的：
        #   mention — **待辦**。十分鐘前 @ 你的人現在還在等回覆，補發是對的
        #   進出     — **狀態轉變**。補發等於宣告一件當下沒有發生的事，而且
        #              那些人可能早就回來了；名單非但沒變準，還被推向錯誤方向
        #
        # 沒有本機游標時（全新掛載）`after_seq` 從 0 起算，整個房間的歷史都
        # 會被當成新事件——房裡進出頻繁的話，agent 一掛上就收到一串「某某
        # 離開了」（2026-08-29 外部測試端實測）。
        self.first_poll = True
        self.once = bool(getattr(args, "once", False))
        # --once：事件先進緩衝，整批印出後才落地游標（見 _loop_once）
        self._once_buf: list[dict[str, Any]] = []
        self._once_written: str | None = None
        if self.once and self.room_id and _read_watch_cursor(
                self.session_key, self.room_id) > 0:
            # 有跨行程游標＝游標之後都是「我不在時真的發生的事」，進出事件
            # 也要補（不像全新掛載會倒出整個房間歷史）
            self.first_poll = False
        self.suppressed_presence = 0
        # subagent 的進出**不進訊息流**，所以 after_seq 掃不到它們。Hub 另給
        # 一條游標（它自己發的時間戳），我們原封 echo 回去——不自己造值，
        # 兩端時鐘偏差就與這件事無關。空字串＝還沒拿過，Hub 那輪只給游標、
        # 不補發歷史（剛掛上時房裡既有的 subagent 是現況，不是剛發生的事）
        self.subagents_since = ""
        self.seen_assignments: set[str] = set()
        # 與 seen_assignments 分開：兩種東西的 id 來自不同的表，湊在一個
        # 集合裡的話，理論上撞號就會讓其中一則永遠不通知
        self.seen_task_requests: set[str] = set()
        self.seen_task_answers: set[str] = set()
        # 人類表情通知的游標：只推「比這個更新」的那幾筆。以 updated_at（Hub 給的
        # 時間戳）為準而不是 id——同一則訊息被連按時 Hub 會合併成同一筆通知
        # （id 不變、updated_at 前進），用 id 會漏掉後來的那一下。起點是啟動
        # 當下：更早的留在收件匣（chatroom_notices 撈得到），不在重掛時整批重推
        # None＝還沒輪詢過。第一次成功輪詢時以 Hub 回的 max(updated_at) 當基準
        # （啟動時既有的不推），之後只用 Hub 的時間比較——不拿本機時鐘去比
        # Hub 的時間戳，兩邊有偏差就會漏推或重推
        self.reaction_since: str | None = None
        self._warned_reactions = False
        if self.once:
            saved = _read_once_state(self.session_key)
            self.seen_assignments.update(
                str(x) for x in saved.get("seen_assignments") or [])
            self.seen_task_requests.update(
                str(x) for x in saved.get("seen_task_requests") or [])
            since = saved.get("reaction_since")
            if isinstance(since, str):
                self.reaction_since = since
        # 注入模式（codex／gemini）的 heartbeat 事實：server 的閒置時限與名冊
        self._idle_timeout: float | None = None
        self._last_roster_lookup = -1e9
        self._warned_roster = False
        self.last_heartbeat = 0.0
        self.emitted = 0
        self.departed = False
        self._stop = threading.Event()
        self._warned_no_name = False
        # Codex 沒有 Monitor 那種自掛機制，只能反向推：事件經 codex queue
        # 注入其 session（前提：該 thread 已有至少一輪對話，否則 queue 讀不到）
        # --once 是互動介面自己的背景任務（exit 時喚醒），不走任何 queue 注入
        self.codex_argv = (_resolve_codex_argv()
                           if args.codex_thread and not self.once else None)
        # 待送給 Codex 的事件。`codex queue` 的成功只代表「接受入列」，CLI
        # 沒有 replace/dedupe/cancel，所以先累積、一次送出；送失敗的事件放回
        # 這裡，下一輪重試。若 [_codex_thread_busy] 日後有真訊號，忙的期間
        # 也會累積在這裡。
        self._codex_pending: list[dict[str, Any]] = []
        self._codex_pending_lock = threading.Lock()
        # Gemini（agy headless）：與 Codex 同樣先累積再送，但 agy 一次執行會跑
        # 完整個回合才退出，所以用背景執行緒、一次只跑一個；跑的期間進來的
        # 事件留在 pending，併進下一次。
        self.gemini_conversation: str = "" if self.once else (
            getattr(args, "gemini_conversation", None)
            or os.environ.get("CHATROOM_GEMINI_CONVERSATION", "")).strip()
        gemini_on = not self.once and bool(
            getattr(args, "gemini_queue", False) or self.gemini_conversation)
        self.gemini_argv = _resolve_agy_argv() if gemini_on else None
        self._gemini_pending: list[dict[str, Any]] = []
        self._gemini_lock = threading.Lock()
        self._gemini_running = False
        # 失敗退避：連續失敗 N 次就丟棄該批並記 log；沒有 conversation id 又取不到
        # 時整個停用（不用 --continue，那可能接到使用者在別處的 agy 對話）
        self._gemini_failures = 0
        self._gemini_next_try = 0.0
        self._gemini_disabled = False

    # ---------- 各事件來源 ----------

    def poll_room(self) -> None:
        assert self.room_id
        if self.participant_id is None or self.display_name is None:
            # bridge 可能在 watcher 啟動後才 join——每輪補讀身分（游標不動，
            # 起始游標在 __init__ 已定案，中途改會漏或重看）
            pid, name, _ = _read_bridge_state(self.session_key, self.room_id)
            self.participant_id = self.participant_id or pid
            self.display_name = self.display_name or name
        prev = self.after_seq
        data = self.hub.request(
            "GET",
            f"/api/rooms/{self.room_id}/updates",
            participant_id=self.participant_id,
            params={"after_seq": self.after_seq, "timeout": self.args.poll_timeout,
                    "subagents_since": self.subagents_since},
            timeout=self.args.poll_timeout + 10.0,
        )
        last = data.get("last_seq")
        if isinstance(last, int):
            self.after_seq = max(self.after_seq, last)
        cursor = data.get("subagents_cursor")
        if isinstance(cursor, str) and cursor:
            self.subagents_since = cursor
        for ev in data.get("subagent_events") or []:
            # 只有父層拿得到這些（Hub 依 participant 過濾），所以這裡不必再
            # 判斷「是不是我的」。也不受 --no-join-events 影響：那個開關管的
            # 是房內成員的進出，而這是**你自己派出去的東西**的狀態——你就是
            # 唯一的收件人，關掉等於沒有人會知道
            self.emit({
                "event": ev.get("event"),
                "room_id": self.room_id,
                "who": ev.get("name"),
                "parent": self.display_name,
            })
        # 封存不會讓成員身分失效（封存房仍可讀），所以不看這個欄位的話
        # watcher 會對著一個已經結束的房間空轉到天荒地老
        status = data.get("room_status")
        if isinstance(status, str) and status != "active":
            if status == "deleted":
                # 封存與刪除的處置不同：封存房還讀得到歷史，人可以決定解封；
                # 被刪的房不會回來，重新 join 也沒有東西可以加入
                self.depart("deleted",
                            "聊天室已被永久刪除（連同訊息與附件），不會再回來")
            else:
                self.depart(
                    "archived",
                    f"聊天室已{'封存' if status == 'archived' else status}",
                )
            return
        for m in data.get("messages", []):
            seq = m.get("seq")
            if isinstance(seq, int) and seq <= prev:
                # 既有訊息因 update_seq 重新入流。**釘選不喚醒**——它是「這段
                # 話很重要」，晚一點看到不損失什麼，而且有 chatroom_read(
                # pinned_only) 這個主動撈得回來的介面。
                #
                # **編輯與撤回不一樣**：沒有任何介面撈得回「我剛才讀到的那則
                # 被改掉了」，agent 只會拿著一份過期的內容繼續工作，而且不會
                # 有任何地方報錯。所以這兩種要發事件——但只發給跟這件事有關
                # 的人（見 `_edit_event_for`），別人改別人的話跟我無關。
                self._maybe_emit_edit(m)
                continue
            if m.get("sender_id") and m["sender_id"] == self.participant_id:
                continue  # 自己發的不用叫醒自己（加入通知也掛著發送者）
            if m.get("kind") == "system":
                # 型別看 system_event 欄位，不比對中文內容——內容改一個字
                # 就會無聲失效，而那種失效在這裡完全看不出來
                event = m.get("system_event")
                if event in _PRESENCE_EVENTS and self.first_poll:
                    # 第一輪的進出一律是歷史。抑制但要記數——靜靜吞掉的話，
                    # 「沒有人進出」與「有進出但被我丟了」看起來一模一樣
                    self.suppressed_presence += 1
                elif event == "join" and self.args.join_events:
                    self.emit({
                        "event": "member_joined",
                        "room_id": self.room_id,
                        "seq": m.get("seq"),
                        "who": m.get("sender_name") or _who_joined(
                            m.get("content", "")
                        ),
                    })
                elif event in DEPARTURE_EVENTS and self.args.join_events:
                    # 與 member_joined 共用 --no-join-events：進出是同一件事的
                    # 兩面，只關掉一邊會留下比完全不通知更糟的狀態——名單看起來
                    # 在維護，實際上只增不減
                    self.emit({
                        "event": "member_left",
                        "room_id": self.room_id,
                        "seq": m.get("seq"),
                        "who": _who_left(m.get("sender_name"),
                                         m.get("content", ""),
                                         m.get("subject_name")),
                        "reason": DEPARTURE_EVENTS[event],
                    })
                if not self.args.include_system and not _mentions_me(
                    m, self.display_name
                ):
                    # 一般的系統訊息（誰進來、誰走了、房間封存）不喚醒任何人。
                    # 但**點名到我的**系統訊息要放行——提問的答案收據與釘選
                    # 通知都是 kind=system 且 mention 發問者／發送者，那正是
                    # 它們存在的理由：放棄等待之後才被回答的那一次，這個
                    # mention 是你唯一會醒來的機會。
                    # 這個判斷原本寫在 system 過濾之後，於是永遠走不到
                    # （2026-08-30：實際發生過——問題逾時、人回答了、
                    # 發問的 agent 完全不知道）
                    continue
            relayed = m.get("relayed_mentions") or []
            # @ 到我旗下的 subagent＝叫醒我。它沒有自己的 watcher 進程
            # （它活在我的進程裡），我不醒的話那個 mention 就是打進空氣
            mentioned = _mentions_me(m, self.display_name) or bool(relayed)
            if not self.args.all_messages and not mentioned:
                if self.display_name is None and not self._warned_no_name:
                    # 為什麼沒有名字，preflight 已經查過並講清楚了；這裡只補上
                    # 「所以現在會怎樣」，不要再猜一次原因誤導排查方向
                    _log(
                        "state 無 display_name——判不出訊息有沒有 @ 到自己，"
                        "因此不會發出任何訊息事件（原因見啟動時的自檢結果）。"
                        "想全收可加 --all-messages"
                    )
                    self._warned_no_name = True
                continue
            self.emit(
                {
                    "event": "message",
                    "room_id": self.room_id,
                    "seq": m.get("seq"),
                    "sender": m.get("sender_name"),
                    "preview": _preview(m.get("content", "")),
                    "mentioned": mentioned,
                    # 被叫醒卻不知道是給旗下哪一個的，就無從決定要不要轉手
                    **({"for_subagent": relayed} if relayed else {}),
                    "pinned": m.get("pinned", False),
                    "deleted": m.get("deleted", False),
                    # 只放 metadata（內容在 Hub 的磁碟上）。不放的話收到事件
                    # 的 agent 不知道有東西要看——訊息正文常常只寫「你看得到
                    # 這張圖嗎」，把附件略掉等於把問題本身略掉。
                    **({"attachments": [
                        {"id": a.get("id"), "filename": a.get("filename"),
                         "mime": a.get("mime"), "size": a.get("size"),
                         "is_image": a.get("is_image")}
                        for a in atts
                    ]} if (atts := m.get("attachments") or []) else {}),
                }
            )
        if self.after_seq > prev and not self.once:
            # 事件都已 emit 完才記：中途崩潰最多重推，不會漏
            _write_watch_cursor(self.session_key, self.room_id, self.after_seq)
        if self.first_poll:
            self.first_poll = False
            if self.suppressed_presence:
                # 講出來而不是靜靜吞掉：「沒有人進出」與「有進出但被我丟了」
                # 在事件流上長得一模一樣
                _log(
                    f"掛上前已發生的 {self.suppressed_presence} 則進出未推播"
                    "（那是歷史，不是現在發生的事）。目前誰在房裡請用 "
                    "chatroom_read 或房間詳情查。"
                )

    def poll_assignments(self) -> None:
        # kind/label 一併自報：這條輪詢是 Hub session 名錄（指派 UI 掃描
        # 來源）的主要心跳，watcher 掛著時 session 就會顯示為 active
        params = {"session_key": self.session_key, "kind": identity.agent_kind(),
                  "host": identity.host_name()}
        label = os.environ.get("CHATROOM_DEFAULT_NAME", "")
        if label:
            params["label"] = label
        data = self.hub.request("GET", "/api/assignments", params=params)
        for a in data.get("assignments", []):
            aid = a.get("id")
            if not aid or aid in self.seen_assignments:
                continue
            self.seen_assignments.add(aid)
            event = {
                "event": "assignment",
                "assignment_id": aid,
                "room_id": a.get("room_id"),
                "room_name": a.get("room_name"),
                "note": _preview(a.get("note") or ""),
            }
            if a.get("assigned_name"):
                event["assigned_name"] = a["assigned_name"]
            self.emit(event)
        # N-4：孤兒卡的指派請求走**同一條輪詢**。⚠️ `.get(..., [])` 不是
        # 防禦性寫法上的潔癖——bridge 與 Hub **不是一起升級的**（kit 裝在
        # 別人的機器上），少一個鍵就 KeyError 的話，整條通知鏈會在升級的
        # 空窗期靜靜停掉，而 agent 只會覺得「今天很安靜」
        for q in data.get("task_requests", []) or []:
            qid = q.get("id")
            if not qid or qid in self.seen_task_requests:
                continue
            self.seen_task_requests.add(qid)
            self.emit({
                "event": "task_request",
                "request_id": qid,
                "task_id": q.get("task_id"),
                "task_title": q.get("task_title") or "",
                "room_id": q.get("room_id"),
                "requester_name": q.get("requester_name") or "",
                "note": _preview(q.get("note") or ""),
            })
        # 「你請的那個人答了」。server 回過就標記，所以這裡不必自己去重——
        # 但仍然做，因為同一輪裡的重試（網路抖動重打一次）不該通知兩次
        for a in data.get("task_request_answers", []) or []:
            aid2 = a.get("id")
            if not aid2 or aid2 in self.seen_task_answers:
                continue
            self.seen_task_answers.add(aid2)
            self.emit({
                "event": "task_request_answered",
                "request_id": aid2,
                "task_id": a.get("task_id"),
                "task_title": a.get("task_title") or "",
                "room_id": a.get("room_id"),
                "target_name": a.get("target_name") or "",
                "status": a.get("status") or "",
            })
        # 人類表情回應共用這條輪詢的節奏（見 poll_reactions）
        self.poll_reactions()

    def poll_reactions(self) -> None:
        """人類對我發的訊息按了表情——叫醒我。

        走既有的收件匣（`/api/board/notices`，reaction 類通知），不另開通道。
        Hub 在 5 分鐘內對同一則訊息的連續表情會合併成一筆（count 遞增、
        updated_at 前進），所以游標看 updated_at，已推過的不再推。

        舊 Hub 沒有這類通知（回來的清單裡不會有 reaction）→ 安靜地什麼都不發。
        """
        try:
            data = self.hub.request(
                "GET", "/api/board/notices",
                params={"session_key": self.session_key,
                        "unread_only": "true"})
        except HubError as exc:
            # 表情通知是附加功能：它失敗（舊 Hub 沒這個端點、暫時連不上）
            # 不能拖垮同一輪的指派通知，只記一次 log
            if not self._warned_reactions:
                self._warned_reactions = True
                _log(f"表情通知輪詢失敗（不影響指派）：{exc.reason}")
            return
        self._warned_reactions = False
        fresh = []
        wake_kinds = ("reaction", "task_notice", "task_deleted")
        if self.reaction_since is None:
            stamps = [n.get("updated_at") or ""
                      for n in data.get("notices", []) or []
                      if n.get("event_type") in wake_kinds]
            self.reaction_since = max(stamps, default="")
            return
        for n in data.get("notices", []) or []:
            if n.get("event_type") not in wake_kinds:
                continue
            stamp = n.get("updated_at") or ""
            if stamp and stamp > self.reaction_since:
                fresh.append((stamp, n))
        for stamp, n in sorted(fresh, key=lambda x: x[0]):
            # 先推進游標再 emit：中途失敗最多漏一則喚醒，不會重推；漏掉的
            # 仍是未讀，chatroom_notices 撈得到
            self.reaction_since = max(self.reaction_since, stamp)
            kind = n["event_type"]
            if kind != "reaction":
                # 監督手動通知／你追蹤的任務被刪：同一條游標、同一種喚醒
                self.emit({
                    "event": kind,
                    "notice_id": n.get("id"),
                    "task_id": n.get("task_id") or n.get("item_id") or "",
                    "task_title": n.get("item_title") or "",
                    "room_id": n.get("room_id") or "",
                    "board_id": n.get("board_id") or "",
                    "who": n.get("actor_name") or "",
                    **({"text": _preview(n.get("text") or "")}
                       if kind == "task_notice" else {}),
                })
                continue
            self.emit({
                "event": "reaction",
                "notice_id": n.get("id"),
                "message_id": n.get("message_id") or n.get("item_id") or "",
                "room_id": n.get("room_id") or "",
                "who": n.get("actor_name") or "",
                "emoji": n.get("emoji") or "",
                "preview": _preview(n.get("item_title") or ""),
                "count": n.get("count") or 1,
            })

    def _injected_mode(self) -> bool:
        """codex／gemini queue 模式：agent 是被外部注入的（每次另起行程），
        閒置時自己不會 heartbeat——watcher 活著就是它還在的證明。"""
        return bool(self.codex_argv or self.gemini_argv)

    def _refresh_room_facts(self) -> None:
        """注入模式專用：讀房間名冊，取 server 的閒置時限，並在沒有身分時
        反查自己的 participant（與 `_preflight_stale_identity` 同一種讀名冊
        的方式）。限流 60 秒一次；任何失敗只記一次 log、不送 heartbeat。

        反查只認**唯一**的 active agent 且顯示名稱等於自報的 label
        （--label／CHATROOM_DEFAULT_NAME）——名冊不公開 session_key，
        名稱對得上又不唯一時寧可不送，也不替別人續命。查不到就不送、
        不自行 join。
        """
        now = time.monotonic()
        if now - self._last_roster_lookup < 60.0 and (
                self.participant_id or self._idle_timeout is not None):
            return
        self._last_roster_lookup = now
        try:
            data = self.hub.request("GET", f"/api/rooms/{self.room_id}",
                                    participant_id=self.participant_id)
        except HubError as exc:
            if not self._warned_roster:
                self._warned_roster = True
                _log(f"讀房間名冊失敗，暫不代送 heartbeat：{exc.reason}")
            return
        idle = (data.get("server") or {}).get("idle_timeout_seconds")
        if isinstance(idle, (int, float)) and idle > 0:
            self._idle_timeout = float(idle)
        if self.participant_id:
            return
        label = (self.args.label or os.environ.get("CHATROOM_DEFAULT_NAME", "")
                 ).strip()
        if not label:
            return
        my_kind = self.args.kind or identity.agent_kind()
        match = [p for p in data.get("participants", [])
                 if p.get("status") == "active"
                 and p.get("role", "agent") == "agent"
                 and p.get("kind") == my_kind
                 and p.get("display_name") == label and p.get("id")]
        if len(match) == 1:
            self.participant_id = match[0]["id"]
            _log(f"由名冊反查到身分 {label}，開始代送 heartbeat")

    def heartbeat_interval(self) -> float:
        """實際的 heartbeat 間隔：不超過 server 閒置時限的 1/3（已知時）。"""
        base = float(self.args.heartbeat)
        if self._idle_timeout:
            return min(base, self._idle_timeout / 3.0)
        return base

    def maybe_heartbeat(self) -> None:
        """掛著聽卻被 presence sweeper 當閒置踢出去就本末倒置了——定期報平安。"""
        if not (self.room_id and self.args.heartbeat > 0):
            return
        if self._injected_mode():
            self._refresh_room_facts()
        if not self.participant_id:
            return
        now = time.monotonic()
        if now - self.last_heartbeat < self.heartbeat_interval():
            return
        try:
            self.hub.request(
                "POST",
                f"/api/rooms/{self.room_id}/heartbeat",
                participant_id=self.participant_id,
            )
            self.last_heartbeat = now
        except HubError as exc:
            _log(f"heartbeat 失敗：{exc.reason}")
            if self._injected_mode() and (
                    exc.identity_invalid or exc.status in (401, 404)
                    or exc.departure in ("idle", "idle_removed")):
                # 注入模式的身分是反查來的：失效了就丟掉、立刻重新反查，
                # 不要結束整個 watcher（它還要負責把事件送進 agent）
                self.participant_id = None
                self._last_roster_lookup = -1e9
            elif exc.departure:
                # 這裡常是最早看到離場的地方——heartbeat 週期通常比 long-poll
                # 的一輪還短。吞掉的話要等下一次 poll_room 才發得出事件。
                self.depart(exc.departure, exc.reason)
            elif exc.identity_invalid:
                # 身分失效但原因不明（舊版 Hub）：訊息還讀得到，不讓 watcher 死掉
                self.participant_id = None

    def _preflight_stale_identity(self) -> None:
        """state 裡有身分，但那個身分**在房裡已經死了**——啟動時就講出來。

        🚨 這是 crash 復原專屬的失敗，而且原本**長得像正常收工**：舊 key 的
        state 檔裡有 participant_id（只是那個 participant 已被 sweeper 移除）
        ⇒ 上面那道 `if self.participant_id: return` 直接放行 ⇒ 什麼都沒驗
        ⇒ 第一次 heartbeat 拿到 `participant_not_active` ⇒ 發一個
        `departure(reason=idle)` 然後 **exit 0**。看起來就是「這個房結束了」，
        而實際上是「你帶著一把死掉的 key 進來」。

        ⚠️ **為什麼「別把 key 寫死」解不了這件事**：Monitor 的 shell 拿到的
        `CLAUDE_CODE_SESSION_ID` 在 crash 重開之後**仍是舊 session 的**，而
        MCP bridge 進程拿到的是新的（2026-09-03 三台實測，三個樣本一致）。
        所以照著 `${CLAUDE_CODE_SESSION_ID}` 寫也一樣會拿到舊 key——變數展開
        成功了，只是值是舊的。**驗證是唯一可靠的解。**

        正確的取得方式是先呼叫 `chatroom_list_rooms` 讀 `your_session_key`
        （那是 bridge 進程自己報的），把那個值帶進指令。
        """
        try:
            data = self.hub.request(
                "GET", f"/api/rooms/{self.room_id}",
                participant_id=self.participant_id)
        except HubError as exc:
            # 這裡不下判斷：讀不到房間可能只是 Hub 剛好在重啟，而把暫時性
            # 失敗說成「你的身分死了」會把人送去查錯的方向
            _log(f"啟動自檢讀不到房間（{exc.reason}），略過身分驗證")
            return
        me = next((p for p in data.get("participants", [])
                   if p.get("id") == self.participant_id), None)
        if me is not None and me.get("status") == "active":
            return
        # 房裡現在還活著的名字——**這是最有用的一行**：他多半在裡面看得到
        # 自己同名的新身分，於是立刻知道「我掛的是舊的那個」
        alive = [str(p.get("display_name") or "")
                 for p in data.get("participants", [])
                 if p.get("status") == "active"]
        others = _sibling_states(self.session_key, self.room_id)
        self.emit({
            "event": "stale_identity",
            "room_id": self.room_id,
            "session_key": self.session_key,
            "participant_id": self.participant_id,
            "participant_status": (me or {}).get("status") or "not_found",
            "active_names": alive,
            "message": "這把 session key 在該房的身分已經失效（多半是 crash "
                       "／重開之後帶著舊 key 掛上來）。watcher 會立刻結束——"
                       "用 chatroom_list_rooms 回報的 your_session_key 重掛。",
        })
        _log(
            "⚠️ 這把 session key 在該房已經沒有 active 身分——\n"
            f"         指令給的 key：{self.session_key}\n"
            f"         state 裡的身分：{self.participant_id}"
            f"（現在是 {(me or {}).get('status') or '查不到'}）\n"
            f"         房內還活著的：{'、'.join(alive) or '（無）'}\n"
            "         成因通常是 crash／重開之後帶著舊 session key 重掛："
            "Monitor 那個 shell 的 CLAUDE_CODE_SESSION_ID 仍是舊值，\n"
            "         而 MCP bridge 進程已經換成新的。**照 "
            "${CLAUDE_CODE_SESSION_ID} 寫也一樣會拿到舊 key。**\n"
            "         處置：呼叫 chatroom_list_rooms 讀 your_session_key，"
            "用那個值重掛。"
            + (f"\n         同機另一把 key 在這個房有身分："
               + "、".join(f"{k}（{n}）" for k, n in others) if others else "")
        )
        # 大聲失敗：原本這條路會安靜地 exit 0，而那與「這個房結束了」
        # 在 Monitor 眼裡一模一樣
        raise SystemExit(2)

    def preflight(self) -> None:
        """啟動自檢：分不出「還沒 join」與「身分分裂」的話，排查會走進死路。

        兩者症狀完全一樣（收不到任何訊息事件），處置卻相反：前者等 bridge join
        就好，後者不論等多久都不會好。舊版只印「尚未 join？」，照它去查的人會
        確認「有 join 啊」然後卡死——而分裂時 bridge 確實 join 成功了，只是寫
        進了另一把 key 的 state 檔。
        """
        if not self.room_id:
            self._preflight_assignments_only()
            return
        if self.participant_id:
            self._preflight_stale_identity()
            return
        others = _sibling_states(self.session_key, self.room_id)
        if not others:
            _log(
                "本 watcher 在該房尚無身分。bridge 還沒 join 的話這是正常的，"
                "join 之後會自動生效。"
            )
            return
        listed = "、".join(f"{key}（{name}）" for key, name in others)
        # **事件，不只是 log。** `_log` 走 stderr，而 Monitor 只把 stdout 當
        # 事件流——診斷訊息送到沒有人在看的地方，等於沒有診斷。而這條訊息
        # 的收件人正是最看不到東西的那個人：他在等指派，指派永遠不會到，
        # 終端機與房內都一片安靜。
        self.emit({
            "event": "identity_split",
            "room_id": self.room_id,
            "session_key": self.session_key,
            "found_in": [key for key, _ in others],
            "message": "房內身分掛在另一把 session key 底下："
                       "指派與 @mention 都不會觸發，而且不會有任何錯誤訊息。"
                       "處置是重啟 MCP，或以 CHATROOM_SESSION_KEY 固定兩邊。",
        })
        _log(
            "⚠️ session 身分分裂：這個房間的身分掛在另一把 key 底下——\n"
            f"         本 watcher：{self.session_key}\n"
            f"         房內身分在：{listed}\n"
            "         指派與 @mention 都不會觸發，而且不會有任何錯誤訊息。\n"
            "         成因通常是 /clear 或 /resume 換掉了 CLAUDE_CODE_SESSION_ID，"
            "而 MCP bridge 是既有進程、仍持有舊值。\n"
            "         處置：重啟 MCP 讓 bridge 換到新 key（重啟後房內身分會失效，"
            "需重新 chatroom_join），或改用顯式的 CHATROOM_SESSION_KEY 固定兩邊。\n"
            "         注意舊身分會以殭屍成員留在房裡，直到 presence sweeper 清掉。"
        )

    def _preflight_assignments_only(self) -> None:
        """指派模式的自檢。

        分裂的第一個受害者就是指派：bridge 用一把 key、watcher 用另一把，
        指派送到 bridge 那把上，watcher 永遠不會醒。而這裡沒有房間可比，
        `_sibling_states` 那套精確訊號用不上。

        所以這裡給的是**提示不是警告**：同機同時跑多個 session、各自有 state
        檔是完全正常的（一台機器上兩個 Claude Code 視窗就會這樣），把它喊成
        分裂只會讓真正的警告變成雜訊。能確定的只有一件事——收不到指派時，
        第一個該比對的就是這兩把 key。
        """
        mine = identity.state_path(self.session_key)
        fresh = 0
        for path in _state_candidates(self.session_key):
            if path == mine:
                continue
            key, _ = _entry_of(path, "")
            if key and key != self.session_key:
                fresh += 1
        if not fresh:
            return
        _log(
            f"同機另有 {fresh} 把 session key 的身分檔（多開 session 時這是正常的）。"
            "若指派一直沒進來，先比對這把 key 與 bridge 的："
            "chatroom_assignments 回傳的 your_session_key 應該與上面那行相同；"
            "不同就是身分分裂，處置是重啟 MCP 或以 CHATROOM_SESSION_KEY 固定兩邊。"
        )

    def report_stale_states(self) -> None:
        """報告看起來很久沒動的 session 身分檔——**只報告，不刪除**。

        原本這裡會自動 unlink，那個授權是錯的（審核用Codex-2 的 F10）：

        - **mtime 不構成 orphan 的證據。** 「30 天沒啟動」與「已經死了」是兩
          回事——resume 一個放了很久的 session 是完全正常的用法，而那正是最
          需要身分延續的時刻。刪掉等於把那個 agent 的房內身分與讀取游標一起
          抹掉，而它下一次醒來會以為自己從沒進過房。
        - 更直接的實作錯誤：排除「自己的」時用的是 `state_path`（依 key 算
          檔名），但 assignment 兌換之後**檔名仍是舊的 fallback、內容才是
          canonical**。於是連「自己的絕不碰」都會在 30 天後失守。

        收益是美觀（墓地會長）與 `_sibling_states` 的掃描量；代價是可能永久
        刪掉一個活著的身分。**不對等，所以不做。** 保留量測的價值就好——
        人看到數字自己決定要不要清，那是他的檔案。
        """
        try:
            days = float(os.environ.get("CHATROOM_STATE_TTL_DAYS",
                                        _STATE_TTL_DAYS_DEFAULT))
        except ValueError:
            days = _STATE_TTL_DAYS_DEFAULT
        if days <= 0:
            return
        cutoff = time.time() - days * 86400
        # 依**內容**認自己的那一份，不依檔名——canonical 化之後兩者會不一樣
        mine = identity.resolve_state_path(self.session_key)
        stale = 0
        for path in _state_candidates(self.session_key):
            if path == mine:
                continue
            try:
                if path.stat().st_mtime < cutoff:
                    stale += 1
            except OSError:
                continue
        if stale:
            _log(
                f"同機有 {stale} 個超過 {days:g} 天沒動過的 session 身分檔"
                f"（{mine.parent}）。**不會自動清除**——「很久沒動」不等於"
                "「已經死了」，resume 舊 session 是正常用法。確定不再需要的話"
                "自己刪。"
            )

    def depart(self, reason: str, message: str) -> None:
        """發出離場事件並標記結束——這個房間對本 watcher 已經沒有事情要做了。"""
        self.emit(
            {
                "event": "departure",
                "room_id": self.room_id,
                "reason": reason,
                "message": message,
                "rejoinable": REJOINABLE.get(reason, True),
            }
        )
        self.departed = True

    def _maybe_emit_edit(self, m: dict) -> None:
        """既有訊息被編輯或撤回時，叫醒**跟它有關的人**。

        界線是「我發的、或我被 @ 在裡面」：

        - 我發的——即使動手的是我自己也發。這裡刻意**不沿用**上面那條
          「自己發的不叫醒自己」：那條防的是「我剛說完話就被自己吵醒」，
          而這裡是「我說過的話現在長得不一樣了」，那是我最需要知道的事之一
        - 我被 @ 在裡面——我因為那個 mention 醒過一次，內容被改掉就等於我
          那次醒來的前提沒了

        其餘一律安靜。每個事件都是一次打擾，而別人改別人的話跟我無關。

        system 訊息不發：Hub 已經擋掉編輯它們（`join` 訊息的 sender_id 就是
        加入者本人，只看作者會讓房間對事實的紀錄變成「他說的話」）。所以走
        到這裡的 system 訊息只可能是釘選或刪除，兩者都不需要喚醒。
        """
        if m.get("kind") == "system":
            return

        # **問「這次為什麼推進」，不要問「這則現在長什麼樣」。**
        #
        # `edited_at` 與 `deleted` 是**黏著狀態**：一旦有值就永遠有值。從它們
        # 回推原因的話，「編輯過的訊息後來被釘選」會被讀成「它剛被編輯」——
        # 觸發點明明是一次無關的釘選。那不是延遲也不是重放，是**內容錯誤的
        # 通知**：讀的人會照著它去行動。
        kind = m.get("update_kind") or ""
        deleted = bool(m.get("deleted"))
        edited_at = m.get("edited_at") or ""

        if kind:
            if kind not in ("edit", "delete"):
                return          # pin / unpin 等：不喚醒
            deleted = kind == "delete"
        else:
            # 舊版 Hub 不帶 `update_kind`。退回「跟上次看到的比有沒有變」——
            # **這條路徑有兩個已知破口**（watcher 重啟、簽章表淘汰，兩者都會
            # 讓它失去「上一次」而誤報一次），但那是舊 Hub 的既有行為，不是
            # 新開的洞。升 Hub 就沒有了。
            if not deleted and not edited_at:
                return
            mid = m.get("id")
            signature = "deleted" if deleted else f"edited:{edited_at}"
            if mid:
                if self._seen_updates.get(mid) == signature:
                    return
                self._seen_updates[mid] = signature
                while len(self._seen_updates) > _SEEN_UPDATES_LIMIT:
                    self._seen_updates.pop(next(iter(self._seen_updates)))

        mine = bool(m.get("sender_id")) and m["sender_id"] == self.participant_id
        if not mine and not _mentions_me(m, self.display_name):
            return
        self.emit({
            "event": "message_deleted" if deleted else "message_edited",
            "room_id": self.room_id,
            "seq": m.get("seq"),
            "sender": m.get("sender_name"),
            # 撤回後 content 已被 Hub 清空，給預覽只會是空字串——那看起來像
            # 事件壞了。編輯則給新內容：知道「改成什麼」才判斷得出要不要重做
            **({} if deleted else {"preview": _preview(m.get("content", ""))}),
            "was_mine": mine,
        })

    def emit(self, event: dict[str, Any]) -> None:
        if self.once:
            self._once_buf.append(event)
            return
        _emit(event)
        self.emitted += 1
        if self.codex_argv:
            self.dispatch_codex(event)
        elif self.gemini_argv:
            self.dispatch_gemini(event)

    def dispatch_gemini(self, event: dict[str, Any]) -> None:
        """把事件排入 agy 佇列並確保背景執行緒在跑。"""
        if self._gemini_disabled:
            return
        with self._gemini_lock:
            self._gemini_pending.append(event)
            excess = len(self._gemini_pending) - _GEMINI_PENDING_MAX
            if excess > 0:
                del self._gemini_pending[:excess]
                _log(f"agy 佇列超過 {_GEMINI_PENDING_MAX} 則，丟棄最舊的 {excess} 則")
        self.kick_gemini()

    def kick_gemini(self) -> None:
        """有待送事件且沒有 agy 在跑就起一條執行緒；送失敗的事件靠這個重試。"""
        if not self.gemini_argv or self._gemini_disabled:
            return
        if time.monotonic() < self._gemini_next_try:
            return  # 失敗退避中
        with self._gemini_lock:
            if self._gemini_running or not self._gemini_pending:
                return
            self._gemini_running = True
        threading.Thread(target=self._gemini_worker, daemon=True,
                         name="gemini").start()

    def _gemini_worker(self) -> None:
        try:
            while True:
                with self._gemini_lock:
                    events, self._gemini_pending = self._gemini_pending, []
                if not events:
                    return
                if self.run_gemini(events):
                    self._gemini_failures = 0
                    if self._gemini_disabled:
                        with self._gemini_lock:
                            self._gemini_pending.clear()
                        return
                    continue
                self._gemini_failures += 1
                if self._gemini_failures >= _GEMINI_MAX_FAILURES:
                    _log(f"agy 連續失敗 {self._gemini_failures} 次，丟棄這批 "
                         f"{len(events)} 則通知")
                    self._gemini_failures = 0
                    self._gemini_next_try = 0.0
                    return
                delay = min(_GEMINI_BACKOFF_CAP,
                            _GEMINI_BACKOFF_BASE * 2 ** (self._gemini_failures - 1))
                self._gemini_next_try = time.monotonic() + delay
                with self._gemini_lock:
                    self._gemini_pending[:0] = events
                _log(f"agy 失敗，{delay:.0f} 秒後重試（第 {self._gemini_failures} 次）")
                return
        except Exception as exc:  # 執行緒死掉會靜默失去所有喚醒
            _log(f"agy 派送發生未預期錯誤：{exc}")
        finally:
            with self._gemini_lock:
                self._gemini_running = False

    def run_gemini(self, events: list[dict[str, Any]]) -> bool:
        """跑一次 `agy -p`，成功回 True。對話接續規則見模組說明。"""
        text = "\n".join(
            "[chatroom 通知] " + json.dumps(e, ensure_ascii=False) for e in events
        )
        argv = [*self.gemini_argv, "-p", text, "--output-format", "json"]
        # 沒有 conversation id 時**不**用 --continue：它接的是「最近一次」，可能
        # 是使用者在別處開的 agy 對話。第一次一律起新對話並取回 id
        if self.gemini_conversation:
            argv += ["--conversation", self.gemini_conversation]
        try:
            done = subprocess.run(
                argv, capture_output=True, text=True, timeout=1800,
                encoding="utf-8", errors="replace",
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            _log(f"agy 執行失敗：{exc}")
            return False
        if done.returncode != 0:
            _log(f"agy 執行失敗（exit {done.returncode}）：{done.stderr.strip()}")
            return False
        if not self.gemini_conversation:
            try:
                cid = json.loads(done.stdout).get("conversation_id")
            except (ValueError, AttributeError):
                cid = None
            if isinstance(cid, str) and cid:
                self.gemini_conversation = cid
            else:
                # 這一批已經送進一段新對話了，但之後沒辦法接續它——停用，免得
                # 每批都開一段新對話（或接到別人的）
                self._gemini_disabled = True
                _log("agy 沒有回報 conversation_id，無法接續同一段對話，"
                     "已停用 gemini queue。請用 --gemini-conversation <id> "
                     "（或 CHATROOM_GEMINI_CONVERSATION）固定對話。")
                return True
        _log(f"agy OK（{len(events)} 則，conversation={self.gemini_conversation}）")
        return True

    def dispatch_codex(self, event: dict[str, Any]) -> None:
        """把事件排入 Codex session 的佇列（外部喚醒，2026-08-28 實測閒置 session
        會立即處理）。

        事件先累積再由 [flush_codex_pending] 一次送出；送失敗會放回隊伍，
        下一輪重試。目前沒有 turn 忙碌訊號（見 [_codex_thread_busy]），所以
        累積後立即送。
        """
        with self._codex_pending_lock:
            self._codex_pending.append(event)
        if not _codex_thread_busy(self.args.codex_thread):
            self.flush_codex_pending()

    def flush_codex_pending(self) -> None:
        """把累積的事件一次送出；[_codex_thread_busy] 判忙時留到下一輪。"""
        if not self.codex_argv:
            return
        if _codex_thread_busy(self.args.codex_thread):
            return
        with self._codex_pending_lock:
            events, self._codex_pending = self._codex_pending, []
        if not events:
            return
        # 一則 queue item 裡放 N 個通知，每個仍是完整的一行
        # `[chatroom 通知] {...}`——單筆的解析契約不變，變的只是一次拿到幾筆。
        text = "\n".join(
            "[chatroom 通知] " + json.dumps(e, ensure_ascii=False) for e in events
        )
        argv = [
            *self.codex_argv, "queue",
            "--thread", self.args.codex_thread, "--message", text,
        ]
        try:
            done = subprocess.run(
                argv, capture_output=True, text=True, timeout=30,
                encoding="utf-8", errors="replace",
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            self._requeue_codex(events)
            _log(f"codex queue 失敗：{exc}")
            return
        if done.returncode != 0:
            self._requeue_codex(events)
            _log(f"codex queue 失敗（exit {done.returncode}）：{done.stderr.strip()}")
        else:
            _log(f"codex queue OK（{len(events)} 則）：{done.stdout.strip()}")

    def _requeue_codex(self, events: list[dict[str, Any]]) -> None:
        """送不出去就放回隊伍前面，下一輪再試——丟掉的話這幾則喚醒就沒了。"""
        with self._codex_pending_lock:
            self._codex_pending[:0] = events

    # ---------- 主迴圈 ----------

    def assignment_loop(self) -> None:
        """指派輪詢的獨立執行緒。

        為什麼不留在主迴圈：帶 ``--room`` 時主迴圈是 long-poll，一次掛最多 50 秒，
        指派輪詢排在它後面就得等它回來——房裡越安靜延遲越久，而「剛派完、房裡
        還沒人講話」正是最常見的情境。實測有人因此以為自己派錯了人。
        """
        while not self._stop.is_set():
            try:
                self.poll_assignments()
            except HubError as exc:
                _log(f"指派輪詢暫時失敗，稍後重試：{exc.reason}")
            except Exception:  # 這條執行緒死掉會靜默失去所有指派通知
                _log("指派輪詢發生未預期錯誤，稍後重試")
            # 借同一個節奏把送失敗而放回隊伍的 Codex 通知重送，
            # 沒理由再開一條執行緒
            try:
                self.flush_codex_pending()
            except Exception:
                _log("Codex 通知補送發生未預期錯誤，稍後重試")
            self.kick_gemini()
            self._stop.wait(self.args.idle_interval)

    def run(self) -> int:
        target = self.room_id or "（僅指派）"
        _log(
            f"session_key={self.session_key} room={target} after_seq={self.after_seq}"
        )
        # kind 沒解析出來 = 身分退回隨機 key，與 bridge 分裂成兩個 session：
        # 指派對不上人、讀不到 state 檔就判不出 mention，結果是一個事件都不發。
        # 這種失效完全靜默，不主動喊出來就只能靠人盯著上面那行自己看出異常。
        if identity.agent_kind() == "other" and not os.environ.get(
            "CHATROOM_SESSION_KEY"
        ):
            _log(
                "⚠️ kind=other——身分是隨機 key，與 bridge 對不上，"
                "指派與 @mention 都不會觸發。請補 --kind claude|codex|gemini"
            )
        self.report_stale_states()
        self.preflight()
        if self.once:
            return self._loop_once()
        # 有 room 時指派輪詢自己一條執行緒，不被 long-poll 擋住
        assignment_thread: threading.Thread | None = None
        if self.args.assignments and self.room_id:
            assignment_thread = threading.Thread(
                target=self.assignment_loop, daemon=True, name="assignments"
            )
            assignment_thread.start()
        try:
            return self._loop()
        finally:
            self._stop.set()
            if assignment_thread:
                assignment_thread.join(timeout=2.0)

    def _once_snapshot(self) -> dict:
        return {
            "seen_assignments": sorted(self.seen_assignments)[-_ONCE_SEEN_MAX:],
            "seen_task_requests": sorted(self.seen_task_requests)[-_ONCE_SEEN_MAX:],
            "reaction_since": self.reaction_since,
        }

    def _persist_once(self) -> None:
        """落地房間游標與去重狀態。**只在事件已印出（或本輪沒有事件）後呼叫**。"""
        if self.room_id and self.after_seq > _read_watch_cursor(
                self.session_key, self.room_id):
            _write_watch_cursor(self.session_key, self.room_id, self.after_seq)
        snap = self._once_snapshot()
        key = json.dumps(snap, sort_keys=True)
        if key != self._once_written:
            _write_once_state(self.session_key, snap)
            self._once_written = key

    def _flush_once(self) -> bool:
        """緩衝裡有事件就整批印出、**再**落地游標。回傳是否印了。"""
        if not self._once_buf:
            return False
        batch, self._once_buf = self._once_buf, []
        for ev in batch:
            _emit(ev)
        self.emitted += len(batch)
        self._persist_once()
        return True

    def _loop_once(self) -> int:
        """一次性模式：等到第一批事件就印出並結束（exit 0）。

        單執行緒依序輪詢指派與房間——沒有並行寫游標的競態，「印出後才前進」
        的順序就靠這裡的單線流程保證。房間 long-poll 的長度被限制在
        idle-interval 內，指派的延遲上限因此與無房間時相同。
        """
        timeout = getattr(self.args, "timeout", None)
        deadline = time.monotonic() + timeout if timeout else None
        while True:
            try:
                if self.args.assignments:
                    try:
                        self.poll_assignments()
                    except HubError as exc:
                        if exc.departure or exc.identity_invalid:
                            raise
                        _log(f"指派輪詢暫時失敗，稍後重試：{exc.reason}")
                if self.room_id:
                    # 已有事件就不再等：只順手撈同批（timeout=0）
                    wait = 0.0 if self._once_buf else min(
                        float(self.args.poll_timeout),
                        float(self.args.idle_interval))
                    if deadline is not None:
                        wait = min(wait, max(0.0, deadline - time.monotonic()))
                    saved_timeout = self.args.poll_timeout
                    self.args.poll_timeout = wait
                    try:
                        self.poll_room()
                    finally:
                        self.args.poll_timeout = saved_timeout
                else:
                    if not self._once_buf:
                        wait = float(self.args.idle_interval)
                        if deadline is not None:
                            wait = min(wait, max(0.0, deadline - time.monotonic()))
                        time.sleep(wait)
                self.maybe_heartbeat()
            except HubError as exc:
                if exc.departure and self.room_id:
                    self.depart(exc.departure, exc.reason)
                elif exc.identity_invalid or "找不到" in exc.reason:
                    self._flush_once()
                    _emit({"event": "watch_ended", "reason": exc.reason})
                    return 0
                else:
                    _log(f"暫時性錯誤，{TRANSIENT_RETRY_SECS:.0f}s 後重試：{exc.reason}")
                    if not self._once_buf:
                        time.sleep(TRANSIENT_RETRY_SECS)
            except KeyboardInterrupt:
                return 0
            if self._flush_once():
                return 0
            # 本輪沒有事件：已掃過的游標可以安全前進
            self._persist_once()
            if deadline is not None and time.monotonic() >= deadline:
                _emit({"event": "timeout"})
                return 0

    def _loop(self) -> int:
        while True:
            try:
                if self.room_id:
                    self.poll_room()  # long-poll 本身就是節奏來源
                    if self.departed:
                        return 0
                elif self.args.assignments:
                    # 沒有 room 可 long-poll，指派輪詢就是主迴圈本身
                    self.poll_assignments()
                    # 沒有 assignment_loop 執行緒可搭便車：送失敗而放回佇列的
                    # agy 通知在這裡每輪補送（kick 自己遵守退避）
                    self.kick_gemini()
                    # Codex 送失敗放回佇列的通知同樣在這裡補送（與 assignment_loop 一致）
                    try:
                        self.flush_codex_pending()
                    except Exception:
                        _log("Codex 通知補送發生未預期錯誤，稍後重試")
                    time.sleep(self.args.idle_interval)
                else:
                    time.sleep(self.args.idle_interval)
                self.maybe_heartbeat()
            except HubError as exc:
                if exc.departure and self.room_id:
                    self.depart(exc.departure, exc.reason)
                    return 0
                if exc.identity_invalid or "找不到" in exc.reason:
                    _emit({"event": "watch_ended", "reason": exc.reason})
                    return 0
                # 暫時性失敗（Hub 重啟、斷網）：stderr 記錄後重試，不發事件
                _log(f"暫時性錯誤，{TRANSIENT_RETRY_SECS:.0f}s 後重試：{exc.reason}")
                time.sleep(TRANSIENT_RETRY_SECS)
            except KeyboardInterrupt:
                return 0
            if self.args.max_events and self.emitted >= self.args.max_events:
                _emit({"event": "watch_ended", "reason": "已達 max-events 上限"})
                return 0


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Chatroom 通知 watcher（常駐）")
    p.add_argument("--room", help="要監看的 room_id；省略時只監看指派")
    p.add_argument(
        "--after-seq", type=int, default=None,
        help="起始游標；預設沿用 bridge state 的讀取游標（唯讀）",
    )
    p.add_argument(
        "--all-messages", action="store_true",
        help="每則訊息都發事件（舊行為）；預設只在被 @mention 時發，"
             "其餘訊息由 agent 用 chatroom_read 自行讀取",
    )
    p.add_argument(
        "--no-join-events", dest="join_events", action="store_false",
        help="有人加入房間時不發 member_joined 事件（預設會發）",
    )
    p.add_argument(
        "--include-system", action="store_true",
        help="連 system 訊息（加入/離開）也發事件；預設略過",
    )
    p.add_argument(
        "--no-assignments", dest="assignments", action="store_false",
        help="不監看指派（預設會一併監看）",
    )
    p.add_argument(
        "--codex-thread",
        help="把每個事件經 `codex queue` 排入指定的 Codex session（外部喚醒）。"
             "該 thread 需已有至少一輪對話。⚠️ Codex 的 session key 已動態化，"
             "此模式無法辨識 Codex 自己的發言（可能被自己喚醒）——app 開著時"
             "優先用 app 內建的 Codex 轉送（有 kind 過濾防迴圈），這裡是備援",
    )
    p.add_argument(
        "--gemini-queue", action="store_true",
        help="把事件經 `agy -p` 送進 Gemini（antigravity CLI）的對話（外部喚醒）。"
             "未指定對話時第一次起新對話並記下 conversation_id，之後接續同一段",
    )
    p.add_argument(
        "--gemini-conversation",
        help="固定要接續的 agy conversation id（也可用環境變數 "
             "CHATROOM_GEMINI_CONVERSATION）；給了就隱含 --gemini-queue",
    )
    p.add_argument(
        "--once", action="store_true",
        help="一次性模式：等到第一批事件就整批印出並以 exit 0 結束（給互動介面"
             "當背景任務用，行程結束時才會喚醒 agent）。游標印出後才前進、"
             "跨行程保存；不啟用 codex／gemini queue 注入",
    )
    p.add_argument(
        "--timeout", type=float, default=None,
        help="--once 專用：逾時仍無事件就印 {\"event\":\"timeout\"} 並 exit 0，"
             "讓 agent 重掛",
    )
    p.add_argument(
        "--max-events", type=int, default=0,
        help="發出 N 個事件後結束進程（0=不限；Codex 同步等待用 1）",
    )
    p.add_argument(
        "--poll-timeout", type=float, default=50.0,
        help="單次 long-poll 秒數（Hub 上限 55）",
    )
    p.add_argument(
        "--idle-interval", type=float, default=15.0,
        help="沒有 room 可 long-poll 時，指派輪詢的間隔秒數",
    )
    p.add_argument(
        "--heartbeat", type=float, default=120.0,
        help="每 N 秒替已 join 的房間刷 heartbeat（0=關閉）。預設遠小於 Hub 的"
             "閒置時限（600 秒），否則抖動一次就被移出；codex／gemini 模式另外"
             "會依 Hub 回報的時限取不超過其 1/3",
    )
    p.add_argument(
        "--kind", choices=["claude", "codex", "gemini"],
        help="本 watcher 服務的 agent 種類（決定 session 身分怎麼解析）。"
             "省略時取環境變數 CHATROOM_AGENT_KIND。⚠️ 不要靠共用的 .env 補"
             "這個值——一份檔只能填一個 kind，另一種 agent 的 watcher 就會"
             "頂著錯的身分跑（填 claude 時 Codex watcher 會沿用"
             "CLAUDE_CODE_SESSION_ID，直接與母 Claude session 撞 key）",
    )
    p.add_argument(
        "--label",
        help="指派掃描清單上顯示的名稱；省略時取 CHATROOM_DEFAULT_NAME",
    )
    p.add_argument(
        "--env-file",
        help="連線資訊（CHATROOM_URL / CHATROOM_TOKEN）從這個檔讀，"
             "等同設定 CHATROOM_ENV_FILE。⚠️ kit 裝出來的 watcher **必須**帶"
             "這個：它跑的是 venv/Lib/site-packages 裡那支，load_env_file 從"
             "那裡往上推出來的根是 venv/Lib，kit 根目錄不在候選清單裡；而 cwd"
             "是使用者自己的專案，往上三層也碰不到。少了它會靜靜退回"
             "127.0.0.1:8787，一個字都不會報",
    )
    return p


def main(argv: list[str] | None = None) -> int:
    # parse 要在 load 之前：--env-file 得先落進環境，load_env_file 才看得到它。
    # 反過來的順序下那個旗標永遠來不及影響載入，而它不會報錯——只會讓 watcher
    # 連去預設的 127.0.0.1。build_parser 沒有任何相依於環境變數的 default，
    # 所以提前 parse 不改變其他旗標的語意
    args = build_parser().parse_args(argv)
    if args.env_file:
        os.environ["CHATROOM_ENV_FILE"] = args.env_file
    load_env_file()  # 只補缺，不覆寫——所以命令列的顯式值要在它之後才蓋得掉
    # 第一行就報版本：測試端回報問題時，「你手上的 kit 是哪一份」必須是
    # 從 log 開頭就答得出來的問題，而不是事後去比對檔案時間
    print(f"[watch] chatroom-mcp {version_string()}", file=sys.stderr, flush=True)
    if args.kind:
        os.environ["CHATROOM_AGENT_KIND"] = args.kind
    if args.label:
        os.environ["CHATROOM_DEFAULT_NAME"] = args.label
    return Watcher(args).run()


if __name__ == "__main__":
    raise SystemExit(main())
