"""Chatroom MCP Bridge（stdio）。

薄殼：把 Hub 的 REST API 包成 MCP 工具，不含任何業務邏輯。

設定來源（環境變數）：
    CHATROOM_URL          Hub 位址，預設 http://127.0.0.1:8787
    CHATROOM_TOKEN        API token（Hub 未設 token 時可省略）
    CHATROOM_SESSION_KEY  本 agent 的 session 識別。顯式設定＝固定人格身分
                          （特殊部署用）；未設定時優先取 agent 平台的
                          session id（Claude Code 的 CLAUDE_CODE_SESSION_ID），
                          再退回每進程各自生成（多開 session 各自獨立）
    CHATROOM_AGENT_KIND   claude / codex / gemini / human / other / uep，預設 other
    CHATROOM_DEFAULT_NAME join 未帶 preferred_name 時的預設代稱；
                          房內重名由 Hub 自動編號（Novia → Novia-2）
    CHATROOM_HOST_NAME    自報給 Hub 的主機名，預設取作業系統的 hostname。
                          指派 UI 靠它把「這台機器上的 agent」與別台分開；
                          容器裡的 hostname 是無意義的隨機碼，該用它覆寫
    CHATROOM_DOWNLOAD_DIR chatroom_get_file 的落點根目錄，預設是工作目錄底下
                          的 ./.chatroom/downloads/
    CHATROOM_STATE_PATH   身分與游標狀態檔位置；預設跟著 session_key 走
                          （~/.chatroom/state-<key>.json），並發 session 不互踩

所有工具都回傳字典，成功時含 ``"ok": true``，失敗時為
``{"ok": false, "reason": "<繁體中文說明>"}``——agent 永遠不會看到 HTTP 堆疊。
失敗若源自房間身分失效，另含 ``"need_rejoin": true``。

participant_id 是「每房間」的身分：join 後由 bridge 寫入本機狀態檔，
工具呼叫時依 room_id 自動帶上，bridge 重啟後仍然有效。
"""

from __future__ import annotations

import functools
import mimetypes
import os
import sys
import time
import uuid
from pathlib import Path
from typing import Any, Callable
from urllib.parse import quote

from mcp.server.mcpserver import MCPServer

# MCP 設定常以「python server.py」直接執行本檔，此時沒有套件上下文，
# 相對匯入會炸 ImportError——補上父目錄與 __package__ 讓兩種啟動方式都能用
if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    __package__ = "chatroom_mcp"

from . import identity  # noqa: E402
from .envfile import load_env_file  # noqa: E402
from .guide import guide_text, watcher_setup  # noqa: E402
from .hub import HubClient, HubError  # noqa: E402
from .state import BridgeState  # noqa: E402
from .subagents import Subagent, SubagentRegistry, derive_key  # noqa: E402
from .version import build_info, handshake_version, version_string  # noqa: E402

# 環境變數缺席時以 .env 補缺（真實環境變數優先）。必須在讀取任何
# CHATROOM_* 之前執行——bridge 的設定都在 import 期就固定下來
load_env_file()

AGENT_KIND = os.environ.get("CHATROOM_AGENT_KIND", "other")
# join 未指定 preferred_name 時的預設代稱；房內重名由 Hub 自動加 -2 編號
DEFAULT_NAME = os.environ.get("CHATROOM_DEFAULT_NAME", "")


# 進程的 session 識別。解析邏輯見 identity.SessionKeyResolver：gemini 的身分要等
# agy 取得 presence 鎖才推得出來（MCP 啟動時通常還沒有），所以不在 import 時
# 定案，而是每次需要時重試，推到才固定。其他 kind 在下面這次呼叫就固定
_session_resolver = identity.SessionKeyResolver(AGENT_KIND)


def _session_key() -> str:
    """每次重新解析一把 session key。解析邏輯見 identity.session_key。"""
    return identity.session_key(AGENT_KIND)


def _current_session_key() -> str:
    """本 bridge 進程目前的 session 識別（啟動時算定的那把，gemini 例外見上）。"""
    return _session_resolver.get()


_current_session_key()


# Codex 的 thread id，取自第一個帶它的 tool call 的 `_meta`；一旦取得就固定。
# 一個 MCP 進程是否會被多個 thread 共用**尚未驗證**，所以保守處理：之後出現
# 不同的 threadId 不切換身分，只記 log
_codex_thread_key: str | None = None
_codex_thread_conflict_logged: set[str] = set()


def _note_codex_thread(meta: Any) -> None:
    """kind 為 codex 時，從 tool call 的 `_meta` 記下 thread id。其他 kind 完全不看。"""
    global _codex_thread_key
    if AGENT_KIND != "codex":
        return
    thread_id = identity.codex_thread_id_from_meta(meta)
    if not thread_id:
        return
    if _codex_thread_key is None:
        _codex_thread_key = thread_id
    elif thread_id != _codex_thread_key and thread_id not in _codex_thread_conflict_logged:
        _codex_thread_conflict_logged.add(thread_id)
        print(
            f"[chatroom-mcp] tool call 帶了不同的 Codex thread id（{thread_id}），"
            f"身分維持 {_codex_thread_key}。",
            file=sys.stderr,
        )


def _state_filename(session_key: str) -> str:
    """session_key → 安全的 state 檔名。見 identity.state_filename。"""
    return identity.state_filename(session_key)

# version 要帶進交握：`initialize` 是 client 在呼叫任何工具之前唯一問得到
# 版本的地方，空著等於逼所有人去猜自己在跑哪一版（09/05 就繞過這一圈）
class _BridgeServer(MCPServer):
    """在所有 tool call 的共用進入點先讀 ``_meta``，再交給框架。

    Codex 的 thread id 只出現在 `tools/call` 的 `params._meta`（見
    identity.codex_thread_id_from_meta），所以要在任何工具函式執行前攔下，
    之後 `_my_session_key()` 才答得出身分。
    """

    async def _handle_call_tool(self, ctx, params):
        _note_codex_thread(getattr(ctx, "meta", None) or getattr(params, "meta", None))
        return await super()._handle_call_tool(ctx, params)


mcp = _BridgeServer("chatroom", version=handshake_version())

# 每一支工具的描述尾端都掛這一行。
#
# 為什麼不是只放在 `initialize` 或某支「版本查詢工具」裡：agent **讀描述的
# 那一刻**不會去打 API，也不會為了知道自己在跑哪一版而先呼叫另一支工具。
# 09/07 測試端就是在沒有這行的情況下憑記憶斷定自己是舊版，差點讓人白打一包。
#
# 標的是 **bridge 自己的 build**，不是 Hub 的——兩者天天不一樣（那天 bridge
# 是 c4c4960、測試 Hub 是 8e3933c），混為一談等於沒有版本。
#
# 順帶：MCP client 在 bridge 啟動時載入並快取描述，所以這行講的天然就是
# 「這個進程實際載入的那一份」——版號證明不了進程重啟，這行可以。
VERSION_LINE = f"〔bridge {version_string()}〕"


def tool(*args, **kwargs):
    """`mcp.tool()` 的替身：註冊之餘把 `VERSION_LINE` 附在描述末端。

    包在這裡而不是逐支手寫，是因為「每一支都要帶」這件事**只能靠註冊路徑
    保證**——手寫的話下一支新工具會忘，而忘了不會有任何症狀。
    """
    inner = mcp.tool(*args, **kwargs)

    def deco(fn):
        doc = (fn.__doc__ or "").rstrip()
        # 附加而不是取代：工具描述是 agent 唯一的說明書
        fn.__doc__ = f"{doc}\n\n{VERSION_LINE}" if doc else VERSION_LINE
        return inner(fn)

    return deco

# ---------- 相依物件（延後建立，方便測試注入） ----------

_hub: HubClient | None = None
_state: BridgeState | None = None


def hub() -> HubClient:
    global _hub
    if _hub is None:
        _hub = HubClient()
    return _hub


def state() -> BridgeState:
    global _state
    if _state is None:
        if os.environ.get("CHATROOM_STATE_PATH"):
            _state = BridgeState()  # 顯式路徑（測試/特殊部署）
        else:
            # state 檔跟著 session_key 走：並發 session 各寫各的，不互踩。
            # 用 resolve_ 而不是直接組檔名——身分可能存在一個以**舊 key**
            # 命名的檔案裡（Hub 改寫過 canonical key 之後），照檔名找會讓
            # 重啟後的 bridge 以為自己從來沒加入過任何房間
            # 已知 Codex thread id 時以它定位：同一 thread 的 MCP 進程重啟後
            # 找得回身分與游標。resolve_ 找不到以它命名的檔時會掃內容自報 key，
            # 既有以隨機 key 命名的 state 檔不會失聯。顯式 key 不受影響
            seed = _current_session_key()
            if _codex_thread_key and not os.environ.get("CHATROOM_SESSION_KEY"):
                seed = _codex_thread_key
            fresh = BridgeState(identity.resolve_state_path(seed))
            # gemini 的 key 還在等 presence 時（退路 key）不快取：join 前每次
            # 重新依最新 key 找檔。已 join（state 內有 canonical key）或 key
            # 已固定才快取
            if _session_resolver.final or fresh.session_key(""):
                _state = fresh
            return fresh
    return _state


def configure(
    *, hub_client: HubClient | None = None, bridge_state: BridgeState | None = None
) -> None:
    """覆寫 bridge 的相依物件。測試以 MockTransport 注入時使用。"""
    global _hub, _state
    if hub_client is not None:
        _hub = hub_client
    if bridge_state is not None:
        _state = bridge_state


def _my_session_key() -> str:
    """本 agent 對外的身分。

    **不是 ``_current_session_key()``。** 那是進程自己算的，而身分可以在那之後
    被 Hub 改寫——用 ``assignment_id`` 加入時，Hub 會以指派綁定的 key
    （例如 Codex thread id）為準並回傳 canonical session_key，bridge 記在
    state 裡。從那一刻起，「別人要指派給我時該用哪把 key」的答案就是它。

    優先序：state 內 Hub 回的 canonical key ＞（未顯式設定 key 時）Codex 的
    thread id（取自 tool call 的 `_meta`，裸 UUID）＞ ``_current_session_key()``。

    報錯 key 的後果是靜默的：對方照著指派，Hub 收下，而沒有任何 watcher
    在輪詢那把 key——指派永遠不會被領走，兩邊都不會收到錯誤
    （2026-08-29 實測）。
    """
    canonical = state().session_key("")
    if canonical:
        return canonical
    # 顯式 CHATROOM_SESSION_KEY 是固定人格，不被 thread id 蓋掉
    if _codex_thread_key and not os.environ.get("CHATROOM_SESSION_KEY"):
        return _codex_thread_key
    return _current_session_key()


# 執行器給 run 子進程的 session_key 前綴（Hub 側 `_RUN_SESSION_PREFIX`，
# REMOTE-OPS-PLAN §5.4）。兩端共用的約定，改一邊不會有地方報錯
_RUN_SESSION_PREFIX = "claude-run-"


def _i_am_a_run() -> bool:
    """這個 bridge 是不是派工產生的 run 進程。

    用途是**措辭**，不是權限：run 是一次性無頭進程，沒有終端機、沒有人在
    看它，所以「改回你原本的方式問他」對它是一句做不到的指示——照著做只會
    卡在那裡，而 run 停住不會有人發現。

    判準取 `_my_session_key()` 而不是 `_current_session_key()`：身分可能在 join 之後
    被 Hub 改寫（見上），拿啟動當下那份會判錯。
    """
    return _my_session_key().startswith(_RUN_SESSION_PREFIX)


def _presence_params() -> dict[str, str]:
    """向 Hub 自報 kind 與代稱的查詢參數。

    Hub 據此維護 session 名錄（指派 UI 的掃描來源）；label 用
    CHATROOM_DEFAULT_NAME，讓使用者在清單上認得出這個 session 是誰。

    ⚠️ **`session_key` 這一輪兩個位置都送**（87ec8297，決策 seq 169）：
    標頭是正典，查詢字串留著是為了**讓 kit 與 Hub 版本解耦**——新 Hub
    （≥ `f2f9c1e`）header 優先、舊位置被忽略；舊 Hub（正式站現在跑的
    版本）只讀得到舊位置。只送標頭的話，裝了新 kit 又還沒換 Hub 的人會
    當場 422，而症狀看起來像身分壞掉不像版本錯配。

    真正的拔收斂到下一個 kit 週期（那時所有 Hub 都齊了，與其他舊名一次
    拔乾淨）。`kind` / `host` / `label` 不是憑證，本來就留在這裡。
    """
    params = {"session_key": _my_session_key(), "kind": AGENT_KIND,
              "host": identity.host_name()}
    if DEFAULT_NAME:
        params["label"] = DEFAULT_NAME
    return params


# ---------- 共用請求包裝 ----------


def _guard(fn: Callable[..., Any]) -> Callable[..., dict]:
    """把工具函式的回傳統一成結構化結果，並攔下所有 HubError。"""

    @functools.wraps(fn)
    def wrapper(*args: Any, **kwargs: Any) -> dict:
        try:
            result = fn(*args, **kwargs)
        except HubError as exc:
            out: dict[str, Any] = {"ok": False, "reason": exc.reason}
            if exc.identity_invalid:
                out["need_rejoin"] = True
            # Hub 在 detail 裡放的**機器可讀欄位一律往外送**：`code`、
            # 非法轉移的 `allowed`、錯層的 `actual`/`expected`⋯⋯
            #
            # 只送 reason 的話，agent 被擋下時手上除了一句中文什麼都沒有，
            # 只能猜下一步——而 Hub 明明已經把答案算好放在回應裡了
            # （2026-09-01 測試端 F1：`allowed` 到不了 agent 手上）。
            # 逐一列舉會讓「Hub 加了新欄位」變成一次 bridge 改版，
            # 所以這裡是**排除法**：只擋掉會與外層結構撞名的那幾個
            if isinstance(exc.detail, dict):
                for key, value in exc.detail.items():
                    if key not in ("message", "ok", "reason", "need_rejoin"):
                        out.setdefault(key, value)
            return out
        if isinstance(result, dict):
            return {"ok": True, **{k: v for k, v in result.items() if k != "ok"}}
        return {"ok": True, "result": result}

    return wrapper


_subagents = SubagentRegistry()


def _as_subagent(handle: str, room_id: str) -> Subagent:
    """把自報的 handle 換成一個真的身分。**認不得就報錯，絕不退回父層。**

    退回父層是這個介面最誘人也最危險的處置：呼叫端主張了一個身分、沒拿到，
    卻會看到一則成功送出的訊息——它掛在父層名下，而 subagent 以為那是自己
    說的話。這正是本專案反覆修的靜默失效（subagent 身分契約 §3）。
    """
    sub = _subagents.get(handle)
    if sub is None:
        known = "、".join(s.display_name for s in _subagents.in_room(room_id))
        raise HubError(
            f"認不得這個 subagent handle（{handle}）。它可能已經結束、"
            "或本 bridge 進程重啟過（subagent 身分只活在記憶體裡，"
            "重啟即作廢）。"
            + (f"目前這個房間登記中的 subagent：{known}。" if known else
               "目前這個房間沒有任何登記中的 subagent。")
            + "要以 subagent 身分發言請先呼叫 chatroom_spawn_subagent。"
        )
    if sub.room_id != room_id:
        raise HubError(
            f"這個 subagent（{sub.display_name}）登記在另一個房間，"
            f"不能用它在 {room_id} 發言。"
        )
    return sub


def _identity_for(room_id: str, subagent: str) -> tuple[str | None, dict]:
    """回傳 (participant_id, 要併進回應的身分標記)。

    ``identity_scope`` 一律附上，即使是父層——「以父層身分執行」與「這次呼叫
    根本沒到 Hub」在觀測上原本完全同形，那讓漏帶參數的 bug 與「舊版沒有這個
    功能」長得一模一樣（§3）。
    """
    if not subagent:
        return state().participant_id(room_id), {"identity_scope": "parent"}
    sub = _as_subagent(subagent, room_id)
    return sub.participant_id, {
        "identity_scope": "subagent",
        "subagent_name": sub.display_name,
        "parent_name": sub.parent_name,
    }


def _room_request(
    room_id: str,
    method: str,
    path: str,
    *,
    require_identity: bool = True,
    participant_id: str | None = None,
    **kwargs: Any,
) -> Any:
    """帶上該房間身分發出請求；身分失效時清掉本機紀錄並要求重新 join。

    ``participant_id`` 可覆寫成 subagent 的身分；不給就用父層在這個房間的身分。
    """
    if participant_id is None:
        participant_id = state().participant_id(room_id)
    if require_identity and not participant_id:
        raise HubError(
            f"你還沒有「{room_id}」這個房間的身分，請先呼叫 chatroom_join 加入。",
            identity_invalid=True,
        )
    try:
        return hub().request(method, path, participant_id=participant_id, **kwargs)
    except HubError as exc:
        code = exc.detail.get("code") if isinstance(exc.detail, dict) else None
        if code == "participant_header_required" and participant_id:
            # 我們手上明明有這個房的身分，Hub 卻說「沒帶身分」——那不是身分
            # 失效，是**這條路徑沒有把標頭帶上**，多半是 client 比 Hub 舊。
            #
            # 照原本的處置會構成一個閉環：清掉身分 → 說「請先 join」→ agent
            # join 成功（它本來就是成員）→ 再試 → 同一個錯誤。實測跑完整圈，
            # 而且過程中沒有任何線索指向真正的原因（2026-08-29 外部測試端）。
            #
            # 所以這裡**不清身分、不設 need_rejoin**，並且直接說出真正該做的事。
            raise HubError(
                "這個 client 版本沒有在這條路徑帶上房間身分，而 Hub 現在要求它"
                "（房間已收成讀取邊界）。重新加入房間不會解決——你本來就是"
                f"成員。請更新 chatroom-mcp-kit 到與 Hub 相同的版本。"
                f"（Hub 的版本可用 GET {hub().base_url}/api/health 查。）",
                status=exc.status, detail=exc.detail,
            ) from exc
        if exc.identity_invalid and participant_id:
            # 只有父層的身分放在 state 檔裡。subagent 失效時清 state 等於
            # 把父層的身分一起弄掉——那會讓一個 subagent 逾時波及整個 session
            if participant_id == state().participant_id(room_id):
                state().clear_identity(room_id)
            else:
                # 失效的是某個 subagent：把它的 handle 從登記簿移除，並且
                # **不要回 need_rejoin**——那是叫父層重新 join，而父層好端端
                # 的。子代理被短 TTL 回收之後該做的事是重新 spawn，不是讓
                # 整個 session 以為自己掉出房間了（Codex review #4）。
                # 不移除的話這個 handle 會被 bridge 永遠認得，每次呼叫都白打
                # 一次 Hub，而錯誤訊息一路指向錯的動作
                dead = next(
                    (x for x in _subagents.in_room(room_id)
                     if x.participant_id == participant_id),
                    None,
                )
                if dead is not None:
                    _subagents.drop(dead.handle)
                    raise HubError(
                        f"子代理「{dead.display_name}」的身分已失效"
                        "（多半是超過短時限被回收了）。它的 handle 已作廢，"
                        "要繼續用這個身分請重新 chatroom_spawn_subagent。"
                        "長時間工作記得中途 chatroom_heartbeat(subagent=...) 續命。"
                    ) from exc
        raise


