"""`PreToolUse` hook：硬限制的執行點（REMOTE-OPS-PLAN §6.4）。

由 run 專用的 ``settings.json`` 以 ``python <這個檔案>`` 呼叫，matcher 是
``Bash|PowerShell|Write|Edit|MultiEdit|NotebookEdit``。

- exit 0：放行，順手把這次呼叫寫進 run 的 ``tool.log``。
- exit 2：擋下來，stderr 的內容會**原樣回給模型**
  （形狀是 ``PreToolUse:<Tool> hook error: [<hook>]: <stderr>``）。

三種擋法：``handoff.flag`` 存在（context 到頂，要交接）、``soft_stop.flag``
存在（房裡請它收尾）與規則不允許。

放行時還有一條**不中斷**的路：``inject.jsonl`` 裡沒消費過的行（房裡 @ 這筆
run 的訊息）會用 JSON 輸出的
``hookSpecificOutput.additionalContext`` 附給模型——官方文件把它定義成
「Extra context to show Claude about the tool call」，是 PreToolUse 底下唯一
不必 deny 就能讓文字進到模型 context 的欄位（``permissionDecisionReason``
只在 deny 時才回給模型）。**不帶 `permissionDecision`**：放行與否仍由既有的
權限流程決定，這個 hook 只是搭一段話上去。
理由一律講「這是系統限制」並指出替代路徑——實測模型被擋之後會換個工具再試
一次然後放棄，不講清楚它只會在那裡繞。

這個殼**不做判斷**：規則全在 ``chatroom_runner.guard``，因為那裡才測得到。
"""

from __future__ import annotations

import json
import os
import posixpath
import re
import sys
import threading
from pathlib import Path

# 🚨 config／guard 不在模組層 import，而是在 `main()` 的 try 裡才載入
# （`_load_guard`）：模組層的 import 失敗（guard.py 有語法錯、套件被改壞）會
# 讓整支 hook 以 exit 1 結束，Claude Code 當非阻斷錯誤、工具照跑。
# 這支殼自己只依賴標準函式庫，載入失敗一律 exit 2。
INJECT_CURSOR_NAME = INJECT_FILE_NAME = SOFT_STOP_FLAG_NAME = ""
GuardContext = apply_event_cwd = check_tool = None
canonical_jira_attach_command = None
commit_card_hint = None
GUARDED_TOOLS: frozenset = frozenset()

# 守衛自己的時限（秒）。Claude Code 的 hook 逾時是**非阻斷**：逾時的 PreToolUse
# 不擋工具、照常走權限流程。所以守衛先自己認輸——到時間就 exit 2，不放行
WATCHDOG_SECONDS = 25.0
WATCHDOG_MESSAGE = (
    "這是系統限制：守衛在時限內沒有檢查完這次呼叫，這一輪不放行。"
    "請把指令拆短（或減少參數）後再試一次。")


def _load_guard() -> None:
    # 以腳本身分被呼叫時 package 不在路徑上。往上兩層就是 `runner/`
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
    from chatroom_runner import config, guard
    names = globals()
    names["INJECT_CURSOR_NAME"] = config.INJECT_CURSOR_NAME
    names["INJECT_FILE_NAME"] = config.INJECT_FILE_NAME
    names["SOFT_STOP_FLAG_NAME"] = config.SOFT_STOP_FLAG_NAME
    names["GuardContext"] = guard.GuardContext
    names["apply_event_cwd"] = guard.apply_event_cwd
    names["check_tool"] = guard.check_tool
    names["canonical_jira_attach_command"] = (
        guard.canonical_jira_attach_command)
    names["commit_card_hint"] = guard.commit_card_hint
    names["GUARDED_TOOLS"] = frozenset(guard.TOOL_MATCHER.split("|"))

HANDOFF_MESSAGE = (
    "context 已達上限，這是系統限制：請立刻把已做／未做／下一步寫到卡、"
    "釋放認領，然後結束，不要再做任何其他事。"
)
SOFT_STOP_MESSAGE = (
    "房裡請你收尾：請在目前步驟收尾，寫收工摘要後結束，不要再開新工作。"
)


def _run_dir() -> Path:
    return Path(os.environ.get("CHATROOM_RUNNER_RUN_DIR", "."))


