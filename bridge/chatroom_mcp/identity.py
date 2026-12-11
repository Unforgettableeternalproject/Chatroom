"""Session 身分解析（server.py 與 watch.py 共用）。

session_key 決定「你是誰」：Hub 的 join 冪等、assignment 指派、
state 檔命名全都掛在這把 key 上。解析邏輯只能有一份——
bridge 主體與 watcher 若各自實作，一旦歧異就會變成兩個身分。
"""

from __future__ import annotations

import errno
import hashlib
import json
import os
import socket
import re
import sys
import uuid
from pathlib import Path


def agent_kind() -> str:
    return os.environ.get("CHATROOM_AGENT_KIND", "other")


# kind → 該平台提供原生 session 身分的環境變數，依優先序。
#
# **只查自己這個 kind 的那幾個**——這張表的形狀本身就是那條隔離規則：
# 想加一個變數就得先決定它屬於哪個 kind，沒有「順便也看一下別人的」這種寫法。
_PLATFORM_SESSION_VARS: dict[str, tuple[tuple[str, str], ...]] = {
    "claude": (("claude", "CLAUDE_CODE_SESSION_ID"),),
    # 備援：Codex 0.167.2 實測拉起的 MCP 子進程環境沒有任何 CODEX_* 變數
    # （CODEX_THREAD_ID 只注入 shell 工具）。thread id 的實際管道是 tool call
    # 的 `_meta`，見 codex_thread_id_from_meta
    "codex": (("codex", "CODEX_THREAD_ID"), ("codex", "CODEX_SESSION_ID")),
    # Gemini（antigravity CLI，指令 agy）。ANTIGRAVITY_CONVERSATION_ID 只注入
    # agy 的 shell 工具子進程；**MCP 子進程實測（v1.3.0-rc2）沒有繼承它**，所以
    # 這裡只是備援（手動注入或日後 agy 改版時有效），主要來源是本機 presence
    # 推導（見 gemini_presence_conversation）。兩者都沒有時退回每進程各自生成，
    # 可用 CHATROOM_SESSION_KEY 固定身分。對外 key 為 `gemini-<conversation id>`，
    # App 常駐轉送（gemini_dispatch）以同一把 key 認人
    "gemini": (("gemini", "ANTIGRAVITY_CONVERSATION_ID"),),
}

_UUID_RE = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
)


def codex_thread_id_from_meta(meta: object) -> str | None:
    """從 Codex tool call 的 ``params._meta`` 取 thread id（裸 UUID）。

    實測（Codex 0.167.2 的 `codex exec`）：每次 `tools/call` 的 `_meta` 帶
    ``threadId``，以及 ``x-codex-turn-metadata.thread_id``；`initialize` 與
    `tools/list` 沒有。0.172.0 為讀碼確認（`MCP_TOOL_THREAD_ID_META_KEY`），
    未實測。優先 ``threadId``，次選 turn-metadata；非 UUID 形狀一律不採用。
    **呼叫端負責只在 kind 為 codex 時呼叫**——這裡不判 kind。
    """
    if not isinstance(meta, dict):
        return None
    turn = meta.get("x-codex-turn-metadata")
    candidates = (meta.get("threadId"), turn.get("thread_id") if isinstance(turn, dict) else None)
    for value in candidates:
        if isinstance(value, str) and _UUID_RE.match(value):
            return value
    return None


def _agy_cli_root() -> Path:
    """agy CLI 資料根。App 端 gemini_dispatch.dart 掃的是同一個位置。"""
    return Path.home() / ".gemini" / "antigravity-cli"