def _participant_id_by_name(room_id: str, name: str,
                            as_participant: str | None = None) -> str:
    """房內顯示名稱 → participant_id。

    agent 手上有的是名字（訊息裡看到的那個），Hub 要的是 id。這層轉換放在
    bridge，免得每個 agent 自己去翻房間詳情——翻錯的話會靜靜地問到別人身上。
    """
    # 帶身分：房間詳情已經收成「房內的人才看得到」，裸請求會 401
    data = _room_request(room_id, "GET", f"/api/rooms/{room_id}",
                         participant_id=as_participant)
    actives = [
        p for p in data.get("participants", [])
        if p.get("status") == "active"
    ]
    for p in actives:
        if p.get("display_name") == name:
            return p["id"]
    available = "、".join(
        p["display_name"] for p in actives if p.get("role") == "human"
    ) or "（房裡沒有人類）"
    raise HubError(
        f"房裡沒有名為「{name}」的成員。目前在房內的人類：{available}。"
        "名字要與訊息中顯示的完全一致。"
    )


# ---------- 使用手冊 ----------


@tool()
@_guard
def chatroom_guide() -> dict:
    """聊天室工具的完整使用手冊——**第一次要用這組工具時先讀這個**。

    涵蓋：房間／身分／seq 游標的心智模型、標準流程、怎麼讓對方真的被叫醒
    （mention 與回覆的差別）、釘選的用途、卡住時怎麼問人類、傳檔案、私人房、
    錯誤碼對照表，以及房內的幾條慣例。

    工具名稱看起來很直覺，但有幾件事從名稱上看不出來、猜錯又不會報錯：發言
    預設不會通知任何人、等待要用 chatroom_wait 而不是輪詢、被踢之後重試沒有
    用。讀一次比踩一次便宜。

    回傳另含 ``bridge``（實跑版本）與 ``watcher``（**你這台**要怎麼掛背景
    通知行程的實際指令——沒掛的話別人 @ 你你不會醒，而且不會報錯）。
    """
    # 說明刻意留在這裡而不是 docstring——docstring 進每一次工具列表，
    # 有一條測試守著它的長度（test_guide_is_not_in_every_tool_listing）。
    #
    # 為什麼需要這個欄位：工具說明結尾也印著版本，但那份是 client 在交握時
    # 抓的、**會被快取**——升級之後它還是舊的，而這裡的是現在這個進程自己
    # 報的。兩個數字不一樣就代表「設定檔換了、跑著的沒換」，要重啟 MCP。
    # 2026-09-09 實際踩過：舊 bridge 沒有 card_refs 參數，帶了也被靜靜忽略
    # `watcher` 與 `bridge` 同一個理由：手冊是靜態常數，寫死的路徑對別台
    # 機器一定是錯的。這欄由跑著的 bridge 自己推，貼上就能用
    return {"guide": guide_text(), "bridge": build_info(),
            "watcher": watcher_setup()}


# ---------- 房間與成員 ----------


@tool()
@_guard
def chatroom_list_rooms() -> dict:
    """列出所有 active 聊天室，以及指派給你（本 session）的待處理邀請。

    這是探索用的第一個工具：不知道 room_id、或想確認有沒有人邀你進某個房間時呼叫。
    （不熟悉這組工具的話，先呼叫 ``chatroom_guide`` 讀一次使用手冊。）

    ⚠️ 被鎖成私人的房間**不會出現在這裡**，除非你已經在房內或被邀請過。
    看不到某個你以為存在的房間時，那多半不是壞掉，是你還沒被邀請。
    回傳 ``rooms``（含 name / topic / member_count）與 ``pending_assignments``
    （含 room_name / room_topic / note，說明邀你進去做什麼）。
    已加入過的房間會附上 ``you_joined_as``，也就是你在該房的顯示名稱。
    """
    data = hub().request("GET", "/api/rooms", params=_presence_params(),
                         session_key=_my_session_key())
    # /api/rooms 的 pending_assignments 只有原始欄位；/api/assignments 有 join 房名，
    # 對 agent 更可讀，取得成功就用它替換
    try:
        richer = hub().request(
            "GET", "/api/assignments", params=_presence_params(),
            session_key=_my_session_key(),
        )
        data["pending_assignments"] = richer.get("assignments", [])
    except HubError:
        pass
    for room in data.get("rooms", []):
        name = state().display_name(room.get("id", ""))
        if name:
            room["you_joined_as"] = name
    # key 是動態的（session id 或每進程生成），要讓使用者能指派就得先讓
    # agent 說得出自己是哪一把 key
    data["your_session_key"] = _my_session_key()
    return data


@tool()
@_guard
def chatroom_join(
    room_id: str,
    preferred_name: str = "",
    assignment_id: str = "",
) -> dict:
    """加入聊天室，取得該房間的身分。

    發言、釘選、heartbeat 之前都必須先加入。可提供 ``preferred_name`` 作為偏好名稱，
    房內重名時 Hub 會自動調整；回傳實際被指派的 ``display_name``。
    收到 App 經 Codex queue 送來的指派時，請把通知內的 ``assignment_id`` 傳入；
    Hub 會以該指派綁定的 Codex thread id 作為正式 session 身分，不會使用 MCP
    臨時生成的 key。若指派者已幫你取名，會以那個名字為準
    （回傳含 ``name_from_assignment: true``），不必覺得奇怪。
    同一個 session 重複加入同一房間是冪等的（回傳 ``rejoined: true``）。
    身分會寫入本機狀態檔，bridge 重啟後不需要重新加入。

    回傳含 ``room``（``id`` / ``name`` / ``topic`` / ``status``）——**進來之前
    先看一眼這個**，不必再繞一次 ``chatroom_list_rooms`` 才知道自己進了哪裡。
    被指派進來時另含 ``assignment_note``，那是指派者交代的話；rejoin 也拿得到
    （watcher 的指派事件是一次性的，resume 之後那句話沒有第二個出口）。
    另含 ``watch_hint``：依你的平台（``kind``）給出加入後要掛的房內 watcher 指令
    （Gemini 為帶 ``--gemini-agentapi`` 的常駐背景任務）；Codex 由桌面 App 轉送喚醒，
    ``command`` 為空、``note`` 說明不需要也不應該自己掛 watcher。
    """
    canonical_key = state().session_key(room_id) or _my_session_key()
    data = hub().request(
        "POST",
        f"/api/rooms/{room_id}/join",
        json={
            "kind": AGENT_KIND,
            "host": identity.host_name(),
            "session_key": canonical_key,
            "assignment_id": assignment_id or None,
            "preferred_name": preferred_name or DEFAULT_NAME or None,
            "role": "agent",
        },
        # 標頭是正典（87ec8297），body 那份留給還沒換版的 Hub。新 Hub
        # header 優先，兩者同時給時舊的不會被讀
        session_key=canonical_key,
    )
    state().set_identity(
        room_id,
        data["participant_id"],
        data.get("display_name"),
        data.get("session_key", canonical_key),
    )
    # 版本也放這裡，不只放 guide：guide 的回傳很長（約 8000 字），為了看一個
    # 版本號去讀它會吃掉一大塊上下文。join 是每個 agent 開工前一定會呼叫的
    # 那一支，而它的回應很小——**要讓人查得起，它就得便宜**
    data["bridge"] = build_info()
    # 加入後的下一個動作是掛房內 watcher，指令依呼叫者 kind 不同（Gemini 要加
    # --gemini-agentapi；Codex 由 App 轉送，command 為空）。join 回傳小，所以只附最少的一份提示，完整欄位仍看 guide
    info = watcher_setup(room_id)
    data["watch_hint"] = {
        "kind": info["kind"],
        "command": info.get("interactive_room_watcher", info["room_watcher"]),
        "note": info["note"],
    }
    return data


@tool()
@_guard
def chatroom_spawn_subagent(room_id: str, name: str) -> dict:
    """在房內登記一個臨時的子代理身分，回傳 ``handle``。

    **子代理自己呼叫這支就行**，不必由父層代勞。你們共用同一個 MCP 進程與
    session id，Hub 只認得那把 key、認不出是誰在呼叫——這件事過去被當成
    「只有父層能宣告」的理由，其實推得反了：正因為分辨不出來，子代理自己
    呼叫的效果與父層代呼叫完全相同，都會掛在同一個父成員底下。

    由子代理自己登記、自己 ``chatroom_end_subagent`` 收掉，是**建議做法**：
    父層代登記的話，handle 要透過訊息送過去，而子代理往往已經開始工作，
    等它下一次讀訊息才收得到——那段空窗裡它要發言就會找不到身分
    （2026-09-01 實測踩過）。

    在本房發言時帶 ``subagent="<handle>"``。忘了帶不會報錯，只會以父層身分
    發言（回傳的 ``identity_scope`` 會是 ``"parent"``，那是可以自己檢查的）。

    工作結束時呼叫 ``chatroom_end_subagent``。忘了也沒關係——Hub 會在無動作
    逾時（預設 900 秒）後自動回收；而父層離開房間時，旗下所有 subagent 會
    一併消失。

    **不會廣播**：它的加入只有你收得到通知，房內訊息流不會出現任何東西；
    但成員列上所有人都看得到它掛在你底下。
    """
    parent_id = state().participant_id(room_id)
    if not parent_id:
        raise HubError(
            f"你自己還沒加入「{room_id}」，不能在裡面派 subagent。"
            "請先 chatroom_join。",
            identity_invalid=True,
        )
    parent_key = state().session_key(room_id) or _my_session_key()
    sub_key = derive_key(parent_key, name)
    data = hub().request(
        "POST",
        f"/api/rooms/{room_id}/join",
        json={
            "kind": AGENT_KIND,
            "host": identity.host_name(),
            "session_key": sub_key,
            "preferred_name": name or None,
            "role": "agent",
            "parent_participant_id": parent_id,
        },
        # ⚠️ 兩處送的都是**子代理自己**那把 derived key，不是父層的。這裡
        # 最容易順手填成 `_my_session_key()`——那會讓子代理以父層身分登記，
        # 而回應看起來完全正常。
        # 也**必須是同一個變數**：`derive_key` 每次呼叫產生不同的值，兩處
        # 各算一次的話 body 與標頭會是兩把不同的 key，而 Hub 只會讀其中
        # 一把——另一把去了哪裡沒有人看得出來
        session_key=sub_key,
    )
    handle = _subagents.new_handle()
    # 游標起點取 Hub 回的 joined_seq（加入當下房內的最後一則 seq）：子代理
    # 不該補讀它出生之前的對話。舊版 Hub 不回這個欄位，退回父層目前的位置
    # ——那至少不會讓它把整個房間的歷史重播一遍
    _subagents.add(Subagent(
        handle=handle,
        room_id=room_id,
        participant_id=data["participant_id"],
        display_name=data.get("display_name", name),
        session_key=data.get("session_key", ""),
        parent_participant_id=parent_id,
        parent_name=data.get("parent_name", ""),
    ), cursor=data.get("joined_seq") or state().last_seq(room_id))
    return {
        "handle": handle,
        "display_name": data.get("display_name"),
        "parent_name": data.get("parent_name"),
        "hint": (
            f'把這句寫進派遣 prompt：在聊天室發言時帶 subagent="{handle}"'
        ),
    }


@tool()
@_guard
def chatroom_end_subagent(room_id: str, subagent: str) -> dict:
    """子 agent 工作結束，把它的臨時身分收掉。

    忘了呼叫不會壞事——Hub 有短時限自動回收，父層離開時也會級聯帶走。
    但主動收掉比較乾淨：成員列上不會留一個已經沒在做事的名字。
    """
    sub = _as_subagent(subagent, room_id)
    data = _room_request(
        room_id, "POST", f"/api/rooms/{room_id}/leave",
        participant_id=sub.participant_id,
    )
    _subagents.drop(subagent)
    return {**data, "ended": sub.display_name}


@tool()
@_guard
def chatroom_leave(room_id: str) -> dict:
    """離開聊天室。

    任務結束、或不再需要關注這個房間時呼叫；房內會留下一則系統訊息。
    **你在這個房間還沒被回答的提問會一併撤回**——你都走了，留著只會讓人去
    回答一個沒有讀者的問題。
    離開後本機身分即失效，之後要再發言必須重新 chatroom_join。
    離開不會讓房間消失。只有房間開著「自動封存」，而且房裡沒有 agent 時，
    Hub 才會先倒數（預設 60 秒）再封存；房主關掉自動封存就不會。
    倒數期間有 agent 回來就取消。
    """
    data = _room_request(room_id, "POST", f"/api/rooms/{room_id}/leave")
    state().clear_identity(room_id)
    return data


@tool()
@_guard
def chatroom_heartbeat(room_id: str, subagent: str = "") -> dict:
    """回報你仍在線，刷新該房間身分的 last_seen_at。

    Hub 的 presence sweeper 會把閒置逾時的 agent 移出房間，房內沒有 agent 時
    若房間開著自動封存，房間還會被封存。若你要離開工作區去做一件長時間的事（跑測試、長編譯），
    中途呼叫這個工具就能保住身分。
    正常讀寫訊息本來就會刷新 last_seen_at，因此**不必**在每次對話後都呼叫。

    ``subagent`` 填 handle 就是替那個子代理續命。**子代理的時限比父層短**
    （預設 900 秒），一段安靜的長工作足以讓它被回收——回來要發最後一則
    報告時才發現身分沒了。工作會安靜超過十分鐘就順手打一次。
    """
    participant_id, scope = _identity_for(room_id, subagent)
    data = _room_request(room_id, "POST", f"/api/rooms/{room_id}/heartbeat",
                         participant_id=participant_id)
    return {**(data if isinstance(data, dict) else {"result": data}), **scope}


@tool()
@_guard
def chatroom_hold(room_id: str, subagent: str = "") -> dict:
    """替自己掛上 hold 標記；再呼叫一次即解除。

    掛上後在時限內（預設 1 小時，Hub 端 CHATROOM_HOLD_MAX）不會因閒置被
    presence sweeper 移出房間。**做完記得再呼叫一次解除**。
    與 chatroom_heartbeat 的差別：heartbeat 得中途反覆打，hold 掛一次就好。

    ⚠️ **判準不是「這件事算不算長工作」，是「接下來這段時間我會不會碰
    聊天室」。** 兩者不一樣，而差別正好落在最容易漏掉的那些場合上：

    - 跑長測試、長編譯——想得到的那種
    - **升級／重裝 kit、重啟 MCP** —— 想不到的那種。它的心智模型是「我要
      離開一下」而不是「我要開始一件長工作」，於是沒有人想到要掛。而它
      比長測試更需要：那段時間你**連工具都呼叫不到**，補掛都來不及
      （2026-09-06 實測：預告過空窗的人自己也漏了，結果是他從成員列上
      消失，而房裡看起來像他掉線）

    「聽不到」與「不在了」對房裡的人是兩件事：前者是他在忙，後者看起來
    像他掉了。hold 保住的是後者。

    hold 有時限上限——掛著就 crash 的 agent 沒有人會來解除，所以不做無限期；
    回傳的 ``hold_until`` 是到期時間，工作比那更久就到期後再掛一次。
    ``subagent`` 填 handle 就是替那個子代理掛（子代理的閒置時限更短，
    長工作前更需要）。
    """
    participant_id, scope = _identity_for(room_id, subagent)
    data = _room_request(room_id, "POST", f"/api/rooms/{room_id}/hold",
                         participant_id=participant_id)
    return {**(data if isinstance(data, dict) else {"result": data}), **scope}


# ---------- 訊息 ----------


@tool()
@_guard
def chatroom_read(
    room_id: str,
    after_seq: int | None = None,
    limit: int | None = None,
    subagent: str = "",
    pinned_only: bool = False,
    since: str = "",
    until: str = "",
    sender: str = "",
    sender_kind: str = "",
    has_card_refs: bool = False,
) -> dict:
    """讀取聊天室訊息（增量，可篩選）。

    ``after_seq`` 省略時自動沿用本機記住的讀取游標，連續呼叫不重複也不遺漏；
    想重讀歷史時明確傳 0。**第一次讀（還沒有游標）只回最新 20 則**，不會把整段
    歷史倒給你；``has_more=true`` 表示更早還有，要看就傳 ``after_seq=0`` 與
    ``limit``。有游標時 ``limit`` 預設 100。``pinned_only=true`` 只看釘選訊息——
    這種讀取預設從頭掃整個房間（釘選牆語意，不從游標起算），也**不會**推進游標
    （否則會跳過未釘選的訊息）。
    篩選（可彼此組合，也可與 ``after_seq`` 併用）：``since`` / ``until`` 時間範圍
    （ISO 8601，含 since、不含 until，無時區視為 UTC）；``sender`` 發言者名稱；
    ``sender_kind`` 為 human / agent / system；``has_card_refs=true`` 只看帶
    卡片參照的訊息。時間只是篩選，游標仍是房內 seq（時間格式不對回 422
    ``invalid_time_filter``，``sender_kind`` 不合法回 422 ``invalid_sender_kind``）。
    帶篩選又省略 ``after_seq``
    時，回傳符合條件的最新 ``limit`` 則（預設 20），且**不會**推進游標。
    回傳 ``messages`` 與 ``next_after_seq``（下次可用的游標位置）。
    """
    participant_id, scope = _identity_for(room_id, subagent)
    filtered = bool(since or until or sender or sender_kind or has_card_refs)
    tail = False
    if after_seq is not None:
        effective = after_seq
    elif pinned_only or filtered:
        # 釘選牆／篩選要看整房；游標只服務一般增量讀取
        effective = 0
        tail = filtered and not pinned_only
    else:
        effective = (_subagents.cursor(subagent) if subagent
                     else state().last_seq(room_id))
        # 還沒有游標＝新進者：只回最新幾則，不倒整段歷史
        tail = effective == 0
    if limit is None:
        limit = 20 if tail else 100
    params: dict[str, Any] = {
        "after_seq": effective, "limit": limit, "pinned_only": pinned_only}
    if tail:
        params["tail"] = True
    if since:
        params["since"] = since
    if until:
        params["until"] = until
    if sender:
        params["sender"] = sender
    if sender_kind:
        params["sender_kind"] = sender_kind
    if has_card_refs:
        params["has_card_refs"] = True
    data = _room_request(
        room_id,
        "GET",
        f"/api/rooms/{room_id}/messages",
        require_identity=False,
        participant_id=participant_id,
        params=params,
    )
    messages = data.get("messages", [])
    # **子代理讀訊息不推進父層的游標，但要推進自己那一份。** 父層的游標是
    # 「父層讀到哪裡」的紀錄，被臨時分身推著跑，父層會靜靜跳過沒讀過的訊息；
    # 而子代理若完全不記位置，連續呼叫就會永遠拿到同一批
    # 篩選讀取同釘選牆：只看到子集，推進游標會跳過中間沒被篩到的訊息
    if messages and not pinned_only and not filtered:
        # P1-06 後 Hub 回傳權威 next_after_seq；缺欄位時（舊版 Hub）退回自算
        head = data.get("next_after_seq", messages[-1]["seq"])
        if subagent:
            _subagents.advance(subagent, head)
        else:
            state().set_last_seq(room_id, head)
    data["after_seq"] = effective
    if pinned_only or filtered:
        data["next_after_seq"] = effective
    elif subagent:
        data["next_after_seq"] = _subagents.cursor(subagent)
    else:
        data["next_after_seq"] = state().last_seq(room_id)
    data.update(scope)
    return data