def _append_tool_log(run_dir: Path, tool_name: str, payload: dict,
                     verdict: str, cwd: str = "") -> None:
    """放行也要留痕（§6.4「允許但記錄」）。

    🚨 log 寫不成功**不能影響判決**：放行與拒絕都先寫 log，這裡一旦丟出
    例外，整支 hook 就崩成 exit 1，Claude Code 把它當非阻斷錯誤、工具照跑。
    所以 OSError 與編碼類的例外（孤立 surrogate 之類）都吞掉。
    """
    try:
        entry = {"tool": tool_name, "verdict": verdict, "input": payload}
        if cwd:
            # hook 事件的 cwd（呼叫當下 shell 的目錄）：留痕供事後對照
            entry["cwd"] = cwd
        line = json.dumps(entry, ensure_ascii=False)
        # 用 bytes 寫，編碼不了的字元退成 \uXXXX 跳脫，不丟例外
        data = (line + "\n").encode("utf-8", errors="backslashreplace")
        with (run_dir / "tool.log").open("ab") as fh:
            fh.write(data)
    except (OSError, ValueError, TypeError):  # UnicodeError 是 ValueError
        pass


def pending_injections(run_dir: Path) -> tuple[list[dict], int]:
    """``inject.jsonl`` 裡還沒送進模型的行，與這次要寫回的游標。

    游標是**行數**（``inject.cursor``），不是刪檔：那份 jsonl 是事後唯一
    說得出「房裡跟它講過什麼」的東西，消費掉就把它丟了的話，一筆做錯事的
    run 事後查不出它到底收到過哪一句。
    """
    path = run_dir / INJECT_FILE_NAME
    if not path.is_file():
        return [], 0
    try:
        lines = [ln for ln in path.read_text(encoding="utf-8").splitlines()
                 if ln.strip()]
    except OSError:
        return [], 0
    try:
        done = int((run_dir / INJECT_CURSOR_NAME)
                   .read_text(encoding="utf-8").strip() or 0)
    except (OSError, ValueError):
        done = 0
    done = max(0, min(done, len(lines)))
    items: list[dict] = []
    for raw in lines[done:]:
        try:
            item = json.loads(raw)
        except json.JSONDecodeError:
            continue
        if isinstance(item, dict):
            items.append(item)
    return items, len(lines)


def injection_text(items: list[dict]) -> str:
    """把轉達的訊息排成一段給模型看的文字。"""
    head = (f"房裡有 {len(items)} 則訊息指名給你（在這次工具呼叫之前送到）。"
            "看完照它說的調整，需要回話就用 `chatroom_post`：")
    body = []
    for it in items:
        line = (f"- #{it.get('seq', '?')} {it.get('from', '？')}："
                f"{it.get('text', '')}")
        mid = it.get("id") or ""
        if mid:
            line += f"（message_id: {mid}）"
        body.append(line)
    out = [head, *body]
    # 人類送來的話先回一個表情表示收到，再處理（agent 送來的不強制）
    if any(it.get("from_kind") == "human" and it.get("id") for it in items):
        out.append(
            "其中來自人類的訊息，請在處理之前先用 `chatroom_react(room_id, "
            "message_id, \"👀\")` 對那則加表情表示收到（message_id 見上），"
            "再開始處理。需要回話時仍要 `chatroom_post`，表情不能取代回覆。")
    return "\n".join(out)


# `cd <路徑> && acli jira workitem|auth ...`：模型照串 `cd` 的話，複合指令比對
# 不到 `Bash(acli jira workitem ...:*)` 的窄規則，會改交 auto mode 分類器而被擋
_CD_ACLI = re.compile(
    r"""^\s*(?:cd|sl|chdir|set-location)\s+(?:/d\s+|-path\s+|-literalpath\s+)?
        (?P<path>"[^"]+"|'[^']+'|[^\s"';&|]+)
        \s*(?:&&|;)\s*
        (?P<acli>acli\s+jira\s+(?:workitem|auth)\b[^\n]*)$""",
    re.IGNORECASE | re.VERBOSE)
# 剩下的部分只要出現這些就不是「單一 acli 指令」：pipe、重導、串接、替換、換行
_COMPOUND_MARKS = re.compile(r"[|&;<>`\n\r]|\$\(")


def _norm_dir(raw: str) -> str:
    text = raw.strip().strip("\"'").replace("\\", "/")
    msys = re.match(r"^/([a-zA-Z])(/|$)", text)  # Git Bash 的 /c/Users/...
    if msys:
        text = f"{msys.group(1)}:/" + text[msys.end():]
    if not text:
        return ""
    # 不用 os.path：它的規則取決於執行平台，而這裡比的永遠是「同一台機器上的
    # 兩個寫法」。有磁碟機代號的是 Windows 路徑（不分大小寫），其餘照字面比
    norm = posixpath.normpath(text)
    return norm.lower() if re.match(r"^[A-Za-z]:", norm) else norm