def _lock_is_held(path: Path) -> bool:
    """presence lock 檔現在是否被某個進程持有。**只探測，不持有 agy 的鎖。**

    與 App 端 ``isGeminiConversationRunning`` 同判準：檔案存在不代表活著
    （0 bytes、進程結束後殘留），要看 OS lock。

    - Windows：讀第 1 個 byte。被鎖範圍的讀取失敗（ERROR_LOCK_VIOLATION=33，
      Python 端表現為 errno EACCES）即為被持有。讀取不取得任何鎖。
    - POSIX：只能用非阻塞 shared lock 探測——取得成功就立刻放掉（短暫持有
      shared lock，只會讓同瞬間要 exclusive 的人重試一次）。**該路徑未對
      agy 實測**，語意（lockf／flock）取自 App 端同樣的假設。
    - 其他錯誤（檔案消失、權限）一律視為「無法證明被鎖」。
    """
    try:
        fh = open(path, "rb", buffering=0)
    except OSError:
        return False
    try:
        if sys.platform == "win32":
            try:
                fh.read(1)
            except OSError as exc:
                # Python 的 read 走 CRT：ERROR_LOCK_VIOLATION(33) 會被映成
                # errno EACCES 且不帶 winerror（實測）；檔案已成功開啟，所以
                # 這裡的 EACCES 只可能是被鎖範圍，兩種形態都收
                return (getattr(exc, "winerror", None) == 33
                        or exc.errno == errno.EACCES)
            return False
        import fcntl  # POSIX 才有

        try:
            fcntl.lockf(fh, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except OSError:
            return True
        try:
            fcntl.lockf(fh, fcntl.LOCK_UN)
        except OSError:
            pass
        return False
    finally:
        fh.close()


# 已在 stderr 說過的「推不出來」原因：重試時同一個原因只講一次，不洗版
_reported_reasons: set[str] = set()


def _report_once(message: str) -> None:
    if message not in _reported_reasons:
        _reported_reasons.add(message)
        print(message, file=sys.stderr)


def gemini_presence_conversation() -> str | None:
    """從本機 presence 推出目前的 agy CLI 對話 id（裸 UUID）；推不出來回 None。

    agy 的 MCP 子進程拿不到 ``ANTIGRAVITY_CONVERSATION_ID``，但進行中的對話
    會持有 ``<根>/presence/<conversation_id>.lock`` 的 OS 鎖。檔名須為 UUID，
    篩出「目前被鎖住」者，**恰好一個才採用**。0 個或多個都不猜——不拿
    「最近修改的對話」當 tie-break，猜錯就是綁到別人的對話，且沒有任何錯誤。
    推不出來時在 stderr 留一行原因（同原因只講一次），呼叫端退回隨機 key。

    **本函式不快取**：agy 起 MCP 時多半還沒取得鎖，所以「推不出來」只是
    「現在還沒有」。固定身分由 SessionKeyResolver 負責（推到才固定）。
    """
    presence = _agy_cli_root() / "presence"
    try:
        entries = sorted(presence.glob("*.lock"))
    except OSError:
        entries = []
    held = [p.stem for p in entries if _UUID_RE.match(p.stem) and _lock_is_held(p)]
    if len(held) == 1:
        return held[0]
    if not held:
        _report_once(f"[chatroom] 無法由 presence 推得 agy 對話：{presence} 沒有被鎖住的"
                     "對話 lock；暫用隨機 session key，之後會重試（可用 "
                     "CHATROOM_SESSION_KEY 固定）")
    else:
        _report_once(f"[chatroom] 無法由 presence 推得 agy 對話：{presence} 同時有 "
                     f"{len(held)} 個對話被鎖住，不猜；暫用隨機 session key，請以 "
                     "CHATROOM_SESSION_KEY 固定身分")
    return None


def native_session_key(kind: str | None = None) -> str | None:
    """不含隨機退路的解析：顯式 key ＞ 平台環境變數 ＞（gemini）presence 推導。

    推不出來回 None。session_key 與 SessionKeyResolver 共用這一份。
    """
    if kind is None:
        kind = agent_kind()
    env = os.environ.get("CHATROOM_SESSION_KEY")
    if env:
        return env
    for allowed_kind, var in _PLATFORM_SESSION_VARS.get(kind, ()):
        platform_sid = os.environ.get(var)
        if platform_sid:
            return f"{allowed_kind}-{platform_sid}"
    if kind == "gemini":
        conversation = gemini_presence_conversation()
        if conversation:
            return f"gemini-{conversation}"
    return None


class SessionKeyResolver:
    """進程內的 session key：推得到就固定，推不到就用一把穩定的退路。

    bridge 與 watcher 各持一份。gemini 的身分要等 agy 取得 presence 鎖才推得
    出來，而 MCP 啟動時通常還沒有——所以**不能在啟動時定案**：推不出來時每次
    ``get()`` 重試，退路 key 在進程內固定（別每次換）。其他 kind 沒有這個
    時序問題，第一次解析就固定，行為與過去相同。一旦推到，之後不再改。
    """

    def __init__(self, kind: str | None = None) -> None:
        self._kind = kind
        self._fixed: str | None = None
        self._fallback: str | None = None

    @property
    def kind(self) -> str:
        return self._kind if self._kind is not None else agent_kind()

    @property
    def final(self) -> bool:
        """身分已固定，不會再變（可放心依它快取檔案位置）。"""
        return self._fixed is not None

    def get(self) -> str:
        if self._fixed is not None:
            return self._fixed
        kind = self.kind
        native = native_session_key(kind)
        if native:
            self._fixed = native
            return native
        if self._fallback is None:
            self._fallback = f"{kind}-{uuid.uuid4().hex[:12]}"
        if kind != "gemini":
            self._fixed = self._fallback
        return self._fallback


def session_key(kind: str | None = None) -> str:
    """解析本進程的 session 識別。

    優先序：
    1. 顯式 ``CHATROOM_SESSION_KEY``——固定人格身分（特殊部署／測試用）。
       注意這是進程層級的設定：寫進專案 `.mcp.json` 會讓同專案所有 session
       共用同一把 key，因 join 冪等而合併成同一個 participant，訊息混流。
    2. agent 平台的 session id——**每個 kind 只認自己的那個變數**：

       - Claude Code 把 ``CLAUDE_CODE_SESSION_ID`` 傳進 MCP 進程環境
         （2026-08-28 實測）
       - Codex：``CODEX_THREAD_ID``／``CODEX_SESSION_ID`` 只當備援。實測
         Codex 0.167.2 拉起的 MCP 子進程環境沒有它們；thread id 來自 tool
         call 的 ``_meta``（server.py 讀取，且對外用裸 UUID、不加前綴，
         與 App 掃到的 writer lock 同值）。見 codex_thread_id_from_meta

       - Gemini（agy）：key 為 ``gemini-<conversation id>``。
         ``ANTIGRAVITY_CONVERSATION_ID`` 優先，但實測 agy 的 MCP 子進程**不繼承**
         它；繼承不到時由本機 presence 推導（唯一被鎖住的對話才採用，
         見 gemini_presence_conversation），推不出來才退到第 3 層

       以它當識別符，同一個 session 重連時身分與游標延續，新 session 天然
       是新 participant。

       **跨 kind 一律不採用。** 從 Claude session 的 shell 拉起的 Codex 會
       「繼承」到母 session 的 ``CLAUDE_CODE_SESSION_ID``，反方向同理；
       不設防的話兩個進程撞同一把 key，而 join 冪等會把它們合併成同一個
       participant——訊息混流，兩邊都不會報錯。
    3. 每進程各自生成——最後防線。多開 session 必須是不同的 participant；
       若沿用機器層級共用 keyfile，多個 session 會因 join 冪等合併成同一身分。

       ⚠️ 但**落到這一層就是 G1 那個病**：進程重啟換一把新 key，於是指派送到
       舊 key 上、監看掛在新 key 上，永遠不會醒且沒有任何錯誤訊息。它只該是
       「這個平台沒有提供原生身分」時的退路，不該是常態。
    """
    if kind is None:
        kind = agent_kind()
    return native_session_key(kind) or f"{kind}-{uuid.uuid4().hex[:12]}"


def state_filename(session_key: str) -> str:
    """session_key → 安全的 state 檔名。

    直接拿 key 前綴當檔名有兩個洞：前綴相同的兩把固定 key 會共用同一個檔案、
    互相覆蓋身分與游標；key 含路徑分隔符或 Windows 非法字元時路徑直接壞掉。
    改成「可讀 slug + 全長雜湊」——slug 只為了人眼辨識，唯一性靠雜湊保證。
    """
    digest = hashlib.sha256(session_key.encode("utf-8")).hexdigest()[:16]
    slug = re.sub(r"[^A-Za-z0-9_-]+", "", session_key)[:24]
    if slug:
        return f"state-{slug}-{digest}.json"
    return f"state-{digest}.json"


def state_path(session_key: str) -> Path:
    """state 檔位置：顯式 ``CHATROOM_STATE_PATH`` 優先，否則跟著 session_key 走。

    這是「依 key 算出來的名字」，**不保證身分真的存在那裡**——身分可以在
    建檔之後被 Hub 改寫（見 resolve_state_path）。要讀既有身分請用那一支。
    """
    override = os.environ.get("CHATROOM_STATE_PATH")
    if override:
        return Path(override)
    return Path.home() / ".chatroom" / state_filename(session_key)


def resolve_state_path(session_key: str) -> Path:
    """找出**真的存放這把 key 的身分**的 state 檔。

    檔名由建檔當下的 key 決定，但那把 key 會變：用 ``assignment_id`` 加入
    房間時 Hub 會回一把 canonical session_key，bridge 把它寫進檔案內容；
    之後行程重啟拿到新的平台 session id，算出來的檔名就與實際存放位置對不
    上，身分看起來憑空消失（2026-08-29 實測，MCP 重連後房內身分全失）。

    **檔名不是權威，內容裡的 ``session_key`` 才是。** 依 key 算出的名字仍是
    第一順位；找不到時掃同目錄，取內容自報 key 等於自己的那一份。

    找到之後就地使用、不改名：改名要跟同時在讀這個檔的 watcher 搶，而搶輸
    的代價（身分再次消失）比檔名不好看嚴重得多。
    """
    preferred = state_path(session_key)
    if preferred.exists() or os.environ.get("CHATROOM_STATE_PATH"):
        return preferred
    try:
        candidates = sorted(preferred.parent.glob("state-*.json"))
    except OSError:
        return preferred
    for path in candidates:
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(raw, dict) and raw.get("session_key") == session_key:
            return path
    return preferred


def host_name() -> str:
    """這台機器的名字，自報給 Hub 用。

    指派 UI 靠它把「我這台機器上的 agent」與「別人機器上的」分開——指派是
    私人房的入場券，把別人的 agent 指派進來，等於把房裡的內容送出去。
    可用 CHATROOM_HOST_NAME 覆寫（容器裡的 hostname 多半是無意義的隨機碼）。

    ⚠️ 這是**自報**的值，僅供辨識與分組，不是授權依據。信任邊界仍是 token。
    """
    override = os.environ.get("CHATROOM_HOST_NAME", "").strip()
    if override:
        return override[:200]
    try:
        return (socket.gethostname() or "")[:200]
    except OSError:
        # 取不到就留空。空值在 UI 上是「未知裝置」——不能當成本機，那會讓
        # 每一台取不到主機名的機器都混進本機清單
        return ""