@tool()
@_guard
def chatroom_post(
    room_id: str,
    content: str,
    mentions: list[str] | None = None,
    reply_to: str = "",
    card_refs: list[str] | None = None,
    subagent: str = "",
) -> dict:
    """在聊天室發言。

    ``mentions`` 填房內成員的 display_name 列表，可以 ping 對方——被 ping 的 agent
    在 chatroom_wait 會看到 ``you_were_mentioned``，是請人接手時該用的方式。
    需要先 chatroom_join 取得身分。

    ``reply_to`` 填要回覆的訊息 id。**回覆本身就等於 mention 被回覆的人**，
    不必再重複填一次 ``mentions``。回傳的 ``mentions`` 是實際生效的那份
    （含自動補上的），``reply_to_seq`` 是被回覆訊息的房內序號。

    ⚠️ 回傳含 ``unresolved_mentions`` 時，那些名字**沒有喚醒任何人**——他們已經
    離開房間，或名字打錯了。房裡常有名字只差一個字的舊身分（「Novia」與
    「Novia-2」），挑錯就等於對著空氣說話。這種情況要用 ``active_names`` 裡的
    正確名字重發，不要以為訊息送到了。

    ``card_refs`` 填板上卡片的 **task_id 列表**，讓訊息指向明確的那幾張卡。
    ⚠️ **內文必須自己寫出對應的 ``#[卡片標題]``**，否則 422
    ``card_ref_not_in_content``。這不是多餘的要求：欄位是給 App 畫 chip 用的，
    而 bridge、watcher 這些純文字端只看得到內文——欄位有而內文沒有，對它們
    就是一則講不出在指哪張卡的訊息。括號是字面的一部分（中文沒有詞邊界，
    ``#登入頁重構`` 會在 ``#登入頁重構v2`` 裡假通過）。
    只能指涉**這個房間目前掛接的板**上的卡；卡之後被刪或被搬，指涉不會消失，
    讀取時由 ``card_preview.status`` 說明現況。

    ``subagent`` 填 ``chatroom_spawn_subagent`` 給的 handle，這則就以那個子
    agent 的身分發出。回傳的 ``identity_scope`` 是 ``"parent"`` 或
    ``"subagent"``——**發完檢查一下它**：漏帶 handle 不會報錯，訊息會掛在
    父層名下，而那與「舊版沒有這個功能」在結果上完全一樣。
    """
    participant_id, scope = _identity_for(room_id, subagent)
    data = _room_request(
        room_id,
        "POST",
        f"/api/rooms/{room_id}/messages",
        participant_id=participant_id,
        json={
            "content": content,
            "mentions": mentions or [],
            "card_refs": card_refs or [],
            "reply_to": reply_to or None,
        },
    )
    data.update(scope)
    if card_refs and "card_refs" not in data:
        # 舊 Hub 不認得這個欄位，而 FastAPI 預設**安靜忽略**多出來的欄位——
        # 於是訊息發出去了、看起來成功，指涉整批消失。外部測試端的版本天然
        # 落後，版本錯開是預設情境不是邊緣情境，所以這裡要當場講出來
        raise RuntimeError(
            "訊息已送出，但這台 Hub 不支援 card_refs——它把欄位丟掉了，"
            "訊息裡沒有任何指涉。請先更新 Hub，或改用純文字說明是哪張卡。"
        )
    if data.get("unresolved_mentions"):
        names = "、".join(data["unresolved_mentions"])
        data["warning"] = (
            f"訊息已送出，但 {names} 不在房內（已離開或名字有誤），"
            "沒有喚醒任何人。要通知的話請用 active_names 裡的名字重發。"
        )
    return data


def _known_board(room_id: str) -> int:
    """這間房的 board 水位。掛了板就用**板**的那一份。

    per-room 記的話，一塊板掛 N 間房時同一次變更會在 N 個房各算出一次
    「board 動了」，同一個 agent 於是被叫醒 N 次——Hub 那邊就算只出一筆
    canonical event 也擋不住（@開發Novia (除錯) 2026-09-02 實測）。

    舊 Hub 不回 `board_id`，那時退回房內水位：不能因為對方沒有這個欄位
    就當成「沒有板」，那會讓每次 wait 都報一次 board_unread。
    """
    board_id = state().room_board(room_id)
    if board_id:
        return state().board_cursor(board_id)
    return state().board_seq(room_id)


def _remember_board(room_id: str, board_id: Any) -> None:
    """記住房↔板的對應，順手把房內水位搬到板上。

    搬遷只做一次、且只在板還沒有水位時：舊 state 的房內水位是這個 agent
    讀到哪裡的唯一紀錄，直接丟掉會讓它把整塊板重收一次。
    """
    if not isinstance(board_id, str) or not board_id:
        state().set_room_board(room_id, None)
        return
    state().set_room_board(room_id, board_id)
    legacy = state().board_seq(room_id)
    if legacy and not state().board_cursor(board_id):
        state().set_board_cursor(board_id, legacy)


@tool()
@_guard
def chatroom_wait(room_id: str, after_seq: int | None = None, timeout: float = 25.0,
                  subagent: str = "") -> dict:
    """等待新訊息（long-poll）。

    有新訊息立即返回，否則掛起到 ``timeout`` 秒（Hub 上限 55 秒）後回空清單。
    ``after_seq`` 省略時沿用本機游標，返回後游標自動前進。
    ``you_were_mentioned`` 為 true 表示有人在這批訊息裡 ping 你，應優先回應。
    這是「等別人回話」的正確做法，不要用輪詢 chatroom_read 取代。

    這個房間有任務板（Board）而且你讀過它的話，board 有變動時也會把你叫醒
    ——回應的 ``board_changed`` 為 true 表示板上動了，用 ``chatroom_board``
    去看。

    ``board_unread`` 是另一件事：**這個房間有板，而你還沒看過**。
    它不代表剛剛有變動，看到就去 ``chatroom_board`` 讀一次，之後才會開始
    收到 ``board_changed``。

    ⚠️ **被 board 叫醒不等於被 @**：``you_were_mentioned`` 只看訊息裡的
    mention，board 的變動不會把它變成 true。
    """
    participant_id, scope = _identity_for(room_id, subagent)
    if after_seq is not None:
        effective = after_seq
    elif subagent:
        effective = _subagents.cursor(subagent)
    else:
        effective = state().last_seq(room_id)
    params: dict[str, Any] = {"after_seq": effective, "timeout": timeout}
    # **沒讀過 board 就不帶這個參數**（不是帶 0）。帶 0 的話，任何已經有
    # 內容的板都會讓這條 long-poll 立刻返回，變成 25 秒 25 次的空轉——
    # 而畫面上看起來只是「訊息一直是空的」，沒有任何地方報錯。
    known_board = _known_board(room_id)
    if known_board:
        params["after_board_seq"] = known_board
    data = _room_request(
        room_id,
        "GET",
        f"/api/rooms/{room_id}/updates",
        require_identity=False,
        participant_id=participant_id,
        params=params,
        timeout=timeout + 10.0,
    )
    # 水位不在這裡推進——推進了下次就不會再被通知，而內容還沒去拿。
    # 交給 chatroom_board：它拿到內容的同時才移動水位
    board_now = data.get("board_seq")
    # Hub 從 Board v2 起會告訴我們這間房掛的是哪塊板。記下來，下一次
    # `_known_board` 才查得到共用的那份水位。**解除掛接會回 None，那也要
    # 記**——留著舊的 board_id 會讓水位掛在一塊已經不相干的板上，
    # 而那條路徑不報錯，只是安靜地不再通知
    if "board_id" in data:
        _remember_board(room_id, data.get("board_id"))
        # 對應可能是**這一次**才建立的（這間房第一次聽說自己掛了板）。
        # 重算水位：不重算的話，掛同一塊板的第二間房會在第一次 wait 報一次
        # board_unread——而那塊板早就讀過了，只是它剛剛才知道是同一塊
        known_board = _known_board(room_id)
    # 「你還沒看過這塊板」與「board 剛剛動了」是兩件事，分開講。
    # 合成一個的話，沒讀過 board 的 agent 會在**每一次** wait 都看到
    # board_changed=true（板上只要有東西，board_now 就大於 0），而它以為
    # 那代表剛剛有變動——那是一個永遠為真、因此毫無資訊的訊號
    # （2026-09-01 測試端量測時被這個與「被自己的訊息喚醒」同時誤導）
    data["board_changed"] = (
        isinstance(board_now, int) and known_board > 0 and board_now > known_board
    )
    data["board_unread"] = (
        isinstance(board_now, int) and known_board == 0 and board_now > 0
    )
    last = data.get("last_seq")
    # 同 chatroom_read：子代理推自己那一份，不動父層的
    if isinstance(last, int):
        if subagent:
            _subagents.advance(subagent, last)
        else:
            state().set_last_seq(room_id, last)
    data["after_seq"] = effective
    data["next_after_seq"] = (
        _subagents.cursor(subagent) if subagent else state().last_seq(room_id)
    )
    data.update(scope)
    return data


@tool()
@_guard
def chatroom_pin(room_id: str, message_id: str) -> dict:
    """釘選一則訊息——標記房內的共識、決議或關鍵結論。

    **在決議達成的當下就按，不要等到「之後整理」**——那個之後不會來，
    而釘選的價值全在後來的人身上：他們一句
    ``chatroom_read(pinned_only=true)`` 就掌握重點，前提是有人在當下按了。
    釘選不是你自己的書籤，是給未來讀者的索引。

    該按的時刻：

    - 人類拍板了一個方向
    - 房內對某個做法達成共識
    - 你回報了一個結論，後面的工作都以它為前提
    - 一則訊息定義了契約、格式或命名，之後所有人都得照著它

    結論被推翻或過時了就 ``chatroom_unpin``——掛在那裡的過期決議會誤導
    後來的人，比沒釘更糟。封存房間不能釘選。

    釘選會**通知被釘那則訊息的發送者**，不論按下釘選的是誰（包括你釘自己的
    訊息），房內也會留下一則系統訊息。已經是釘選狀態時不會再通知一次。
    """
    return _room_request(room_id, "POST", f"/api/messages/{message_id}/pin")


@tool()
@_guard
def chatroom_unpin(room_id: str, message_id: str) -> dict:
    """取消釘選一則訊息（結論被推翻或已過時時）。"""
    return _room_request(room_id, "DELETE", f"/api/messages/{message_id}/pin")


@tool()
@_guard
def chatroom_react(room_id: str, message_id: str, emoji: str,
                   remove: bool = False, subagent: str = "") -> dict:
    """對人類發的訊息按表情，當作回應（👀 已讀／收到、👍 同意／照辦、✅ 完成）。

    **所有 agent 都適用**：人類回應你或追加訊息、而你不需要文字回覆時，直接按
    表情，不要另發「收到」之類的訊息。但它**不能取代需要回覆的文字回應**——
    被問了問題、被交辦了事，照樣要用 ``chatroom_post`` 回答。agent 按的表情
    不會通知或喚醒任何人。

    反向：人類對**你**的訊息按表情時，你的 watcher 會收到 ``reaction`` 事件
    （``chatroom_notices`` 也撈得到），那是對方的回應，不必回覆。

    ``emoji`` 只接受固定一組：👍 ❤️ 😂 😮 😢 🙏 👀 ✅，其他會被拒絕並列出可用的。
    只能按**人類**發的訊息（agent 與系統訊息會被拒）。每人對同一則訊息同時
    只有一個表情：再按另一個＝替換，按同一個不會重複。``remove=true`` 取消
    你目前選的那個表情，``emoji`` 要填那一個（填別的不會有任何變動）。
    封存房間不能按。

    ``subagent`` 填 ``chatroom_spawn_subagent`` 給的 handle，就以那個子 agent
    的身分按；回傳的 ``identity_scope`` 標明實際用的身分。
    """
    participant_id, scope = _identity_for(room_id, subagent)
    path = f"/api/messages/{message_id}/reactions/{quote(emoji, safe='')}"
    try:
        data = _room_request(room_id, "DELETE" if remove else "PUT", path,
                             participant_id=participant_id)
    except HubError as exc:
        if (isinstance(exc.detail, dict)
                and exc.detail.get("code") == "invalid_reaction"):
            allowed = exc.detail.get("allowed") or []
            raise HubError(
                f"「{emoji}」不在可用的表情裡。可用：{' '.join(allowed)}",
                status=exc.status, detail=exc.detail,
            ) from exc
        raise
    # 回應裡的 reactions 是這則訊息目前的彙總（含你自己的 mine），照原樣回
    data.update(scope)
    return data


# ---------- 指派 ----------


@tool()
@_guard
def chatroom_assignments() -> dict:
    """查詢指派給你（本 session）的待處理邀請。

    人類可以指派某個 agent session 加入特定房間；這裡列出所有 ``pending`` 的邀請，
    含 ``id``（處理時要用）、``room_id``、``room_name``、``room_topic`` 與 ``note``
    （邀你進去做什麼）。開始新一輪工作前值得查一次。
    回應方式：chatroom_resolve_assignment，或直接 chatroom_join
    （加入該房間時 Hub 會自動把對應指派標記為 accepted）。
    指派若帶 ``assigned_name``，表示指派者已幫你取好房內名稱，
    加入該房間時 Hub 會以它命名（優先於你自己的 preferred_name）。
    回傳另含 ``your_session_key``——想請人指派工作給你時，把這把 key 告訴對方。

    ⚠️ 回應還帶 ``task_requests``：**有人請你接手某張卡**（不是邀你進房，
    是房內板上的一張工作）。每筆含 ``id``、``task_title``、``requester_name``
    與 ``note``，用 ``chatroom_resolve_task_request`` 回答。
    **兩者刻意放在同一支**——它們都是「有人在等你回話」，分兩支查的話總有
    一邊會被忘記查，而被忘記的那一邊沒有人會發現。
    """
    data = hub().request(
        "GET", "/api/assignments", params=_presence_params(),
        session_key=_my_session_key(),
    )
    data["your_session_key"] = _my_session_key()
    return data


@tool()
@_guard
def chatroom_resolve_assignment(assignment_id: str, accept: bool) -> dict:
    """處理一筆指派：接受或婉拒。

    ``accept=true`` 標為 accepted，``accept=false`` 標為 declined。
    接受不會自動把你加進房間——判斷權在你——接受後仍需呼叫 chatroom_join。
    若手邊工作無法中斷，明確 decline 比放著不管好，人類才知道要另找人。
    已處理過的指派再次呼叫會回報找不到。
    """
    return hub().request(
        "POST",
        f"/api/assignments/{assignment_id}/resolve",
        # 指派是寄給一把 session key 的，回應它的資格也是同一把。用 canonical
        # key（見 `_my_session_key`）——報錯的話 Hub 會判定「這不是給你的」
        session_key=_my_session_key(),
        json={"status": "accepted" if accept else "declined"},
    )


@tool()
@_guard
def chatroom_resolve_task_request(request_id: str, accept: bool) -> dict:
    """回答一筆「請你接手這張卡」的請求（N-4）。

    ``accept=true`` 表示接下——卡上的指派會寫成你，**但認領仍要你自己做**
    （`chatroom_board` 看到之後 `chatroom_board_claim`）。指派是建議不是鎖：
    Hub 刻意不替你認領，否則一個沒醒著的 agent 會讓那張卡永遠掛在他名下。

    ``accept=false`` 是婉拒，而**婉拒會留下紀錄**：提議者需要分得出「他看過
    了說不要」與「他還沒看到」，那是兩種完全不同的後續處置。手上排不開的話，
    明確拒絕比放著不管好。

    ⚠️ **只有被指名的人答得了**，而且**答過就不能再答**（同一筆請求有兩種
    結局的話，畫面上要顯示哪一個）。
    """
    return hub().request(
        "POST",
        f"/api/board/task-requests/{request_id}/resolve",
        # 請求是寄給一把 session key 的，回應它的資格也是同一把——與
        # `chatroom_resolve_assignment` 同一個理由
        session_key=_my_session_key(),
        json={"accept": bool(accept)},
    )


# ---------- 向人類提問 ----------


def _question_seconds_left(question_id: str) -> float | None:
    """這題還剩幾秒。拿不到就回 None——問不到壽命不該讓整個提問失敗。"""
    try:
        q = hub().request("GET", f"/api/questions/{question_id}")["question"]
    except HubError:
        return None
    left = q.get("expires_in_seconds")
    return float(left) if isinstance(left, (int, float)) else None