def strip_cd_before_acli(tool_name: str, command: str,
                         event_cwd: str) -> str | None:
    """``cd <cwd> && acli jira ...`` 回傳只剩 acli 的指令；其他一律回 None。

    只在 cd 的目標正規化後**等於**這次 run 的工作目錄（hook 輸入的 ``cwd``）、
    且剩下的是單一 ``acli jira workitem|auth`` 指令時才改寫：cd 到別處會改變
    相對路徑（``--body-file``）的意義，那種情況不動。
    """
    if tool_name not in ("Bash", "PowerShell") or not event_cwd:
        return None
    match = _CD_ACLI.match(command)
    if not match:
        return None
    acli = match.group("acli").strip()
    if _COMPOUND_MARKS.search(acli):
        return None
    target = _norm_dir(match.group("path"))
    if not target or target != _norm_dir(event_cwd):
        return None
    return acli


BAD_INPUT_MESSAGE = (
    "這是系統限制：守衛讀不到這次工具呼叫的內容（輸入是空的、不是合法的 "
    "UTF-8 或不是合法的 JSON），這一輪不放行。請再試一次同一個動作；"
    "仍然被擋就把進度寫進卡裡並結束，由人類檢查執行器。")
INTERNAL_ERROR_MESSAGE = (
    "這是系統限制：守衛內部錯誤（{kind}），這一輪不放行任何工具呼叫。"
    "請再試一次同一個動作；仍然被擋就把進度寫進卡裡並結束，由人類檢查"
    "執行器。")


class _BadInput(Exception):
    """hook 輸入無法解成一個帶 tool_name 的事件。"""


def _read_event() -> dict:
    """從 stdin 讀事件。**以 UTF-8 解碼**，任何一步不成立都是壞輸入。

    Claude Code 送的是 UTF-8 JSON，而 Windows 上 ``sys.stdin`` 預設是
    cp950＋surrogateescape：輸入含中文或 emoji 時會解出孤立 surrogate，
    後面寫 log 就丟 UnicodeEncodeError。所以直接讀 bytes 自己解。
    """
    try:
        data = sys.stdin.buffer.read()
        text = data.decode("utf-8")
    except (OSError, ValueError) as exc:  # UnicodeDecodeError 是 ValueError
        raise _BadInput(str(exc)) from exc
    if not text.strip():
        raise _BadInput("empty stdin")
    try:
        event = json.loads(text)
    except ValueError as exc:  # JSONDecodeError 是 ValueError
        raise _BadInput(str(exc)) from exc
    if not isinstance(event, dict):
        raise _BadInput("event is not an object")
    if not str(event.get("tool_name") or "").strip():
        # matcher 篩過的呼叫一定帶 tool_name。空的是壞事件——不能讓它走到
        # check_tool（那裡對不認得的工具放行）
        raise _BadInput("missing tool_name")
    return event


def main(argv: list[str] | None = None) -> int:
    """全域 fail-closed：任何未預期的例外都擋下這一輪（exit 2），不放行。"""
    # Claude Code 把 hook 的 stdout／stderr 當 UTF-8 讀，而 Windows 上 Python 的
    # 預設是 CP950：不設這兩行，additionalContext 與交接／收尾的提示到模型手上
    # 全是亂碼（2026-09-18 模擬輪次實測，模型回報「Big5 被當 UTF-8 讀」）。
    # errors 用 backslashreplace：理由裡帶了怪字元也不能因為寫不出去而崩
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="backslashreplace")
        except (AttributeError, OSError, ValueError):
            pass
    try:
        seconds = float(os.environ.get("CHATROOM_HOOK_WATCHDOG_SECONDS", "")
                        or WATCHDOG_SECONDS)
    except ValueError:
        seconds = WATCHDOG_SECONDS
    timer = threading.Timer(seconds, _watchdog)
    timer.daemon = True
    timer.start()
    try:
        _load_guard()
        return _main()
    except _BadInput:
        sys.stderr.write(BAD_INPUT_MESSAGE)
        return 2
    except BaseException as exc:  # noqa: BLE001 - 守門的 hook 只能 fail-closed
        try:
            sys.stderr.write(INTERNAL_ERROR_MESSAGE.format(
                kind=type(exc).__name__))
        except Exception:  # noqa: BLE001
            pass
        return 2
    finally:
        timer.cancel()


def _watchdog() -> None:
    try:
        sys.stderr.write(WATCHDOG_MESSAGE)
        sys.stderr.flush()
    except Exception:  # noqa: BLE001
        pass
    os._exit(2)


