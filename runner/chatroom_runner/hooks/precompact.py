"""`PreCompact` hook：留一個「這個 run 被壓縮過」的標記。

**擋不住壓縮**（官方文件字面：PreCompact 不能取消）。它唯一的用途是事後判定
——一個被壓過的 run，收工摘要裡對「前面做了什麼」的敘述是二手的，人類讀的
時候需要知道這件事。真正要在壓縮前逼交接的機制是 ``handoff.flag``（§5.3）。
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path


def main(argv: list[str] | None = None) -> int:
    # 不是守門的 hook：任何失敗都維持不阻斷（exit 0），但不能崩
    try:
        run_dir = Path(os.environ.get("CHATROOM_RUNNER_RUN_DIR", "."))
        try:
            # stdin 以 UTF-8 讀 bytes：Windows 預設的 cp950 會把中文解成孤立
            # surrogate，後面寫檔就丟 UnicodeEncodeError
            raw = sys.stdin.buffer.read().decode("utf-8", errors="replace")
        except (OSError, ValueError):
            raw = ""
        try:
            event = json.loads(raw) if raw.strip() else {}
        except ValueError:
            event = {}
        if not isinstance(event, dict):
            event = {}
        line = json.dumps({"trigger": event.get("trigger", "")},
                          ensure_ascii=False) + "\n"
        with (run_dir / "compacted").open("ab") as fh:
            fh.write(line.encode("utf-8", errors="backslashreplace"))
    except Exception:  # noqa: BLE001
        pass
    return 0


if __name__ == "__main__":  # pragma: no cover - 由 Claude Code 呼叫
    sys.exit(main())