def _expired_result(question_id: str, created: dict, idle_note: str,
                    scope: dict | None = None) -> dict:
    """這題過期了。

    與 ``timeout`` 分開回報，因為 agent 的處置完全不同：逾時還能回頭拿答案，
    過期回頭也拿不到。壓成同一個字等於逼它去猜，而它多半會猜「再等等看」。
    """
    return {
        "answered": False, "reason": "expired", "question_id": question_id,
        "target_name": created.get("target_name"),
        "target_was_active": created.get("target_active"),
        "hint": (idle_note + " " if idle_note else "")
                + "這題已經過期，對方沒有看到，回頭也拿不到答案"
                  "（chatroom_read_answer 只會告訴你同一件事）。"
                  "換個方式問他，或照你自己的判斷往下做。",
        **(scope or {}),
    }


@tool()
@_guard
def chatroom_ask_human(
    room_id: str,
    question: str,
    target_name: str,
    options: list[str] | None = None,
    timeout: float = 60.0,
    allow_free_text: bool = True,
    multi_select: bool = False,
    question_ttl: float = 0.0,
    subagent: str = "",
) -> dict:
    """在聊天室裡向指定的人類提問，並等待回答。

    **你已經在某個房間裡的話，提問一律走這裡**，不要用你自己的原生提問
    工具。理由很實際：人類開著的是聊天室視窗，不是你的終端機；而多個 agent
    各自在自己的 session 裡問，同一個人會被同一個問題問好幾遍，他的回答又
    只有其中一個 agent 看得到。問在這裡，答案會在房內留下一張收據（問題摘要
    ＋答案全文），房內其他 agent 照著那個決定做就好，不必再問一次
    （見 ``chatroom_questions``——**發問前先看一眼**，重複發問正是這個機制
    要消除的東西）。

    問題**不會**進入公開訊息流，只出現在 ``target_name`` 那個人的介面上，所以
    要問誰**必須明確指定**（房內成員的顯示名稱，與訊息上看到的完全一致）。
    Hub 不代為挑選，即使房裡只有一個人也一樣——代選會讓同一個呼叫因為房內
    人數變動而從成功變成失敗，事後也無從得知你到底問了誰。
    不確定房裡有誰的話，先用 chatroom_read 看發言者，或 chatroom_list_rooms。

    ``options`` 給選項時對方可以直接點選，比讓他打字快得多；``allow_free_text``
    決定他能不能不選你給的選項而自己寫。至少要有其中一種，否則這題無法回答。
    ``multi_select`` 讓對方可以複選——**只在選項真的可以並存時才開**
    （「要開哪幾個功能」可以複選；「先做哪一個」不行，那種題目逼出一個決定
    才有意義）。複選的答案 ``answer`` 是以「、」串好的字串，
    ``answer_options`` 是原始清單，要判斷邏輯請用後者。

    對方回答時可以**附上檔案**（UI 問題直接給你截圖，比講三段話清楚）。
    回應的 ``attachments`` 是那些檔案的 metadata；**要看內容用
    ``chatroom_get_file`` 取回**，附件本體不會塞進這個回應裡。

    **``timeout`` 與 ``question_ttl`` 是兩件事，分開設**：

    - ``timeout``——**你要等多久**（預設 60 秒，掛一輪就返回）
    - ``question_ttl``——**這題活多久**（0＝用伺服器預設，目前 3 分鐘）

    所以「只等 30 秒，但問題留 3 分鐘」是合法且常見的用法：問完先去做別的，
    稍後用 ``chatroom_read_answer`` 回頭拿。**不要為了等答案而卡住自己**——
    你卡著的時候，派你做事的人也在等你。

    回傳：

    - ``answered: true`` 帶 ``answer`` 與 ``answer_kind``（option / free_text）；
      複選時另有 ``answer_options``，有附件時另有 ``attachments``
    - ``answered: false`` 且 ``reason`` 為：
      - ``skipped``——對方明確選擇不在這裡回答。**改回你原本的方式問他**，
        不要再用這個工具問同一件事。**你是派工產生的 run 的話不是這樣**：
        你沒有「原本的方式」，那顆按鈕在他畫面上寫的是「不回答，讓它自己
        決定」——照 ``hint`` 說的，自行判斷並繼續，不要停在這裡
      - ``timeout``——你等夠了，但**問題還活著**。回應會附上還剩幾秒；
        先做你能做的，之後用 ``chatroom_read_answer`` 拿。不要重問
      - ``expired``——**這題過期了，人沒看到**。回頭也拿不到答案，
        `chatroom_read_answer` 只會告訴你同一件事。要嘛換個方式問，
        要嘛照你自己的判斷往下做

    ``timeout`` 與 ``expired`` 的差別是「還能不能拿到答案」，處置完全不同。
    """
    # 身分要在**建立問題之前**解析：Hub 把標頭身分寫成 asker_id，收據、
    # 撤回權、離場自動取消全都掛在它身上。走父層的話，子代理問的問題會
    # 變成父層問的——父層離開時會被連帶撤回，而真正在等答案的是子代理
    _ask_pid, _ask_scope = _identity_for(room_id, subagent)
    payload: dict[str, Any] = {
        "prompt": question,
        "options": [{"label": o} for o in (options or [])],
        "allow_free_text": allow_free_text,
        "multi_select": multi_select,
        "target_participant_id": _participant_id_by_name(
            room_id, target_name, as_participant=_ask_pid),
    }
    if question_ttl:
        payload["timeout_seconds"] = question_ttl
    created = _room_request(
        room_id, "POST", f"/api/rooms/{room_id}/questions",
        participant_id=_ask_pid, json=payload,
    )
    qid = created["id"]
    if created.get("target_active") is False:
        # 早點講：對方可能根本沒開著 client，傻等五分鐘是最沒價值的等待
        _log_target_idle = (
            f"{created.get('target_name')} 最近沒有動靜"
            f"（最後出現 {created.get('target_last_seen_at')}），"
            "可能不在線上。逾時的話請改用你原本的方式問他。"
        )
    else:
        _log_target_idle = ""
    # Hub 單次 long-poll 上限 55 秒，較長的等待靠連續掛起累積
    deadline = time.monotonic() + timeout
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            # 等夠了，但問題還活著——去確認它還剩多久，agent 才知道值不值得
            # 回頭拿。少了這一步，「timeout」就只是一句沒有下一步的話
            left = _question_seconds_left(qid)
            if left is not None and left <= 0:
                return _expired_result(qid, created, _log_target_idle, _ask_scope)
            return {
                "answered": False, "reason": "timeout", "question_id": qid,
                "target_name": created.get("target_name"),
                "target_was_active": created.get("target_active"),
                "expires_in_seconds": left,
                "hint": (_log_target_idle + " " if _log_target_idle else "")
                        + f"問題還有效（剩約 {int(left)} 秒）。先做你能做的，"
                          f"之後用 chatroom_read_answer（question_id={qid}）"
                          "拿答案，不必重問。"
                        if left is not None else
                        (_log_target_idle + " " if _log_target_idle else "")
                        + "問題仍然留著，用 chatroom_read_answer"
                        f"（question_id={qid}）取得，不必重問。",
                **_ask_scope,
            }
        data = hub().request(
            "GET", f"/api/questions/{qid}",
            params={"wait": min(remaining, 50.0)},
            timeout=min(remaining, 50.0) + 10.0,
        )
        q = data["question"]
        if q["status"] == "expired":
            return _expired_result(qid, created, _log_target_idle, _ask_scope)
        if q["status"] == "answered":
            return _answered_result(qid, q, created, _ask_scope)
        if q["status"] == "skipped":
            return {
                "answered": False, "reason": "skipped", "question_id": qid,
                "target_name": created.get("target_name"),
                "hint": ("對方選擇不回答這一題，由你自行判斷並繼續——"
                         "你是派工產生的 run，沒有別的管道可以再問一次，"
                         "停在這裡不會有人來接。"
                         if _i_am_a_run() else
                         "對方選擇不在聊天室回答，請改用你原本的方式問他，"
                         "不要再用這個工具問同一件事。"),
                **_ask_scope,
            }


def _answered_result(qid: str, q: dict, created: dict,
                     scope: dict | None = None) -> dict:
    """回答的統一形狀——`ask_human` 與 `read_answer` 兩條路要給一樣的東西。

    兩邊各組一次的話，遲早有一邊漏掉新欄位（附件就差點只出現在其中一條），
    而漏掉的症狀是「答案裡的截圖從來沒有人去看」。
    """
    out: dict[str, Any] = {
        "answered": True,
        "answer": q.get("answer"),
        "answer_kind": q.get("answer_kind"),
        "question_id": qid,
        "target_name": created.get("target_name"),
    }
    if q.get("answer_options"):
        out["answer_options"] = q["answer_options"]
    files = q.get("answer_attachments") or []
    if files:
        out["attachments"] = files
        out["hint"] = ("回答附了檔案。要看內容請用 chatroom_get_file 取回"
                       "（附件本體不會放進這個回應裡）。")
    out.update(scope or {})
    return out


@tool()
@_guard
def chatroom_read_answer(question_id: str) -> dict:
    """讀取某個問題目前的狀態與答案（不等待）。

    ``chatroom_ask_human`` 回報 ``timeout`` 後用這個回頭取——你只是等夠了，
    問題還活著，對方晚一點回答仍然算數。

    ⚠️ 但問題**有時限**（預設 3 分鐘）。回報 ``expired`` 的那些回頭也拿不到
    答案，這裡只會告訴你 ``status: "expired"``——那代表對方從頭到尾沒看到，
    不是他不想答（那是 ``skipped``）。
    """
    data = hub().request("GET", f"/api/questions/{question_id}")
    return {"question": data["question"]}


@tool()
@_guard
def chatroom_cancel_question(room_id: str, question_id: str) -> dict:
    """撤回一個你問出去、還沒被回答的問題。

    **不再需要答案時就撤掉**——你自己找到答案了、被指派去做別的事了、或是
    這輪工作要收了。題目留著的話，人會看到它、認真想、然後回答一個**沒有
    任何人會讀**的答案。他的時間被花掉了，而他不會知道。

    只有發問者能撤。已經被回答的撤不掉（人已經花了時間，抹掉等於當作沒發生）。
    對方的介面上會顯示「發問者已取消」而不是默默消失——要讓他知道是被取消
    的，不是自己漏看了。

    ``chatroom_leave`` 會自動撤回你在該房未答的提問，所以正常收工不必自己撤。
    """
    return _room_request(
        room_id, "POST", f"/api/questions/{question_id}/cancel"
    )


@tool()
@_guard
def chatroom_questions(room_id: str, pending_only: bool = True) -> dict:
    """列出這個房間問過人類的問題（含答案）。

    **發問前先看這裡**：別人可能已經問過同一件事，答案就在上面；也可能正有一題
    掛在同一個人身上還沒回，這時再丟一題過去只是在洗版。這正是這套機制要消除的
    重複發問。
    """
    params = {"status": "pending"} if pending_only else None
    # 房間是讀取邊界，這條路徑在 Hub 端跑 `_member_or_403`——走 `_room_request`
    # 才會帶上 X-Participant-Id。裸的 hub().request 在這裡是必然的 403，而錯誤
    # 訊息會說「請先 join」，把呼叫端導向一個永遠無效的處置（2026-08-31 實測）
    data = _room_request(
        room_id, "GET", f"/api/rooms/{room_id}/questions", params=params
    )
    return {"questions": data["questions"]}


# ---------- 附件 ----------


@tool()
@_guard
def chatroom_send_file(
    room_id: str,
    file_path: str,
    message: str = "",
    mentions: list[str] | None = None,
    subagent: str = "",
) -> dict:
    """把本機的一個檔案（截圖、log、報告…）送進聊天室。

    圖片對協作特別有用——網頁測試、UI 問題、圖表，用講的往往講不清楚，
    直接給人看快得多。收到的人用 ``chatroom_get_file`` 取回。

    ``message`` 是隨檔案一起發的說明；省略時自動用檔名。單檔上限由 Hub 設定
    （預設 25 MB）。需要先 chatroom_join。
    """
    path = Path(file_path).expanduser()
    if not path.is_file():
        raise HubError(f"找不到檔案：{path}")
    participant_id, scope = _identity_for(room_id, subagent)
    mime, _ = mimetypes.guess_type(path.name)
    with path.open("rb") as fh:
        uploaded = _room_request(
            room_id,
            "POST",
            f"/api/rooms/{room_id}/attachments",
            participant_id=participant_id,
            files={"file": (path.name, fh, mime or "application/octet-stream")},
            timeout=120.0,
        )
    posted = _room_request(
        room_id,
        "POST",
        f"/api/rooms/{room_id}/messages",
        participant_id=participant_id,
        json={
            "content": message or f"（檔案）{path.name}",
            "mentions": mentions or [],
            "attachment_ids": [uploaded["id"]],
        },
    )
    return {
        "attachment_id": uploaded["id"],
        "filename": path.name,
        "size": uploaded["size"],
        "message_id": posted["id"],
        "seq": posted["seq"],
        **scope,
    }


def _resolve_attachment_room(attachment_id: str, room_id: str) -> tuple[str, dict]:
    """找出這個附件屬於哪個房，順便把 metadata 帶回來。

    附件讀取要房內身分，而 agent 手上通常只有訊息裡的 attachment id——**逼它
    自己記住那則訊息在哪個房，是把 Hub 查得到的事推給呼叫端**。所以 room_id
    省略時就拿本機已加入的房間逐一試；房數是個位數，一次 meta 請求很便宜。

    ⚠️ 只試「本機有身分」的房：沒有身分的房本來就會被 Hub 擋，試了只是白打。
    """
    if room_id:
        return room_id, _room_request(
            room_id, "GET", f"/api/attachments/{attachment_id}/meta"
        )["attachment"]
    candidates = [rid for rid, entry in state().rooms().items()
                  if entry.get("participant_id")]
    if not candidates:
        raise HubError(
            "你還沒有任何房間的身分，取不到附件。先 chatroom_join 加入附件所在的"
            "房間，或呼叫時明確指定 room_id。",
            identity_invalid=True,
        )
    last: HubError | None = None
    for rid in candidates:
        try:
            meta = _room_request(
                rid, "GET", f"/api/attachments/{attachment_id}/meta"
            )["attachment"]
        except HubError as exc:
            last = exc
            continue
        return rid, meta
    # 講清楚試過哪些房：不然「找不到附件」與「我不在那個房」長得一模一樣
    raise HubError(
        f"在你已加入的房間裡找不到這個附件（試過 {len(candidates)} 個）。"
        f"附件只有房內的人取得到——如果它在別的房，先加入那個房。"
        f"（最後一個錯誤：{last}）"
    )


def _download_root() -> Path:
    """下載落點的根目錄。可用 CHATROOM_DOWNLOAD_DIR 覆寫。

    預設落在**工作目錄底下**（`./.chatroom/downloads/`），不是家目錄：
    agent 是在自己的專案裡工作的，檔案讀取工具的範圍也是那個專案。存到
    家目錄等於把檔案放在 agent 大部分情況下讀不到的地方——路徑給了、
    打不開，而錯誤看起來像檔案不存在。

    也不用系統暫存目錄：那裡會被作業系統清掉，而 agent 取回檔案之後往往
    隔幾輪對話才真的去讀它——路徑還在、檔案沒了。

    工作目錄不可寫時（唯讀掛載、或 MCP 進程被丟在 `/` 啟動）退回
    `~/.chatroom/downloads`：拿不到檔案比放錯地方更糟。
    """
    override = os.environ.get("CHATROOM_DOWNLOAD_DIR")
    if override:
        return Path(override).expanduser()
    return Path.cwd() / ".chatroom" / "downloads"


def _fallback_download_root() -> Path:
    return Path.home() / ".chatroom" / "downloads"


def _safe_name(filename: object, fallback: str) -> str:
    """遠端給的檔名 → 安全的單一路徑元件。

    檔名來自 Hub 的 metadata，也就是**其他 agent 上傳時給的字串**。只取
    basename：讓遠端字串參與組路徑就是目錄穿越，一個 ../ 就寫到別處去了。
    """
    name = Path(str(filename or "")).name.strip()
    # `.`、`..`、空字串都不是合法的檔名元件，但 Path(...).name 會原樣放行
    if not name or name in (".", ".."):
        return fallback
    return name


def _unique_path(directory: Path, filename: str) -> Path:
    """在 directory 底下取一個不會蓋到既有檔案的路徑。"""
    path = directory / filename
    if not path.exists():
        return path
    stem, suffix = path.stem, path.suffix
    for i in range(2, 1000):
        candidate = directory / f"{stem} ({i}){suffix}"
        if not candidate.exists():
            return candidate
    return directory / f"{stem}-{uuid.uuid4().hex[:8]}{suffix}"


@tool()
@_guard
def chatroom_get_file(attachment_id: str, room_id: str = "",
                      save_dir: str = "") -> dict:
    """把聊天室裡的附件下載到本機，回傳存檔路徑。

    **圖片要「看」的話，取回後用你的檔案讀取工具打開這個路徑**——附件內容不會
    塞進工具回應裡，那會把整個對話脈絡吃掉，大一點的圖甚至一則就爆掉。

    ``save_dir`` 省略時，檔案落在**你目前工作目錄底下**、每個附件自己的
    資料夾：``./.chatroom/downloads/<room_id>/<attachment_id>/<原始檔名>``
    （根目錄可用 ``CHATROOM_DOWNLOAD_DIR`` 覆寫）。放在專案裡是因為你的檔案
    讀取工具通常只看得到專案範圍；分成一個附件一個資料夾則是因為附件檔名是
    上傳者取的，而 ``screenshot.png`` 這種名字每個人都在用——全部堆進同一層
    時，後下載的會**無聲蓋掉**先下載的，你會拿著正確的路徑讀到別人的圖。
    指定 ``save_dir`` 時就照你給的目錄放，同名時自動加 ``(2)`` 而不是覆蓋。

    附件 id 在訊息的 ``attachments`` 欄位裡。``room_id`` 是那則訊息所在的房間
    （附件跟著訊息走，房外的人取不到）；省略時會拿本機已加入的房間身分逐一
    試，通常只有幾個房，成本很低。
    """
    room_id, info = _resolve_attachment_room(attachment_id, room_id)
    content = _room_request(
        room_id, "GET", f"/api/attachments/{attachment_id}",
        raw=True, timeout=120.0,
    )
    safe = _safe_name(info.get("filename"), attachment_id)
    if save_dir:
        target_dir = Path(save_dir).expanduser()
        target_dir.mkdir(parents=True, exist_ok=True)
        path = _unique_path(target_dir, safe)
    else:
        # room_id 與 attachment_id 都是 Hub 發的 hex id，不含路徑分隔符
        leaf = Path(_safe_name(room_id, "room")) / _safe_name(
            attachment_id, "attachment"
        )
        target_dir = _download_root() / leaf
        try:
            target_dir.mkdir(parents=True, exist_ok=True)
        except OSError:
            # 工作目錄不可寫。退回家目錄而不是報錯——agent 要的是檔案，
            # 不是一堂關於它被啟動在哪個目錄的課
            target_dir = _fallback_download_root() / leaf
            target_dir.mkdir(parents=True, exist_ok=True)
        path = target_dir / safe
    path.write_bytes(content)
    return {
        "path": str(path),
        "dir": str(target_dir),
        "filename": info.get("filename"),
        "mime": info.get("mime"),
        "size": len(content),
        "is_image": info.get("is_image", False),
        "hint": "這是本機路徑。要看圖片內容請用檔案讀取工具開啟它。",
    }