def _main() -> int:
    run_dir = _run_dir()
    event = _read_event()
    tool_name = str(event.get("tool_name") or "")
    ev_cwd = str(event.get("cwd") or "")
    raw_input = event.get("tool_input")
    if not isinstance(raw_input, dict):
        if tool_name in GUARDED_TOOLS:
            # 受守衛的工具遇到非物件的 tool_input：守衛無法檢查，不能當成 {}
            raise _BadInput("tool_input is not an object")
        raw_input = {}
    tool_input = raw_input

    if (run_dir / "handoff.flag").exists():
        _append_tool_log(run_dir, tool_name, tool_input, "handoff",
                         cwd=ev_cwd)
        sys.stderr.write(HANDOFF_MESSAGE)
        return 2

    if (run_dir / SOFT_STOP_FLAG_NAME).exists():
        # 收尾請求**排在守衛之前**：這一刻要停的是「再開新工作」，而不是
        # 只擋那些本來就違規的呼叫
        _append_tool_log(run_dir, tool_name, tool_input, "soft_stop",
                         cwd=ev_cwd)
        sys.stderr.write(SOFT_STOP_MESSAGE)
        return 2

    guard_file = run_dir / "guard.json"
    if not guard_file.is_file():
        # 守衛設定不見了就**擋下來**。找不到規則時放行等於整個 §6.4 靜默失效，
        # 而那件事在 log 上與「這次沒有違規」長得一模一樣
        sys.stderr.write(
            "這是系統限制：執行器的守衛設定讀不到，這一輪不放行任何工具呼叫。"
            "請把目前進度寫進卡裡並結束，由人類檢查執行器狀態。")
        return 2
    ctx = GuardContext.from_dict(
        json.loads(guard_file.read_text(encoding="utf-8")))

    # 相對路徑在 shell 裡的基準：事件的 cwd 會隨 Claude 的 `cd` 移動。
    # 只給 `.claude/skills` 例外用，寫入範圍仍用 guard.json 的固定 cwd
    apply_event_cwd(ctx, event.get("cwd"))
    decision = check_tool(tool_name, tool_input, ctx)
    if decision.allowed:
        _append_tool_log(run_dir, tool_name, tool_input, "allow",
                         cwd=ev_cwd)
        # 被擋下來的那條路**不消費**轉達訊息：那次呼叫的回饋是 deny 的理由，
        # 附上去的話模型看到的是一段跟拒絕理由混在一起的話，而它已經被消費了
        # 守衛已過（原指令的每一段都合法）才改寫；改寫只刪掉前面的 cd，
        # 結果是原指令的子集。**不帶 permissionDecision**：只讓既有的窄規則去
        # 比對改寫後的指令，不繞過分類器
        out: dict = {"hookEventName": "PreToolUse"}
        stripped = strip_cd_before_acli(
            tool_name, str(tool_input.get("command") or ""),
            str(event.get("cwd") or ""))
        if (stripped is None
                and tool_name in ("Bash", "PowerShell")):
            # Jira 附件腳本：腳本路徑改成允許根解析後的絕對路徑，
            # `--allowedTools` 的精確前綴規則才比對得到（見 run.jira_attachment_rules）
            stripped = canonical_jira_attach_command(
                str(tool_input.get("command") or ""), ctx)
        if stripped is not None:
            # updatedInput 會整個取代 input，其他欄位（description 等）要帶著
            out["updatedInput"] = {**tool_input, "command": stripped}
        items, cursor = pending_injections(run_dir)
        if items:
            try:
                (run_dir / INJECT_CURSOR_NAME).write_text(
                    str(cursor), encoding="utf-8")
            except OSError:
                # 游標寫不進去就**不送**：送了而沒記下來的話，下一次呼叫會
                # 把同一段話再講一次，而模型分不出那是新的還是舊的
                items = []
            if items:
                out["additionalContext"] = injection_text(items)
        if tool_name in ("Bash", "PowerShell"):
            # stage run 的 commit 缺 `Chatroom-Card` trailer：放行並提醒
            hint = commit_card_hint(str(tool_input.get("command") or ""), ctx)
            if hint:
                out["additionalContext"] = (
                    f"{out['additionalContext']}\n\n{hint}"
                    if out.get("additionalContext") else hint)
        if len(out) > 1:
            sys.stdout.write(json.dumps({"hookSpecificOutput": out},
                                        ensure_ascii=False))
        return 0
    _append_tool_log(run_dir, tool_name, tool_input, decision.rule,
                     cwd=ev_cwd)
    sys.stderr.write(decision.reason)
    return 2


if __name__ == "__main__":  # pragma: no cover - 由 Claude Code 呼叫
    try:
        _code = main()
    except BaseException:  # noqa: BLE001 - 連 main() 自己的保護都破了
        try:
            sys.stderr.write(INTERNAL_ERROR_MESSAGE.format(kind="fatal"))
        except Exception:  # noqa: BLE001
            pass
        _code = 2
    sys.exit(_code)