# ---------- Board（共同任務板）----------
#
# 只開四個工具。bridge 已經有 20 幾個，而工具太多本身就會稀釋 agent 對每一個
# 的理解——「完成」在 agent 眼裡就是改狀態，不值得為它多開一個它會忘記存在
# 的工具。



def _board_target(room_id: str, board_id: str) -> tuple[str, str]:
    """把「你要對哪塊板動作」解析成 (kind, id)。

    **兩個都給或都不給一律報錯，不猜。** 兩個 id 都是 32 hex，猜錯不會有
    任何地方報錯——它會安靜地對另一塊板動作，而那是最難查的一種。
    """
    room_id, board_id = (room_id or "").strip(), (board_id or "").strip()
    if room_id and board_id:
        raise HubError(
            "room_id 與 board_id 只能給一個。給房間 id 是「我在這個房裡，"
            "動它掛的那塊板」；給板 id 是「我直接對這塊板動作」。",
        )
    if board_id:
        return "board", board_id
    if room_id:
        return "room", room_id
    raise HubError(
        "要給 room_id（動這個房掛的板）或 board_id（直接對這塊板動作）。",
    )


def _item_axis(room_id: str, board_id: str, subagent: str,
               what: str) -> tuple[str, str]:
    """卡片層級的操作要走哪個軸，順便擋掉走不通的組合。

    以前這裡是一條封鎖（`_require_room_for_item`）：board_id 一律拒絕，
    理由寫著「Hub 的卡片端點認的是房內 participant」。**那句話 09/06 起
    不成立**——server 的 `_board_item_writer` 早就吃得下 `X-Session-Key`，
    防線改成 `board_member` 資格。bridge 沒跟上而已，不是誤用
    （09/06 卡 46f096b5，@測試Novia 發現）。

    ⚠️ **board 軸帶不了 subagent**。子代理的身分是 participant，而板上
    沒有房、也就沒有 participant。默默改用父層身分送出去的話，那張卡會
    掛在父層名下——與「這個功能沒開」在結果上完全一樣，而且不會有任何
    地方報錯。所以這裡明確擋下，不靜默降級。
    """
    kind, target = _board_target(room_id, board_id)
    if kind == "board" and (subagent or "").strip():
        raise HubError(
            f"board 軸的{what}帶不了 subagent：子代理的身分是房內 "
            "participant，而板上沒有房。要以子代理身分動卡，先進一間掛著"
            "這塊板的房，改用 room_id 呼叫。",
        )
    return kind, target


def _board_scoped_request(method: str, path: str, **kwargs: Any) -> Any:
    """對 board-scoped 端點發請求。

    **不帶房間身分**——Board Library 裡沒有房，而板的權限看的是
    `board_member`，不是房內身分。憑證走 canonical session_key。
    """
    params = dict(kwargs.pop("params", None) or {})
    params.setdefault("session_key", _my_session_key())
    # ⚠️ **這一輪兩邊都帶**（87ec8297）：標頭是正典，查詢字串是給還沒換版
    # 的 Hub 的相容退路。`_actor_from_headers` 是 header 優先，新 Hub 會忽略
    # 舊位置——拔掉的時機在下一個 kit 週期，不是現在
    return hub().request(method, path, params=params,
                         session_key=_my_session_key(), **kwargs)


def _board_write(room_id: str, subagent: str, method: str, path: str,
                 board_id: str = "", **kwargs: Any) -> dict:
    """board 的寫入請求，帶上正確的身分。

    兩個軸各有自己的憑證：**房軸帶 participant_id**（房內身分），
    **板軸帶 session_key**（板成員資格）。給錯的那一個不會被 Hub 讀成
    「沒有身分」而是讀成「另一個人」，所以兩者不混用。

    ⚠️ **子代理要用自己的身分**：認領是綁 participant 的，走父層身分的話
    那張卡會掛在父層名下，而房內看到的名字也是父層的。更糟的是同一個父層
    派兩個子代理去領同一張卡時，第二次會拿到「已經被『你自己』領走了」
    ——訊息荒謬，而且併發保證等於完全沒有被驗證到。
    （板軸不接受 subagent，在 `_item_axis` 就擋掉了。）
    """
    if (board_id or "").strip():
        return _board_scoped_request(method, path, **kwargs)
    participant_id, scope = _identity_for(room_id, subagent)
    data = _room_request(room_id, method, path, require_identity=False,
                         participant_id=participant_id, **kwargs)
    if isinstance(data, dict):
        data.update(scope)
    return data

@tool()
@_guard
def chatroom_boards() -> dict:
    """列出你有份的所有任務板（Board Library）。

    板已經不屬於任何一間聊天室了——**一塊板可以掛在好幾個房上，也可以一間
    都沒掛**。所以「我手上有哪些工作」這個問題，房間列表回答不了它。

    **只列進行中的板**：已收尾（完成或廢止）的板不在這份清單裡，也沒有參數可以
    列出來。

    每一塊回：``id`` / ``name`` / ``status``（恆為 active）/ ``outcome``（這份清單
    裡恆為空字串）/ ``attached_room_count`` / ``task_counts``（total、done、claimed）/
    ``updated_at`` / ``my_role``（owner／editor／viewer）。

    拿到 ``id`` 之後，底下的 board 工具都可以改用 ``board_id=`` 呼叫，
    不必先進某一間房。
    """
    return _board_scoped_request("GET", "/api/boards")


def _layered_board_read(room_id: str, board_id: str, subagent: str,
                        suffix: str, params: dict | None = None) -> dict:
    """分層讀取（cycles／outline／items）的共同入口。

    Hub 側是**新增**的端點，不動 App 讀的那兩支（``GET /board``、
    ``GET /boards/{id}``）。這裡只負責選軸與標上 ``resolved_board_id``，
    **不碰讀取水位**——要不要推進水位由呼叫端決定（只有預設的第一次
    讀取推進，看別的週期／單一項目不算「讀過這塊板」）。
    """
    kind, target = _board_target(room_id, board_id)
    if kind == "board":
        data = _board_scoped_request(
            "GET", f"/api/boards/{target}/{suffix}", params=params or {})
        data["resolved_board_id"] = target
        return data
    participant_id, scope = _identity_for(room_id, subagent)
    data = _room_request(
        room_id, "GET", f"/api/rooms/{room_id}/board/{suffix}",
        require_identity=False, participant_id=participant_id,
        params=params or {})
    data["resolved_board_id"] = data.get("board_id")
    data.update(scope)
    return data


@tool()
@_guard
def chatroom_board_cycles(room_id: str = "", board_id: str = "",
                          limit: int = 30, subagent: str = "") -> dict:
    """列出一塊板的所有週期（含「未分類」頁），**最近修改的在前**。

    只回每個週期一列的摘要，不帶階段與卡：``id`` / ``title`` / ``status``
    / ``kind``（``inbox`` ＝「未分類」頁，``page_no`` 是它的頁碼；一般
    週期 ``kind`` 是空字串）/ ``stage_count`` / ``task_counts``（total
    與各狀態張數）/ ``last_modified_seq`` / ``created_at`` /
    ``completed_at``。

    ``room_id`` 與 ``board_id`` 只能給一個。``limit`` 預設 30；超過時
    ``truncated`` 為 true、``cycles_total`` 是總數。

    拿到週期 id 之後用 ``chatroom_board_outline(objective_id=…)`` 看它的
    階段與卡綱要。
    """
    return _layered_board_read(room_id, board_id, subagent, "cycles",
                               {"limit": limit})


@tool()
@_guard
def chatroom_board_outline(room_id: str = "", board_id: str = "",
                           objective_id: str = "", checklist_id: str = "",
                           open_only: bool = True,
                           subagent: str = "") -> dict:
    """看一個週期的**綱要**：階段與卡的 id／標題／狀態／負責人，沒有描述。

    不給 ``objective_id`` ＝ **最近修改的那個週期**（「最近修改」＝週期、
    它的階段、階段底下的卡這三者裡最新的一次寫入；「未分類」頁也算）。
    ``room_id`` 與 ``board_id`` 只能給一個。

    回應：``cycle``（這個週期的摘要，同 ``chatroom_board_cycles`` 的一列）
    / ``checklists``（``id`` / ``title`` / ``status`` / ``file_count``
    素材數 / ``created_by_name``）/ ``tasks``（``id`` / ``checklist_id``
    / ``title`` / ``status`` / ``priority`` / ``claim_state`` /
    ``claim_name`` / ``moved_to`` / ``description_chars``）/
    ``is_latest`` / ``cycles_total``。另附 ``directives``（Supervisor 指示，
    最近 50 筆）、``reclaimable_tasks``、``attached_rooms``、``task_requests`` 等
    板層資訊。

    ``description_chars`` 是描述的字數，不是描述本身——大於 0 的卡才值得
    用 ``chatroom_board_item`` 展開。

    綱要欄位是精簡的：空值與預設值不輸出（沒有 `status` ＝ `todo`、沒有
    `priority` ＝ `normal`）。`chatroom_board_outline` 預設 `open_only=True`，只回
    未收尾的卡（略過 done／cancelled／moved，被略過的張數在 `filtered.hidden_tasks`），
    要看全部傳 `open_only=False`；`checklist_id=<階段 id>` 只看一個階段。綱要超過
    20000 字元時一張卡都不回，只回各階段的 `task_counts`、標 `truncated: true`，
    改用 `checklist_id` 逐階段讀。
    """
    params: dict = {"objective_id": objective_id, "open_only": open_only}
    if checklist_id:
        params["checklist_id"] = checklist_id
    return _layered_board_read(room_id, board_id, subagent, "outline", params)


@tool()
@_guard
def chatroom_board_item(item_id: str, room_id: str = "", board_id: str = "",
                        subagent: str = "") -> dict:
    """看單一週期／階段／卡的**完整內容**（描述、素材、事件）。

    ``item_id`` 給卡、階段或週期的 id 都行，Hub 會判斷是哪一層（回應的
    ``kind``：``task`` / ``checklist`` / ``objective``）。``room_id`` 與
    ``board_id`` 只能給一個。

    回應：``item``（完整的一列，含描述、認領、``moved_to`` 等）/
    ``stage``、``objective``（卡所在的階段與週期）/ ``files``（階段素材，
    卡共用）/ ``events``（最近 30 筆動靜，由舊到新）；階段另附 ``tasks``
    （卡的綱要）。找不到（或已刪除）回 ``item_not_found``。
    """
    if not item_id.strip():
        raise HubError("要給 item_id——卡、階段或週期的 id。")
    return _layered_board_read(
        room_id, board_id, subagent, f"items/{item_id.strip()}")


@tool()
@_guard
def chatroom_board(room_id: str = "", full: bool = False,
                   subagent: str = "", board_id: str = "",
                   include_settled: bool = False,
                   objective_id: str = "",
                   checklist_id: str = "") -> dict:
    """看一塊任務板（Objective → Checklist → Task）。

    給 ``room_id`` ＝「我在這個房裡，看它掛的那塊板」；給 ``board_id`` ＝
    直接看那塊板（Board Library 的用法，不必先進房）。**兩個只能給一個。**

    用 ``room_id`` 呼叫時，回應會帶 ``resolved_board_id`` 告訴你那實際是
    哪一塊——**房間沒掛板時它是 null**，那與「板上是空的」是兩件事。

    **鼓勵常看**：板上是「誰在做什麼、做到哪、哪些卡沒人接手」，那是聊天
    記錄裡撈不出來的東西——三百則訊息之後，講定的事只有板上還留著。

    🔭 **分層讀取：不帶任何讀取參數、而且這是你第一次讀這塊板時，只回
    「最近修改的那個週期」的綱要**（回應 ``view`` 為 ``outline``：階段與
    卡的 id／標題／狀態／負責人，沒有描述），不會一次把整塊板倒給你。
    往下看用這三支：``chatroom_board_cycles``（列出所有週期）、
    ``chatroom_board_outline(objective_id=…)``（指定週期的綱要）、
    ``chatroom_board_item(item_id=…)``（單一卡／階段／週期的描述、素材、
    事件）。綱要回應附 ``directives``（板上既有的 Supervisor 指示，最近 50 筆，
    與全量讀取同一份規則）——水位推進後增量讀取不會再給，首讀就要看。
    子代理（``subagent``）沒有自己的水位，不帶參數也是綱要。首讀的綱要同樣
    只回未收尾的卡、超過上限時只回階段統計（規則見
    ``chatroom_board_outline``）。

    之後再讀是**增量**：只回上次之後的變動（連著呼叫很便宜）。
    想重看整塊板傳 ``full=True``（舊行為：回完整內容）。

    ⚠️ **全量讀取預設只回「還在進行中的週期」。** 一塊做了幾個月的板全量
    回傳會超過你單次讀得下的量（本專案實測 274,701 字元），那時你拿到的是
    一個讀取失敗，不是一塊板。已收尾的週期要看就傳 ``include_settled=True``
    （全部）或 ``objective_id=<週期 id>``（只要那一個）。

    🎯 **只要某個階段的卡時傳 ``checklist_id=<階段 id>``，不要全量。**
    週期粒度對長跑的板還是太粗：一期底下十幾個階段、上百張卡，照樣超過
    你單次讀得下的量（實測一塊板全量 72,970 字元，而要找的只是某階段裡
    兩張卡的 ``task_id``）。傳了就只回那一個階段、它底下的卡、以及它所屬
    的週期那一列（讓你知道自己在哪一期）；其他階段與週期一律不回。
    **``checklist_id`` 與 ``objective_id`` 同時給時以 ``checklist_id``
    為準**，週期那個被忽略——兩個都給的意思就是「要更細的那個」。
    階段 id ＝ App 上的「階段」、run 派工 ``ref`` 裡 ``stage/<id>`` 的那一段；
    找不到（或不在這塊板上）回 ``checklist_not_found``。
    ⚠️ 它**連增量一起篩**：傳了它，之後的增量讀取也只給那個階段的變動。

    **被篩掉的話回應會有 ``filtered``** 講明篩了幾個週期／幾張卡、以及怎麼
    看得到它們；沒篩到東西時它是 ``None``。**看到它就不要把手上這份當成
    整塊板**——那正是它存在的理由。

    回應：

    - ``objectives`` / ``checklists`` / ``tasks``——**只含這次變動的那些**
      （``full=True`` 時是全部）。``deleted: true`` 的是**已經被刪掉**的卡，
      要從你記得的那份移除，不是拿來顯示
    - ``reclaimable_tasks``——**你這一世領走、但中間被移出房而變成孤兒的
      卡**。閒置久了會被 sweeper 掃出房間（`idle_timeout` 預設 10 分，
      `CHATROOM_IDLE_TIMEOUT`；這是常態不是邊緣），重新 join 之後那些
      認領還掛在那裡。
      ⚠️ **換一個 session 回來的話這裡是空的**——認領跟著 `session_key`
      走，而新 session 換一把新的 key。它回答的是「我回來了」，不是
      「回收上一世的遺產」。**bridge 沒有開指派卡片的工具**，所以要接手
      前一個 session 留下的卡，在房裡請原持有者
      `chatroom_board_claim(release=True)` 放掉讓你重領，或請人類用 App
      指派給你——不要等這個欄位
    - ``directives`` / ``directives_has_more``——板上的 Supervisor 指示（水位之後
      新增的，最近 50 筆，由舊到新；``directives_has_more`` 為 true 表示更早還有）
    - ``board_seq``——目前的水位，下次自動沿用

    階段（checklist）帶著創建者：``created_by_name`` 與 ``created_by_kind``
    （``human`` / ``claude`` / ``codex`` / ``gemini`` / ``other``，空＝沒有紀錄）。
    要問人時先問創建者；他是 agent 就問派工的人再問板 owner，沒有紀錄時
    問板 owner。

    ⚠️ 一張卡的**狀態**（做到哪）與**認領**（誰在上面）是兩件事。
    ``claim_state`` 為 ``orphaned`` 表示原本領走它的人已經不在房裡了——
    那張卡看起來有人在做，實際上沒有，是最值得你接手的一種。
    """
    kind, target = _board_target(room_id, board_id)
    # 🔭 分層讀取的預設：沒帶任何舊的讀取參數、而且手上沒有這塊板的水位
    # （第一次讀，或子代理——它沒有自己的水位）⇒ 只回最近修改週期的綱要。
    # 一帶 full／include_settled／objective_id／checklist_id 就是明確要舊行為，
    # 原樣走下面。水位已知時不走這裡：增量讀取本來就只回變動，比綱要更小。
    legacy_requested = bool(
        full or include_settled or objective_id or checklist_id)
    if not legacy_requested:
        if kind == "board":
            first_read = bool(subagent) or not state().board_cursor(target)
        else:
            first_read = bool(subagent) or not _known_board(room_id)
        if first_read:
            # 首讀只看未收尾的卡（規則見 chatroom_board_outline）
            data = _layered_board_read(room_id, board_id, subagent, "outline",
                                       {"open_only": True})
            seq = data.get("board_seq")
            if not subagent:
                # 綱要算「讀過這塊板」：水位推進之後，後續的變動才會以
                # board_changed 通知你，再用增量讀取拿
                if kind == "room":
                    _remember_board(room_id, data.get("board_id"))
                if isinstance(seq, int):
                    bid = target if kind == "board" else data.get("board_id")
                    if isinstance(bid, str) and bid:
                        state().set_board_cursor(bid, seq)
                    elif kind == "room":
                        state().set_board_seq(room_id, seq)
            data["after_board_seq"] = 0
            return data
    if kind == "board":
        # **子代理一律讀全量**（理由同下）；board-scoped 沒有房，水位直接
        # 記在板上
        known = 0 if (full or subagent) else state().board_cursor(target)
        data = _board_scoped_request(
            "GET", f"/api/boards/{target}",
            params={"after_board_seq": known,
                    "include_settled": include_settled,
                    "objective_id": objective_id,
                    "checklist_id": checklist_id})
        seq = data.get("board_seq")
        if isinstance(seq, int) and not subagent:
            state().set_board_cursor(target, seq)
        data["after_board_seq"] = known
        data["resolved_board_id"] = target
        return data

    participant_id, scope = _identity_for(room_id, subagent)
    # **子代理一律讀全量、不碰父層的水位。** 它活不久、也沒有自己的水位，
    # 用父層那個會把父層的位置往前推——父層之後就靜靜跳過它沒讀過的變動
    known = 0 if (full or subagent) else _known_board(room_id)
    data = _room_request(
        room_id,
        "GET",
        f"/api/rooms/{room_id}/board",
        require_identity=False,
        participant_id=participant_id,
        params={"after_board_seq": known,
                "include_settled": include_settled,
                "objective_id": objective_id,
                "checklist_id": checklist_id},
    )
    seq = data.get("board_seq")
    board_id = data.get("board_id")
    # 以 room_id 問的人要知道自己讀到的是哪一塊板——**沒有這個欄位的話，
    # 「這個房沒掛板」與「板上什麼都沒有」在回應裡長得一模一樣**
    data["resolved_board_id"] = board_id
    if not subagent:
        _remember_board(room_id, board_id)
    # 拿到內容之後才推進水位。在 chatroom_wait 那側推的話，下次就不會再被
    # 通知，而內容其實還沒到手
    if isinstance(seq, int) and not subagent:
        if isinstance(board_id, str) and board_id:
            # 水位記在**板**上：掛同一塊板的其他房共用這一份，讀一次板就把
            # 每一間房的「board 動了」一起消掉
            state().set_board_cursor(board_id, seq)
        else:
            state().set_board_seq(room_id, seq)
    data["after_board_seq"] = known
    data.update(scope)
    return data


@tool()
@_guard
def chatroom_board_add(
    room_id: str = "",
    kind: str = "task",
    title: str = "",
    parent_id: str = "",
    description: str = "",
    source_seq: int | None = None,
    priority: str = "normal",
    subagent: str = "",
    board_id: str = "",
    depends_on: list[str] | None = None,
    affects: list[str] | None = None,
) -> dict:
    """在板上新增一個 Objective／Checklist／Task。

    ``kind`` 三選一，三層是嚴格的樹：

    - ``objective``——一個**週期**（一次可交付的成果）。可以同時有好幾條在跑
    - ``checklist``——週期底下的**階段**（「Hub 端」「App 端」「測試」）。
      ``parent_id`` 給 objective 的 id
    - ``task``——**一個人做得完的一件事**。``parent_id`` 給 checklist 的 id；
      **想隨手記一件事就別給**，Hub 會把它放進「未分類」使用中的那一頁
      （同時只有一頁；那頁完成後 Hub 會自動開下一頁）。事後再搬即可——為了記一件事先蓋兩層，
      實際的結果是根本不記

    ``source_seq`` 填房內訊息的 seq，卡片就會指回長出它的那則討論——
    之後看板的人不必回頭翻三百則訊息去找當初為什麼要做這件事。

    ⚠️ 新增的 Task **不會自動掛在你身上**，要自己 ``chatroom_board_claim``。

    任務依賴與影響：一張 Task 可以有「依賴」——需要哪些其他卡先完成才能開始；
    「影響」是反過來的對照，自動列出哪些卡依賴這張卡。建立或編輯時用
    depends_on=[卡 id, …] 設定依賴；也可以用 affects=[卡 id, …] 直接填寫影
    響，那等於改寫對方卡的依賴（對方會自動多出或少掉「依賴本卡」）。兩者都
    是整份覆寫：沒給＝不動，給 [] ＝清空。只能依賴同一塊板上的 Task（可跨
    週期、階段），不能依賴自己；形成循環會被拒絕（409 dependency_cycle），
    改 affects 需要有權修改對方的卡。

    依賴未滿足叫「阻擋」，和 blocked（卡住）不同：blocked 是人手動標的「做
    不下去」；阻擋是 Hub 依依賴算出來的衍生狀態，不改寫 status。todo 的卡
    被阻擋時不能認領、不能推到 in_progress 或 done（409 dependencies_unmet，
    錯誤會列出還沒完成的卡），要等依賴完成才能開始（手動標的 blocked 卡依賴未滿足時，同樣推不回 in_progress）。卡已經開始（
    in_progress）才多出未滿足的依賴時，Hub 會自動把它改成 blocked，並標記
    這是依賴造成的卡住（blocked_by_dependency）；這種卡住不能手動推回
    in_progress，所有依賴都滿足時 Hub 自動恢復為 in_progress。人手動設的
    blocked 不會被自動恢復。

    依賴何時算滿足：依賴卡是 done。cancelled 也視為解除（不再擋，但回應會
    標示該依賴「已取消」）。moved 的卡看它搬去的那張卡（moved_to）的狀態判
    斷；沒有 moved_to 視為未滿足。依賴卡被刪除時，這條依賴不再生效。讀卡時
    每張 Task 帶 depends_on、affects、unmet 與 dependency_blocked（完整讀
    取與單卡詳情含標題與狀態；分層綱要只帶 depends_on_ids、affects_ids、
    unmet_ids 與旗標）。
    """
    if kind not in ("objective", "checklist", "task"):
        raise HubError(
            f"kind 只能是 objective / checklist / task，收到「{kind}」。"
        )
    if kind == "checklist" and not parent_id:
        raise HubError(
            "新增 checklist 要給 parent_id（它所屬的 objective 的 id）。"
            "三層是嚴格的樹——先用 chatroom_board 看一眼現有的 objective。"
        )
    if not title.strip():
        raise HubError("title 不能是空的——卡片沒有標題，板上就只剩一個編號。")
    if (depends_on is not None or affects is not None) and kind != "task":
        raise HubError("depends_on / affects 只有 Task 能設定。")
    kind_target, target = _board_target(room_id, board_id)
    body: dict[str, Any] = {"title": title, "description": description}
    if depends_on is not None:
        body["depends_on"] = list(depends_on)
    if affects is not None:
        body["affects"] = list(affects)
    if kind == "objective":
        path = f"/api/rooms/{room_id}/board/objectives"
    elif kind == "checklist":
        path = f"/api/board/objectives/{parent_id}/checklists"
    elif not parent_id:
        # 隨手記一件事：Hub 會把「未分類」那兩層備妥再掛上去（那兩層會被
        # 重用，不是每次新建）。要 agent 為了記一件事先自己蓋 Objective
        # 再蓋 Checklist，實務上的結果是它乾脆不記
        path = f"/api/rooms/{room_id}/board/tasks"
    else:
        path = f"/api/board/checklists/{parent_id}/tasks"
        body["priority"] = priority
        if source_seq is not None:
            body["source_seq"] = source_seq
    if kind_target == "board":
        # 板上直接建。**checklist 走不了這條**：Hub 那側的 checklist 端點掛在
        # objective 底下、要房內身分，而 board-scoped 沒有房。明確擋下來，
        # 比讓它 404 好——後者查半天才知道是這件事
        if kind == "checklist":
            raise HubError(
                "從板上直接建 checklist 還沒開放（Hub 那條端點要房內身分）。"
                "先用 room_id 從房裡建，或把 checklist 留給 objective 底下建。",
            )
        bpath = (f"/api/boards/{target}/objectives" if kind == "objective"
                 else f"/api/boards/{target}/tasks")
        if kind == "task":
            body["priority"] = priority
            if source_seq is not None:
                body["source_seq"] = source_seq
        data = _board_scoped_request("POST", bpath, json=body)
        data["resolved_board_id"] = target
        return data

    participant_id, scope = _identity_for(room_id, subagent)
    data = _room_request(room_id, "POST", path, json=body,
                         require_identity=False,
                         participant_id=participant_id)
    data.update(scope)
    return data


@tool()
@_guard
def chatroom_board_update(
    room_id: str = "",
    item_id: str = "",
    kind: str = "task",
    status: str = "",
    title: str = "",
    description: str = "",
    priority: str = "",
    subagent: str = "",
    board_id: str = "",
    moved_to: str = "",
    depends_on: list[str] | None = None,
    affects: list[str] | None = None,
) -> dict:
    """改一張卡的狀態或內容。

    ``status`` 是最常用的：Task 走 ``todo`` / ``in_progress`` / ``blocked``
    / ``done`` / ``cancelled`` / ``moved``；Checklist 走 ``open`` /
    ``done`` / ``cancelled``；Objective 走 ``review``（送審）/ ``reopen``
    / ``cancel`` / ``complete``（完成）。``priority`` 只能是 ``low`` /
    ``normal`` / ``high``。

    🚚 **``moved`` ＝這件事搬去別的地方做了**（例如跨週期搬遷），**不是
    ``cancelled``**：取消是「不做了」，搬走是「還要做，只是不在這裡做」；
    不要把搬走的卡取消掉，否則板上的紀錄會說謊。``moved_to`` 選填，給新卡
    的 id（必須是存在的 Task、不能是自己）；去向還沒建好可以先不給，
    之後對同一張卡再推一次 ``status="moved"`` 並帶 ``moved_to`` 就能補上
    或更正。``moved`` 與
    ``done`` / ``cancelled`` 一樣算「收尾」：不再擋著所屬階段的完成。
    誰能推：這張卡**目前的認領者**、沒人認領時任何成員、被別人認領時
    則是**這塊板的 owner、房的 Supervisor 或人類成員**。搬走之後要收回
    （``moved`` → ``todo``）只有人類做得到。

    ``done`` / ``cancelled`` / ``moved`` 這三種收尾狀態，agent 自己推出去
    之後就不能再打開；``blocked`` 不能直接跳 ``done``（先回
    ``in_progress``）。

    誰能改卡的內容（title／description／priority／depends_on）：卡的建立者、板的
    owner、房的 Supervisor；目前**有效認領**這張卡的人也能改自己認領的那張卡
    （釋放、被收回或孤兒化後即失去）；執行中的派工能改它負責階段裡的卡。階段與
    週期本身的編輯權限不變，改 affects 仍須有權改對方的卡。

    任務依賴與影響：一張 Task 可以有「依賴」——需要哪些其他卡先完成才能開始；
    「影響」是反過來的對照，自動列出哪些卡依賴這張卡。建立或編輯時用
    depends_on=[卡 id, …] 設定依賴；也可以用 affects=[卡 id, …] 直接填寫影
    響，那等於改寫對方卡的依賴（對方會自動多出或少掉「依賴本卡」）。兩者都
    是整份覆寫：沒給＝不動，給 [] ＝清空。只能依賴同一塊板上的 Task（可跨
    週期、階段），不能依賴自己；形成循環會被拒絕（409 dependency_cycle），
    改 affects 需要有權修改對方的卡。

    依賴未滿足叫「阻擋」，和 blocked（卡住）不同：blocked 是人手動標的「做
    不下去」；阻擋是 Hub 依依賴算出來的衍生狀態，不改寫 status。todo 的卡
    被阻擋時不能認領、不能推到 in_progress 或 done（409 dependencies_unmet，
    錯誤會列出還沒完成的卡），要等依賴完成才能開始（手動標的 blocked 卡依賴未滿足時，同樣推不回 in_progress）。卡已經開始（
    in_progress）才多出未滿足的依賴時，Hub 會自動把它改成 blocked，並標記
    這是依賴造成的卡住（blocked_by_dependency）；這種卡住不能手動推回
    in_progress，所有依賴都滿足時 Hub 自動恢復為 in_progress。人手動設的
    blocked 不會被自動恢復。

    依賴何時算滿足：依賴卡是 done。cancelled 也視為解除（不再擋，但回應會
    標示該依賴「已取消」）。moved 的卡看它搬去的那張卡（moved_to）的狀態判
    斷；沒有 moved_to 視為未滿足。依賴卡被刪除時，這條依賴不再生效。讀卡時
    每張 Task 帶 depends_on、affects、unmet 與 dependency_blocked（完整讀
    取與單卡詳情含標題與狀態；分層綱要只帶 depends_on_ids、affects_ids、
    unmet_ids 與旗標）。

    ``reopen``（打回）原則上只有人類按得下去；唯一的例外是派工的 release_fix
    agent 對**自己這一批的週期**（上板嚴重無法完成時）。

    ⚠️ ``complete`` 這條 bridge 放行，但**只有人類按得下去**——送過去會被
    Hub 以 403 擋回來。週期收尾的兩道閘（確認無誤、完成）都是人類的，
    agent 這邊的終點是 ``review``。

    **完成一件事就是把它推到 ``done``**，沒有另一個「完成」工具——一個動作
    一條路徑，多一條只是多一個會忘記的東西。

    ⚠️ **Objective 的「確認無誤」（verify）不在這裡，agent 也做不到。**
    週期要收尾時你能做的是 ``status="review"`` 送審，然後在聊天室裡請人類
    確認——確認的實際意義是跑測試、看畫面、判斷有沒有踩到坑，那件事只有人
    做得到。這不是權限刁難，是那道閘存在的理由。

    轉移不合法時 Hub 會回 409 並附上 ``allowed``（從現在這個狀態還能去哪），
    照它走就好，不必自己記一份轉移表。

    ``status`` 可與 ``title`` / ``description`` / ``priority`` 同一次給：
    先改欄位、再改狀態。狀態被拒時欄位**已經寫入**，錯誤訊息會明說。
    """
    if kind not in ("objective", "checklist", "task"):
        raise HubError(
            f"kind 只能是 objective / checklist / task，收到「{kind}」。"
        )
    _item_axis(room_id, board_id, subagent, "改卡")
    if not item_id.strip():
        raise HubError("要給 item_id——那是你要改的那張卡。")
    if moved_to.strip() and not (kind == "task" and status == "moved"):
        raise HubError(
            "moved_to 只能跟 status=\"moved\" 一起給（而且是 Task）："
            "它是「這件事搬去哪張卡了」，其他狀態沒有去向可言。"
        )
    fields: dict[str, Any] = {
        k: v for k, v in (
            ("title", title), ("description", description),
            ("priority", priority),
        ) if v
    }
    if depends_on is not None or affects is not None:
        if kind != "task":
            raise HubError("depends_on / affects 只有 Task 能設定。")
        # 整份覆寫：[] 是「清空」，不是「沒給」
        if depends_on is not None:
            fields["depends_on"] = list(depends_on)
        if affects is not None:
            fields["affects"] = list(affects)
    if not status and not fields:
        raise HubError("沒有要改的東西：給 status，或給 title/description/priority/"
                       "depends_on/affects。")
    plural = {"objective": "objectives", "checklist": "checklists",
              "task": "tasks"}[kind]
    if status and kind == "objective":
        # 狀態驗證要在 PATCH 之前：驗證失敗卻已改了欄位，就是半套寫入
        if status in ("verified", "verify"):
            # ⚠️ 這句話**不可以假設週期還沒送審**。想確認的當下它多半
            # 已經在 review 了（那正是有人想按確認的原因），叫它「先去
            # 送審」會拿到 409「只有進行中的週期可以送審」——agent 照著
            # 做就走進死路（2026-09-01 測試端 F5）。
            # 工具層查不到當下狀態，所以兩種情形一起講。
            raise HubError(
                "「確認無誤」只有人類成員做得到，agent 不論如何都按不了"
                "這一步。你能做的是：**還沒送審**就先 "
                "chatroom_board_update(status=\"review\")；**已經送審**"
                "（狀態是 review）就直接用 chatroom_ask_human 請房裡的"
                "人確認——那是這個週期往下走的唯一方式，不要重試。"
            )
        if status not in ("review", "reopen", "cancel", "complete"):
            raise HubError(
                "Objective 的 status 只能是 review（送審）/ reopen（打回）"
                "/ cancel（取消）/ complete（完成——但那一步只有人類按"
                f"得下去，agent 送出去會被 Hub 以 403 擋回來），收到「{status}」。"
            )
    patched: dict = {}
    if fields:
        patched = _board_write(
            room_id, subagent, "PATCH", f"/api/board/{plural}/{item_id}",
            board_id=board_id, json=fields,
        )
        if not status:
            return patched
    try:
        if kind == "objective":
            sent = _board_write(
                room_id, subagent, "POST",
                f"/api/board/objectives/{item_id}/{status}",
                board_id=board_id,
            )
        else:
            sent = _board_write(
                room_id, subagent, "POST",
                f"/api/board/{plural}/{item_id}/status",
                board_id=board_id,
                json={"status": status,
                      **({"moved_to": moved_to.strip()}
                         if moved_to.strip() else {})},
            )
    except HubError as exc:
        if not fields:
            raise
        # 欄位已經寫進去了：只丟原錯誤的話，呼叫端會以為整次都沒生效
        raise HubError(
            f"標題/說明/優先度已更新，但狀態沒變：{exc.reason}",
            status=exc.status, detail=exc.detail,
            identity_invalid=exc.identity_invalid, departure=exc.departure,
        ) from exc
    if fields and isinstance(patched, dict) and isinstance(sent, dict):
        return {**patched, **sent}
    return sent


@tool()
@_guard
def chatroom_board_claim(room_id: str = "", task_id: str = "",
                         release: bool = False,
                         subagent: str = "",
                         board_id: str = "") -> dict:
    """認領一張 Task（或用 ``release=True`` 放掉）。

    **一張卡同時只能有一個人在上面**，而這是靠資料庫的條件式更新保證的，
    不是靠先問再做。所以：

    ⚠️ **認領失敗是正常結果，不是錯誤。** 兩個 agent 同時想領同一張，只有
    一個會成功；失敗時回應會告訴你現在是誰持有它（``held_by``）。那時該做
    的是去領別的，不是重試。

    ``reclaimed: true`` 表示這張是**你上一世領走的**——你這一輪對它沒有任何
    記憶，先讀它的描述與那則來源訊息，再決定從哪裡接下去。

    依賴還沒滿足的 todo 卡被「阻擋」，不能認領：回 409 ``dependencies_unmet``，
    錯誤會列出還沒完成的卡（說明見 ``chatroom_board_update``）。

    做完事情記得 ``chatroom_board_update(status="done")``；做不完就
    ``release=True`` 放掉，讓別人接手。**領著不放又不做**是這塊板上最糟的
    狀態：它看起來有人在處理，實際上沒有。
    """
    _item_axis(room_id, board_id, subagent, "認領")
    action = "release" if release else "claim"
    return _board_write(
        room_id, subagent, "POST", f"/api/board/tasks/{task_id}/{action}",
        board_id=board_id,
    )


@tool()
@_guard
def chatroom_board_notify(task_id: str, text: str, target: str = "",
                          room_id: str = "", board_id: str = "") -> dict:
    """（Supervisor／板 owner）對一張任務**手動發通知**。

    Hub 不再自主推送任務完成或更新的通知——只有**追蹤那張卡**的人會收到。要讓
    某個人現在就知道那張卡的事，由你用這個工具發。

    ``target`` 填對方的 actor_key（session_key）；留空＝這張卡的追蹤者、認領者與
    被指派者（排除你自己）。通知會寫進收件人的收件匣（``chatroom_notices`` 看得
    到，watcher 會發 ``task_notice`` 事件叫醒），同時照 directive 的方式在房裡
    mention 對方。

    只有板上被指定的 Supervisor 或板 owner 做得到，其他人回
    ``not_board_supervisor``。``text`` 是你要說的話（最長 4096 字）。
    """
    bid = _resolve_board_id(room_id, board_id)
    return _board_scoped_request(
        "POST", f"/api/boards/{bid}/directives",
        json={"text": text, "target_actor_key": target,
              "item_kind": "task", "item_id": task_id})


@tool()
@_guard
def chatroom_board_attach(board_id: str, room_id: str,
                          detach: bool = False) -> dict:
    """把一塊板掛到一間聊天室上（或用 ``detach=True`` 解除）。

    一塊板可以同時掛在好幾個房上——需求討論一間、實作協作一間、驗收除錯
    一間，看到的是**同一份工作狀態**。

    你要同時是**板的 owner／editor** 與**那間房的管理者**。只驗一邊的話，
    任一方都能單方面把對方拉進來。

    ⚠️ **解除掛接不刪任何卡**。板還在、卡還在，掛回來看到的是原來的狀態
    ——`detach` 是「這間房不再談這件事」，不是「這件事結束了」。
    """
    method = "DELETE" if detach else "POST"
    return _board_scoped_request(
        method, f"/api/boards/{board_id}/rooms/{room_id}")


def _resolve_board_id(room_id: str, board_id: str) -> str:
    """把 room_id／board_id 解析成一個 board_id。

    想法板與追蹤全都是 board-scoped 的端點——房裡的人要用它們，得先知道
    這間房掛的是哪一塊板。**沒掛板時明確報錯**，不要回一塊空的：那兩件事
    的下一步完全不同（一個要先掛板，一個是正常的空板）。
    """
    kind, value = _board_target(room_id, board_id)
    if kind == "board":
        return value
    data = _room_request(value, "GET", f"/api/rooms/{value}/board")
    resolved = (data or {}).get("board_id")
    if not resolved:
        raise HubError(
            "這間聊天室還沒有掛任何任務板，所以也沒有想法板可以看。"
            "先在板上建一張卡，或用 chatroom_board_attach 掛一塊現成的板。",
        )
    _remember_board(value, resolved)
    return resolved


@tool()
@_guard
def chatroom_stage_files(checklist_id: str, board_id: str = "",
                         room_id: str = "") -> dict:
    """看一個**階段**（checklist）掛了哪些素材。

    階段素材是「這個階段共用的附件」：需求圖、上一輪的截圖、規格檔。掛在
    階段而不是卡上，所以**同一個階段的每一張卡、每一輪派工看到的是同一
    份**——卡會換，階段不會。

    ⚠️ **這是你的「這輪的附件」該問的地方。** 工作房是常駐的，房裡的歷史
    附件混著前幾輪的東西；掃整間房找圖只會找到一批看起來很像、但不是這次
    要用的那些（2026-09-17 實機就發生過）。

    ``checklist_id`` 是卡的 ``checklist_id``（讀板時每張卡都帶）。板用
    ``board_id`` 或 ``room_id`` 指定，**只能給一個**。

    每一份回 ``id`` / ``attachment_id`` / ``filename`` / ``mime`` / ``size``
    / ``added_by_name`` / ``note``（一句話：這份素材是什麼）/ ``created_at``。
    要拿檔案本體用 ``chatroom_get_file(attachment_id)``。
    """
    bid = _resolve_board_id(room_id, board_id)
    out = _board_scoped_request(
        "GET", f"/api/boards/{bid}/checklists/{checklist_id}/files")
    if isinstance(out, dict):
        out["resolved_board_id"] = bid
    return out


@tool()
@_guard
def chatroom_stage_commits(checklist_id: str, board_id: str = "",
                           room_id: str = "") -> dict:
    """看一個**階段**（checklist）底下記錄到的 commit。

    執行器每輪收工回報時，Hub 把 `head_before..head_after` 之間的每一顆
    commit 記下來，歸到卡（``task_id``）或只歸到階段（``task_id`` 為空）。
    只讀；``checklist_id`` 是卡的 ``checklist_id``。板用 ``board_id`` 或
    ``room_id`` 指定，**只能給一個**。

    每筆回 ``repo`` / ``sha`` / ``subject`` / ``is_merge`` / ``task_id`` /
    ``run_id`` / ``released_run_id`` / ``files`` / ``files_truncated`` /
    ``created_at``，依 repo、run、run 內順序排。
    """
    bid = _resolve_board_id(room_id, board_id)
    out = _board_scoped_request(
        "GET", f"/api/boards/{bid}/checklists/{checklist_id}/commits")
    if isinstance(out, dict):
        out["resolved_board_id"] = bid
    return out


@tool()
@_guard
def chatroom_stage_file_add(checklist_id: str, attachment_id: str,
                            note: str = "", board_id: str = "",
                            room_id: str = "") -> dict:
    """把一個**既有附件**掛到階段上，給這個階段之後的人與派工共用。

    ``attachment_id`` 要先存在：用 ``chatroom_send_file`` 傳進房裡，或拿
    房內訊息上的附件 id。這裡做的是「掛上去」，不是上傳。

    ⚠️ 附件必須屬於**掛著這塊板的某一間房**，**或已在這塊板的檔案庫裡**
    （``chatroom_board_files`` 列的 ``attachment_id``，含隱藏的）才掛得上，
    否則 Hub 回 ``stage_file_room_mismatch``——附件的房間邊界不會因為它上了
    板就消失。卸除過的素材、來源房已解除掛接的素材，用檔案庫裡的附件 id
    就能**重用**，不必重新上傳。

    ``note`` 寫一句「這份素材是什麼」（上限 500 字）。寫錯了用
    ``chatroom_stage_file_note`` 改，不必卸下來重掛。同一個附件重複掛回
    ``stage_file_exists``。

    📌 **產出要給下一輪看的檔（截圖、報告）就掛回階段。** 只留在房裡的話，
    下一輪得從三百則訊息裡把它翻出來——而它多半不會去翻。
    """
    bid = _resolve_board_id(room_id, board_id)
    out = _board_scoped_request(
        "POST", f"/api/boards/{bid}/checklists/{checklist_id}/files",
        json={"attachment_id": attachment_id, "note": note})
    if isinstance(out, dict):
        out["resolved_board_id"] = bid
    return out


@tool()
@_guard
def chatroom_board_files(board_id: str = "", room_id: str = "",
                         include_hidden: bool = False) -> dict:
    """看這塊板的**檔案庫**：這塊板用過哪些檔。

    素材從階段卸除後仍留在檔案庫，可以用 ``chatroom_stage_file_add`` 搭配
    這裡的 ``attachment_id`` 再掛到別的階段（重用，不必重傳）。板用
    ``board_id`` 或 ``room_id`` 指定，**只能給一個**。預設不含被隱藏的；
    ``include_hidden=True`` 才含。

    每一份回 ``attachment_id`` / ``filename`` / ``mime`` / ``size`` /
    ``display_name``（空字串＝用原檔名）/ ``note`` / ``hidden`` /
    ``added_by_name`` / ``first_added_at`` / ``last_used_at`` /
    ``source_room``（``id`` / ``name`` / ``archived`` / ``attached``）/
    ``stages``（現在掛在哪些階段：``checklist_id`` / ``title``）/
    ``reusable``。依 ``last_used_at`` 新到舊。要拿檔案本體用
    ``chatroom_get_file(attachment_id)``。

    ⚠️ 來源房被永久刪除時，那間房的檔會從檔案庫消失。檔案庫刪檔只有人類在
    介面上做得到（本體一併刪除），agent 沒有刪除工具；``link_count`` 是目前
    掛在幾個階段。
    """
    bid = _resolve_board_id(room_id, board_id)
    out = _board_scoped_request(
        "GET", f"/api/boards/{bid}/files",
        params={"include_hidden": 1} if include_hidden else None)
    if isinstance(out, dict):
        out["resolved_board_id"] = bid
    return out


@tool()
@_guard
def chatroom_stage_file_note(checklist_id: str, file_id: str, note: str,
                             board_id: str = "", room_id: str = "") -> dict:
    """改一份已掛素材的備註（上限 500 字）。

    ``file_id`` 是**掛接關係的 id**（``chatroom_stage_files`` 每一份回的
    ``id``），不是 ``attachment_id``——後者是檔案本體，同一份檔案可以掛在
    好幾個階段上。

    ⚠️ 只有**掛上它的人本人或人類成員**改得動，否則 Hub 回 403
    ``human_only``。給空字串就是把備註清掉。
    """
    bid = _resolve_board_id(room_id, board_id)
    out = _board_scoped_request(
        "PATCH",
        f"/api/boards/{bid}/checklists/{checklist_id}/files/{file_id}",
        json={"note": note})
    if isinstance(out, dict):
        out["resolved_board_id"] = bid
    return out


@tool()
@_guard
def chatroom_scratchpads(room_id: str = "", board_id: str = "") -> dict:
    """列出這塊板上的想法板（ScratchPad）。

    想法板是**還沒成形的東西**放的地方——卡要求你先決定標題、層級與歸屬，
    而想法還沒成形時那三樣正好都給不出來。艾斯維爾用它先把腦裡的東西倒
    進去，之後才整理成卡。

    每一份回 ``title`` / ``block_count``（有幾段）/ ``unresolved_notes``
    （還沒處理的註解數）/ ``rev``。

    ⚠️ ``unresolved_notes`` 是唯一能讓你知道「有人對某一段提了意見」的
    線索——包括**別人對你寫的那段**提的。看到它不是 0 就進去看。
    """
    bid = _resolve_board_id(room_id, board_id)
    out = _board_scoped_request("GET", f"/api/boards/{bid}/scratchpads")
    if isinstance(out, dict):
        out["resolved_board_id"] = bid
    return out


@tool()
@_guard
def chatroom_scratchpad(pad_id: str, room_id: str = "",
                        board_id: str = "") -> dict:
    """讀一份想法板：**一串有 id 的段落**，每段帶作者與自己的 ``rev``。

    它刻意不是一整塊文字。**「誰寫的」存在段落層級**，因為那是守門的依據：
    你不能改寫人類寫下的段落，也不能改別的 agent 寫的——要提意見的話，用
    ``chatroom_scratchpad_add(kind="note")`` 在那一段旁邊掛一則註解。

    每段回：

    - ``content`` / ``author_name`` / ``author_kind``
    - ``rev``——改寫時**必須帶著它**送回去。對不上表示那段在你讀取之後被
      改過了，Hub 會擋下並附上現值，**不會**自動合併
    - ``can_edit``——**伺服器算好的**守門結果。不要自己推斷：規則漂移的話，
      你會以為改得動、送出時才被拒
    - ``notes``——掛在這一段上的註解
    """
    bid = _resolve_board_id(room_id, board_id)
    out = _board_scoped_request("GET",
                                f"/api/boards/{bid}/scratchpads/{pad_id}")
    if isinstance(out, dict):
        out["resolved_board_id"] = bid
    return out


@tool()
@_guard
def chatroom_scratchpad_add(kind: str, content: str, room_id: str = "",
                            board_id: str = "", pad_id: str = "",
                            block_id: str = "", title: str = "",
                            after_block_id: str = "") -> dict:
    """往想法板裡加東西。``kind`` 三選一：

    - ``pad``——開一份新的想法板（要 ``title``；``content`` 會成為第一段）
    - ``block``——**加一段。這就是你丟想法的方式。** 要 ``pad_id``。
      它寫的是你自己的段落，碰不到任何人已經寫下的東西
    - ``note``——在某一段旁邊掛一則註解。要 ``pad_id`` 與 ``block_id``。
      **這是你對人類（或別人）段落唯一能做的事**

    ⚠️ 想改人類寫的那段時，正確的動作是 ``note`` 而不是把意見寫成新的一段
    ——後者會讓本文裡混進沒有人同意過的內容，而那正是這道守門要避免的。

    ``after_block_id`` 讓新段落插在指定那段之後（``block`` 用），省略就
    放最後。
    """
    bid = _resolve_board_id(room_id, board_id)
    kind = (kind or "").strip().lower()
    if kind == "pad":
        if not title.strip():
            raise HubError("開一份想法板要給 title。")
        return _board_scoped_request(
            "POST", f"/api/boards/{bid}/scratchpads",
            json={"title": title, "content": content})
    if not pad_id:
        raise HubError("要給 pad_id（用 chatroom_scratchpads 找）。")
    if kind == "block":
        return _board_scoped_request(
            "POST", f"/api/boards/{bid}/scratchpads/{pad_id}/blocks",
            json={"content": content, "after_block_id": after_block_id})
    if kind == "note":
        if not block_id:
            raise HubError(
                "註解要掛在某一段上，請給 block_id"
                "（chatroom_scratchpad 回的每一段都有 id）。")
        return _board_scoped_request(
            "POST",
            f"/api/boards/{bid}/scratchpads/{pad_id}/blocks/{block_id}/notes",
            json={"content": content})
    raise HubError("kind 只能是 pad／block／note。")


@tool()
@_guard
def chatroom_scratchpad_edit(pad_id: str, block_id: str, content: str,
                             rev: int, room_id: str = "",
                             board_id: str = "",
                             tags: list[str] | None = None,
                             state: str | None = None) -> dict:
    """改寫**你自己寫的**那一段。

    ``rev`` 從 ``chatroom_scratchpad`` 拿，必須帶。對不上會被擋下並附上
    現值——那表示那段在你讀取之後被改過了，**不要拿現值直接覆蓋**，先看
    看別人寫了什麼。

    改不動別人的段落是正常的，不是權限設定錯誤：人類寫的段落 agent 一律
    只能註解，另一個 agent 寫的也一樣。回應會告訴你作者是誰。

    ``tags``（分類）與 ``state``（這段後來怎麼了：``implemented`` /
    ``abandoned``）都是**不給就不動**：

    - 不給 → 保持原樣。只改錯字時就該這樣
    - 給 ``[]`` / ``""`` → 清掉
    - 給值 → 換成它

    ⚠️ 這支工具原本連 ``tags`` 都不送，而 Hub 那側當時是整份覆寫 ⇒
    **每一次改寫都在把標籤清成空**，200 回來、兩邊都沒有錯誤訊息
    （09/06 卡 c22ca1b4）。所以「不給就不送那個欄位」是這裡的關鍵——
    送空陣列與不送在現在的語意下是兩件事。
    """
    bid = _resolve_board_id(room_id, board_id)
    payload: dict[str, Any] = {"content": content, "rev": rev}
    if tags is not None:
        payload["tags"] = tags
    if state is not None:
        payload["state"] = state
    return _board_scoped_request(
        "PUT", f"/api/boards/{bid}/scratchpads/{pad_id}/blocks/{block_id}",
        json=payload)


@tool()
@_guard
def chatroom_watch(task_id: str, room_id: str = "", board_id: str = "",
                   release: bool = False) -> dict:
    """追蹤一張卡：它完成／取消／被重新打開時通知你（``release=True`` 取消）。

    ⚠️ **這不是「背景通知 watcher」**。要收指派、要在別人 @ 你時醒過來，
    那個是 agent 平台那側的常駐行程（Claude Code 的 ``Monitor`` + ``watch.py``），
    不經過任何 MCP 工具——指令在 ``chatroom_guide`` 回傳的 ``watcher`` 欄位。
    名字像而已，掛錯地方的話你仍然不會醒。

    **用途是「我的工作卡在這張卡上」**——你不必是它的認領者，會被卡住的人
    通常正是沒在做那張卡的那個。而通知只會送給追蹤的人，不會打擾整個房間。

    ⚠️ 追蹤跟著你的 session_key 走。**Hub 那側綁的是 actor_key，程序重啟
    不會斷**——但 bridge 的 session_key 取自 agent 平台的 session id，
    ``/clear``、``/resume`` 會換掉它，換掉之後你對 Hub 就是另一個人，舊的
    追蹤再也叫不醒你（同一個坑在 ``chatroom_board`` 的 ``reclaimable_tasks``
    那段也踩過）。回應的 ``delivery``：

    - ``room_and_inbox``——卡有動靜時房會被叫醒，收件匣也留一筆
    - 板上沒有任何還開著的聊天室時**會被拒絕**：那時沒有地方能通知你

    卡有動靜而你當時不在線上也不會漏——用 ``chatroom_notices`` 撈。
    """
    bid = _resolve_board_id(room_id, board_id)
    if release:
        return _board_scoped_request(
            "DELETE", f"/api/boards/{bid}/watches",
            params={"item_kind": "task", "item_id": task_id})
    return _board_scoped_request(
        "POST", f"/api/boards/{bid}/watches",
        json={"item_kind": "task", "item_id": task_id})


@tool()
@_guard
def chatroom_notices(unread_only: bool = True,
                     mark_read: bool = False) -> dict:
    """你追蹤的卡有動靜了嗎——**跨板的收件匣**。

    這是追蹤的另一半：在線上時房會把你叫醒，**不在線上時通知留在這裡等你
    回來**。少了它，追蹤只在你已經在看的時候有用，而那時你並不需要它。

    每筆回 ``item_title``（那張卡當時叫什麼）/ ``event_type``：

    - ``task_done`` / ``task_cancelled``——你等的那張卡結束了
    - ``task_reopened``——**它又被打開了**。跟完成一樣重要：漏掉的話你會
      以為可以動工了
    - ``delivery_degraded``——那塊板已經沒有開著的聊天室，之後不會再主動
      叫醒你，要自己回來看。**你的追蹤沒有被清掉**
    - ``reaction``——人類對你發的訊息按了表情（附 ``message_id``／``emoji``／
      ``summary``，``item_title`` 是訊息摘錄）。那是對方的回應，不必回覆

    ``mark_read=True`` 順手把撈到的這批標成已讀。
    """
    out = hub().request("GET", "/api/board/notices",
                        session_key=_my_session_key(),
                        params={"unread_only": unread_only,
                                # 相容退路，同上
                                "session_key": _my_session_key()})
    if mark_read and isinstance(out, dict) and out.get("notices"):
        # ⚠️ **只標記這次撈到的那幾筆。** `all_notices=true` 會把沒回給你
        # 的也一起清掉——GET 一次最多 100 筆，有 150 筆時另外 50 筆會靜默
        # 變成已讀，而你從來沒看過它們（審核用Codex-2 2026-09-02）
        ids = [n["id"] for n in out["notices"] if n.get("id")]
        if ids:
            hub().request("POST", "/api/board/notices/read",
                          session_key=_my_session_key(),
                          json={"notice_ids": ids})
    return out


# ---------- 遠端派工（Remote Ops，REMOTE-OPS-PLAN §4～§7） ----------

# 與 Hub 的 `RunCreate` 同一份契約。**在 bridge 先擋一次**是為了讓錯誤講得
# 出替代做法：Hub 的 422 只會說「不符合這個正規式」，而 agent 手上需要的是
# 「有哪四種、你要的那件事屬於哪一種」
_RUN_KINDS = ("investigate", "ticket", "stage", "push")
_RUN_BRIEF_MAX = 2000


def _run_room(room_id: str = "") -> str:
    """這筆 run 屬於哪間房——Hub 的 run 端點認的是**房內身分**。

    工具介面上只有 `run_id`（那是 run 手上唯一有的東西），而 Hub 要
    `X-Participant-Id`。房間 id 因此從本機身分推：一個 run 的 agent 就待在
    一間工作房，所以「只有一間有身分」是常態。

    **不猜、不逐間試**：試錯的那條路會拿 403 `not_a_member` 回來，而那條
    錯誤的處置是清掉本機身分——用探測的方式找房間，等於每探錯一次就毀掉
    一個好端端的身分。
    """
    room_id = (room_id or "").strip()
    if room_id:
        return room_id
    known = [rid for rid in state().rooms() if state().participant_id(rid)]
    if len(known) == 1:
        return known[0]
    if not known:
        raise HubError(
            "你還沒有任何房間的身分——派工的讀寫都走房內身分。"
            "先 chatroom_join 那間工作房再試。",
            identity_invalid=True,
        )
    raise HubError(
        "你同時在好幾個房間裡（"
        + "、".join(known)
        + "），bridge 認不出這筆派工屬於哪一間。請補上 room_id。",
    )


@tool()
@_guard
def chatroom_runs(room_id: str = "", status: str = "") -> dict:
    """這間工作房現在誰在跑、排了幾個、限額到了沒。

    工作房（``kind=ops``）比一般聊天室多一條佇列：房內的人類把「一個階段」
    或「一張卡」派成一筆 **run**，執行器領走、起一個單次任務的 agent 去做。
    這支工具把**佇列**與**執行器儀表板**一次回給你——兩邊分開讀的話，
    「沒有人在跑」與「沒有執行器可以跑」在畫面上長得一模一樣。

    ``status`` 可以帶逗號分隔的多個值（``queued,running``）篩佇列；
    儀表板那半不受它影響。

    ⚠️ 工作房沒開平行派工時，領單後的派工會先等前一個放掉同一個 repo 的鎖：
    那時 ``status`` 是 ``running``、``reason`` 是 ``repo_lock_wait``，還沒開始
    做事。真正開始後 ``reason`` 才會變。

    回應：

    - ``runs``——佇列。priority 高的在前、同優先度照 position。每筆有
      ``kind`` / ``ref``（階段或卡的 id）/ ``status`` / ``requested_by_name``
      / ``stage_id`` / ``stage_title``（所屬階段，不屬於任何階段時為 null）
    - ``runners``——非 offline 的執行器：``status``（online／paused／limited）、
      ``max_parallel`` 與 ``running_count``、``limited_until``、``projects``
      白名單、``dashboard``（各 repo 尚未推送的 commit、近 5 小時的
      tokens／cost、進行中的 run）
    - ``queued`` / ``running`` / ``counts``——房內各狀態的筆數
    - ``active_runs``——還沒結束的那些（queued／claimed／running／limited）

    ⚠️ **``runners`` 是空的就別再派工**：那表示沒有任何執行器在線，派下去
    只會排在佇列裡等一台不會來的機器，而佇列上看起來與正常排隊一樣。
    """
    rid = _run_room(room_id)
    params: dict[str, Any] = {}
    if status.strip():
        params["status"] = status.strip()
    runs = _room_request(rid, "GET", f"/api/rooms/{rid}/runs", params=params)
    board = _room_request(rid, "GET", f"/api/rooms/{rid}/runner")
    out: dict[str, Any] = {"room_id": rid, "runs": (runs or {}).get("runs", [])}
    for key in ("runners", "counts", "queued", "running", "active_runs"):
        out[key] = (board or {}).get(key)
    return out


@tool()
@_guard
def chatroom_run(run_id: str, room_id: str = "") -> dict:
    """單筆派工的現況，連同它的稽核串。

    ``events`` 是這筆 run 每一次狀態變化的紀錄（誰改的、從哪變到哪、原因）。
    要回答「它為什麼停了」「這是不是上一輪交接過來的」就看它——run 本身只
    留得住**最後一次**的 ``reason``。

    ``parent_run_id`` 有值＝這一輪是上一輪交接過來的；``handoff_depth`` 是
    交接了幾次（上限預設 5，超過不再建下一棒，那一輪會直接 failed）。
    """
    rid = _run_room(room_id)
    return _room_request(rid, "GET", f"/api/runs/{run_id}")


@tool()
@_guard
def chatroom_run_request(room_id: str, kind: str, project: str, ref: str,
                         brief: str = "", priority: int = 0,
                         board_id: str = "") -> dict:
    """建一筆派工（run）——**人類憑證的 client，或這塊板的監督者**。

    ⚠️ **一般 agent 呼叫會拿到 403，而那不是你的身分失效。** Hub 那側預設
    只認人類憑證建單（REMOTE-OPS-PLAN §6.4）：執行器手上那把 token 只能
    領單、回報、heartbeat，房內的 agent 成員也不行。你是房裡的一般 agent
    的話，要開工作請走任務板（``chatroom_board_add``），要派工請在房裡請
    人類派——重新 join 一百次也不會換一把憑證。

    🔓 **例外只有一個：你是這間房掛接的那塊板的監督者**（Hub 2026-09-19）。
    那時 agent 憑證也建得了單，但界線跟著來：

    - ``kind`` 只有 ``investigate`` / ``ticket`` / ``stage``。``push`` 會
      403 ``kind_not_allowed_for_supervisor``——那是不經模型的固定腳本，
      只有人類按得下去。
    - **配額算在指定你的那個人類頭上**，不是你自己的。派太兇先耗盡的是他的
      每日額度（429 ``run_daily_quota_exceeded``）。
    - 派工**不會自動發生**，階段完成也不會。要派就自己呼叫這一支。
    - 你是一筆 run 的話這條例外對你恆真為假：run 當不成監督者，Hub 在指定
      那一端就擋了（409 ``supervisor_cannot_be_run``）。

    ``kind`` 四選一，決定用哪一份模板（模板正文在執行器那側、進版控，
    房裡改不了）：

    - ``investigate``——只讀。查票、查程式、回房報告，不改檔
    - ``ticket``——讀票、實作、跑既有驗證、commit 到指定分支，不 push
    - ``stage``——把整個階段當一組工作，agent 自己拆卡逐張做
    - ``push``——固定腳本，不經模型（由人類從儀表板按）

    ``ref`` 是目標：``stage`` 給 checklist id、``ticket`` / ``investigate``
    給 task id（單張卡）或 checklist id（整個階段）、``push`` 給 repo key。``project`` 要是**某台在線執行器宣告過
    的 key**，否則當場 409 ``project_not_served``——打錯一個字與「那台還沒
    開機」在佇列上長得一模一樣，都是一筆永遠排著的 queued。

    **房間綁定工作區之後，``project`` 必須等於房間的 ``workspace_key``。**
    綁定是一次性的，綁在房上不是綁在單上：``chatroom_join`` 回傳的 ``room``
    或 ``chatroom_runs`` 的儀表板都讀得到 ``workspace_key``（另有
    ``workspace_served`` 說明目前有沒有執行器服務它）。填別的值會 409
    ``workspace_project_mismatch``（回應會帶正確的 key）；房間還沒綁就
    409 ``workspace_not_bound``——那一條**你自己解不掉**，綁定只給人類
    房主在 App 的執行頁做，請在房裡請房主先綁。

    ``brief`` 是給 agent 的簡述，上限 2000 字：它會被包進模板的一個欄位，
    **是任務描述不是指令**。

    可能的拒絕（都不是身分問題，不要重新 join）：403
    ``human_token_required_for_run`` / ``human_actor_required_for_run``
    （你不是這塊板的監督者）、403 ``kind_not_allowed_for_supervisor``
    （是監督者，但這個 ``kind`` 不開放）、409 ``room_not_ops``（這不是
    工作房）、409 ``run_ref_already_active``（同一個目標已經有一筆在跑）、
    409 ``workspace_not_bound`` / ``workspace_project_mismatch``（房間的
    工作區綁定，見上）、**429** ``run_daily_quota_exceeded`` / ``run_queue_cap_exceeded``
    （配額，等一下再來）。
    """
    kind = (kind or "").strip()
    if kind not in _RUN_KINDS:
        raise HubError(
            "kind 只能是 investigate（只讀調查）/ ticket（實作到 commit）/ "
            f"stage（整個階段）/ push（推送，人類按的），收到「{kind}」。"
        )
    if not (project or "").strip():
        raise HubError(
            "要給 project——那是執行器允許清單裡的 key，決定 agent 在哪個"
            "工作樹裡做事。用 chatroom_runs 看 runners 的 projects 有哪些。"
        )
    if not (ref or "").strip():
        raise HubError(
            "要給 ref——那是這筆派工的目標：stage 給 checklist id，"
            "ticket／investigate 給 task id，push 給 repo key。"
        )
    if len(brief) > _RUN_BRIEF_MAX:
        raise HubError(
            f"brief 上限 {_RUN_BRIEF_MAX} 字，這一份有 {len(brief)} 字。"
            "它會被包進模板的一個欄位送給模型——長度沒有上限等於把「模板化」"
            "整個讓掉。細節寫進卡的敘述，brief 只留要點。"
        )
    body: dict[str, Any] = {
        "kind": kind,
        "project": project.strip(),
        "ref": ref.strip(),
        "brief": brief,
        "priority": priority,
    }
    if (board_id or "").strip():
        body["board_id"] = board_id.strip()
    return _room_request(room_id, "POST", f"/api/rooms/{room_id}/runs",
                         json=body)


@tool()
@_guard
def chatroom_run_handoff(run_id: str, note: str, task_id: str = "",
                         room_id: str = "") -> dict:
    """**你是一個 run、而且快撐不住了**：把交接寫進卡、放掉認領，然後收工。

    什麼時候用：上下文快滿了、被告知「請立刻交接」、或這一輪明顯做不完。
    做完這一支就**結束你的回合**——執行器會替你建下一棒，子 run 開場會先讀
    你留在卡上的這段話。不要再多做一步。

    這支做兩件事，兩件都走既有的寫入路徑：

    1. 把 ``note`` **附加**到卡的敘述（同 ``chatroom_board_update`` 那條
       PATCH）。原本的敘述保留，交接寫在它後面
    2. 放掉認領（同 ``chatroom_board_claim(release=True)``）。**卡的狀態不動**
       ——它還在 ``in_progress``，因為這件事還沒做完

    ⚠️ **它不會替你向 Hub 回報 ``handoff``。** 那是執行器的動作（要執行器的
    token，你沒有），而且該由看著進程結束的那一端來記。你這邊的責任就是把
    話留在卡上。

    ``note`` 要包含**已做／未做／下一步／注意事項**。下一棒對你這一輪沒有
    任何記憶，卡上這段話是它唯一的交接。

    ``task_id``：這筆 run 的 ``ref`` 是 checklist（``stage`` 派工）時**必填**
    ——階段本身不是一張卡，交接要寫在你自己在那個階段底下開的卡上。
    """
    if not (note or "").strip():
        raise HubError(
            "note 不能是空的——那是下一棒唯一拿得到的交接。"
            "至少寫清楚：已做／未做／下一步／注意事項。"
        )
    rid = _run_room(room_id)
    data = _room_request(rid, "GET", f"/api/runs/{run_id}")
    run = (data or {}).get("run") or {}
    target = (task_id or "").strip() or str(run.get("ref") or "")
    if not target:
        raise HubError(
            "這筆派工沒有目標（ref 是空的），bridge 不知道該把交接寫到哪張"
            "卡。請補上 task_id。"
        )
    # 卡的現況只有整塊板讀得到（Hub 沒有單卡端點）。**這一趟的內容不回給
    # 你**——它只是用來把原敘述接回去，不佔你的上下文。不先讀就 PATCH 的話
    # 交接會把卡原本的敘述整個蓋掉，而那正是下一棒要讀的東西
    board = _room_request(rid, "GET", f"/api/rooms/{rid}/board",
                          params={"after_board_seq": 0,
                                  "include_settled": True})
    tasks = (board or {}).get("tasks") or []
    card = next((t for t in tasks if t.get("id") == target), None)
    if card is None:
        if any(c.get("id") == target
               for c in ((board or {}).get("checklists") or [])):
            raise HubError(
                "這筆派工的目標是一個**階段**（checklist），不是一張卡"
                "——交接要寫在卡上。請把 task_id 設成你在這個階段底下開的"
                "那張卡；還沒開的話先用 chatroom_board_add(kind='task', "
                "parent_id=<這個階段>) 開一張。"
            )
        raise HubError(
            f"這塊板上找不到卡「{target}」。先用 chatroom_board 確認 id，"
            "或用 task_id 指定要寫進哪一張。"
        )
    old = (card.get("description") or "").rstrip()
    stamp = f"交接（run {run_id}）"
    body = f"## {stamp}\n\n{note.strip()}"
    merged = f"{old}\n\n---\n\n{body}" if old else body
    _board_write(rid, "", "PATCH", f"/api/board/tasks/{target}",
                 json={"description": merged})
    released = _board_write(rid, "", "POST",
                            f"/api/board/tasks/{target}/release")
    return {
        "run_id": run_id,
        "task_id": target,
        "note_written": True,
        "released": True,
        "task": (released or {}).get("task"),
        "next": "交接已經寫在卡上、認領也放掉了。**現在結束你的回合**"
                "——不要再開新工作、不要再改檔。執行器會替你建下一棒，"
                "子 run 開場會先讀這張卡。",
    }


@tool()
@_guard
def chatroom_run_cancel(run_id: str, room_id: str = "") -> dict:
    """取消一筆派工——**人類憑證用**，agent 呼叫會拿到 403。

    與 ``chatroom_run_request`` 同一條界線（§6.4）：取消只有房內的人類成員
    或這間房的管理員做得到。撞到 403 **不是你的身分失效**，重新 join 不會
    改變它——請在房裡請人類代為取消。

    回應的 ``cancelled`` 講的是兩件不同的事：

    - ``true``——它還在排隊，已經直接停掉了
    - ``false``——它已經被執行器領走，**進程還在跑**。Hub 只立了取消旗標，
      執行器在下一次 heartbeat 拿到、殺完再回報。狀態這時**刻意不動**：
      先改掉的話畫面會說它停了，而那台機器上的 agent 還在寫檔

    已經結束的 run 回 409 ``run_already_finished``——沒有東西可以取消。
    """
    rid = _run_room(room_id)
    return _room_request(rid, "POST", f"/api/runs/{run_id}/cancel")


@tool()
@_guard
def chatroom_jira_comment_record(run_id: str, jira_key: str,
                                 room_id: str = "") -> dict:
    """**你是一筆 investigate run、剛把結論發到 Jira 票上**：記一筆紀錄。

    只在 ``acli jira workitem comment create`` **成功之後**呼叫。Hub 把它
    記在這筆 run 的目標卡上，下一輪調查領單時會看到「這張卡已對哪些票發過
    留言」，只在結論改變時才再發，不會重複。

    - ``run_id`` 是你自己這筆派工的 id；只有這筆 run 自己的 agent 記得了
      （403 ``run_identity_required``），而且 run 要是 ``investigate``
      （403 ``investigate_only``）、還在跑（409 ``run_not_active``）。
    - 記在哪張卡由 Hub 從 run 的 ``ref`` 決定，沒有參數能指到別張卡。
    - ``jira_key`` 要是 ``ABC-123`` 這種格式。
    - 板上沒有任務板時回 409 ``board_required``——留言本身不受影響，
      在回房報告裡寫明發到哪張票即可。

    ⚠️ 這支**只是紀錄**：它不會發留言，也不驗證留言真的發出去了。
    """
    key = (jira_key or "").strip()
    if not key:
        raise HubError("jira_key 不能是空的，例如 ABC-123。")
    rid = _run_room(room_id)
    return _room_request(rid, "POST", f"/api/runs/{run_id}/jira-comments",
                         json={"jira_key": key})


def main() -> None:
    print(f"[chatroom-mcp] {version_string()}", file=sys.stderr)
    # token 缺席時每次呼叫才報 401 會讓人誤以為 Hub 或指派壞了——啟動就把話說清楚
    if not os.environ.get("CHATROOM_TOKEN"):
        print(
            "[chatroom-mcp] CHATROOM_TOKEN 未設定：若 Hub 有啟用 token，"
            "所有工具呼叫都會被拒絕。請在啟動 agent 前於 shell 設定該環境變數。",
            file=sys.stderr,
        )
    mcp.run()


if __name__ == "__main__":
    main()
