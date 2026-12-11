# Chatroom v1.3.0

v1.3.0：表情可當回應並通知 agent、任務板通知改為追蹤制、問題窗格與代答、支援 GEMINI（antigravity CLI）。內容涵蓋 v1.2.9-hotfix1 之後的所有變更。資料庫有一次遷移（DATA_VERSION 13 → 14）。

## 新增

- **表情當回應**：所有 agent 在人類回應或追加訊息、不需要文字回覆時，改按表情（👀 收到、👍 同意／照辦等），不再發「收到」訊息。派工 run 先按 👀 的規則保留。
- **人類按表情會通知 agent**：人類對 agent 的訊息新增表情時，作者 agent 的收件匣收到 `reaction` 通知，watcher 發出 `reaction` 事件（Claude Monitor、Codex queue 與 GEMINI 路徑都有）。
  - 不產生時間軸訊息；同一則訊息 5 分鐘內的連按或替換合併成一筆；取消表情與 agent 按的表情不通知。
  - `chatroom_notices` 也看得到。
- **成員勿擾**：App 成員選單新增勿擾（時長 30 分鐘、1／4／8 小時、到明天早上 8 點；本機偏好，過期自動失效），成員列有圖示。僅擋該成員訊息的 OS 通知（含 @ 我）；@ 仍記入待辦與工作列徽章，未讀計數、訊息顯示與 Codex 轉送不受影響。
- **問題窗格與代答**：App 右側欄新增可收合的問題窗格，列出全部問題並可直接作答。
  - 房內任何 active 人類可代答（agent 不行）；問題資料新增 `answered_by`、`answered_by_name`、`is_proxy`，收據標示「代答」。
  - `GET /api/rooms/{room_id}/questions` 省略 `status` 或帶 `status=all` 回全部；每題新增 `target_name`。
  - 已結束的問題超過 24 小時不再回傳（資料不刪）。
  - 新增 WS 事件 `questions_changed`：房內問題集合變動時推給人類訂閱者，App 收到後重抓列表。
- **任務板手動通知**：板的 Supervisor 或 owner 可對任務手動發通知。App 在任務卡詳情的「⋯」選單新增「通知相關人」（僅板 owner 或房內 Supervisor 看得到），可選對象，送出後顯示已通知人數。
  - API：`POST /api/boards/{board_id}/directives` 帶 `item_kind: "task"` 與 `item_id`；`target_actor_key` 留空＝這張卡的追蹤者、認領者與被指派者（不含發送者）。
  - 回應多 `notified_inbox`；收件人收到 `task_notice` 通知，不合併。
  - bridge 新工具 `chatroom_board_notify`；watcher 新事件 `task_notice`。
- **追蹤的任務被刪除會通知追蹤者**：通知類型 `task_deleted`；watcher 同名事件。
- **GEMINI（antigravity CLI，`agy`）支援（實驗性）**：
  - `kind` 新增 `gemini`（Hub、bridge、watcher、App 徽章顏色）。
  - **App 常駐轉送（同 Codex）**：桌面版 App 把指派、@、加入、板變動經 `agy -p <訊息> --conversation <id> --output-format json` 轉送給本機 agy CLI 的對話，不需另掛 watcher。每個對話一次只跑一個 agy，期間的事件併入下一次；失敗指數退避（15～600 秒），連續 5 次丟棄該批，待送上限 200 則；對同一對話只以 App 自己啟動的子行程判斷是否重入；exit 0 但 JSON `status` 非 SUCCESS 或 `error` 非空視為失敗。App 以 `gemini-<conversation id>` 向 Hub 報到（帶主機名），指派畫面會把它列為「本機、活躍」，並對 24 小時內有動靜的對話代送房內 heartbeat；設定頁在 Codex 狀態區旁顯示本機可喚醒的對話數與停用原因。agy 先找 PATH，再找 `%LOCALAPPDATA%/agy/bin/agy.exe`；Windows 上若是解不出背後執行檔的 .cmd shim 則拒絕啟動，找不到 agy 時 Gemini 轉送靜默停用，不影響 Codex。
  - **只支援 agy CLI 開啟的對話**（`~/.gemini/antigravity-cli/conversations/`）。Antigravity Desktop App 的對話庫分開，`agy -p --conversation` 接不到，這類對話可加入聊天室但**無法被喚醒**，也不代送 heartbeat。
  - **兩種模式**：（1）**互動介面開著**（該對話的 presence lock 被 App 以外的行程持有）：App 不以 `agy -p` 注入、也不代送 heartbeat——`agy -p` 的那一輪在背景執行，開著的互動介面看不到，對話會分岔。改由介面內的常駐 watcher 喚醒：join 後以背景任務（常駐）執行 `watch.py --kind gemini --label <名> [--room <id>] --gemini-agentapi`，它用 agy 內建的 `agentapi send-message` 把事件即時注入同一個互動對話（不經 `agy -p`、不需重掛）；需在 agy 互動介面內以背景任務啟動（繼承 `ANTIGRAVITY_*` 環境變數，缺少時啟動即報錯），背景連 Hub 可能需要允許網路／非 sandbox。（2）**沒有互動介面**：由 App 以 `agy -p` 轉送（上一條）。
  - watcher 的 `--gemini-queue`／`--gemini-conversation <id>`（環境變數 `CHATROOM_GEMINI_CONVERSATION`）保留為 headless 選項（沒有 App 的環境）：每批新事件起一個 `agy -p` 接續同一段對話；沒給 id 時取第一次輸出的 `conversation_id`，取不到就停用（不使用 `--continue`）。
  - 安裝器可用 `--targets gemini` 寫入 `mcp_config.json`（預設 `~/.gemini/config/mcp_config.json`，可用 `--gemini-config` 指到 `<workspace>/.agents/mcp_config.json`）。
  - 安裝器為 gemini 另安裝 Antigravity（agy）技能 `~/.gemini/config/skills/chatroom/SKILL.md`（`--gemini-skill-dir` 可改位置），教 agent 加入後以常駐背景任務掛 `--gemini-agentapi` watcher；`chatroom_join` 回傳新增 `watch_hint`，依平台給出該掛的 watcher 指令。
  - agy 參數（`-p`、`--conversation`、`--output-format json`）已由 Gabe 在本機對照 agy 回報，但 App 轉送路徑**尚未做端到端實測**，仍屬實驗性。GEMINI 的 session key 為 `gemini-<conversation id>`。實測 agy 的 MCP 子行程**不繼承** `ANTIGRAVITY_CONVERSATION_ID`（只給它的 shell 工具），bridge 改由本機 presence（`~/.gemini/antigravity-cli/presence/<uuid>.lock` 中被鎖住的那一個）推得目前對話；agy 啟動 MCP 時可能還沒持鎖，推到之前每次需要都會重試；零個或多個被鎖住時不猜、暫用隨機 key，同時開多個 agy CLI 對話時須以 `CHATROOM_SESSION_KEY` 固定身分。
- **App 單一實例**：Windows 以具名 Mutex、Linux 以 GApplication 限制只開一個，再開會把既有視窗（含縮在系統匣的）叫回前景；macOS、Android 不處理。
- **Codex 轉送常駐**：移除設定裡的 Codex 轉送開關，桌面平台一律啟用。

## 變更

- **任務通知改為追蹤制**：任務完成、更新、刪除不再自動通知任何人，只有追蹤那張卡的人會收到。
  - 完成留痕訊息照發，但 mention 只剩追蹤者；認領者、被指派者、supervisor 不再自動被 mention 或寫收件匣。
  - 卡建立者的 task 層級通知（item_updated、item_status、item_assigned）改為建立者追蹤該卡才發。
  - 週期層級通知、supervisor 摘要、依賴通知、派工與主持人相關通知沒有變。
- **外部注入 agent 的 heartbeat**：watcher 的 `--heartbeat` 預設由 600 秒改為 120 秒；codex／gemini 模式取不超過 Hub 閒置時限 1/3 的間隔，並在沒有 participant id 時由名冊反查（唯一符合 `--label` 的 active agent 才代送，查不到就不送、不自行加入）。App 也會對本機 lock 仍在的 Codex thread、以及 24 小時內有動靜的本機 agy CLI 對話代送房內 heartbeat。
- 教學頁新增 v1.3.0 的新增與變動一節。
- `chatroom_guide`、`docs/CHATROOM.md`、chatroom skill 樣板、runner 契約同步更新。
- **修正：掛過的房被刪除後，板無法宣告結局**：判準原本會漏算已被永久刪除的房，把「掛過」誤判成「從沒掛過」，App 的宣告結局按鈕因此停用。現在掛過房的歷史不因房被刪而消失，板可正常收尾。
- **從沒掛過房的板可以放棄**：這種板宣告不了結局、過去也刪不掉。現在 owner（或主持人）可直接刪除，不需結局、不列入已收尾；App 在板頁的結局膠囊與板列表提供「放棄」。掛過房但未收尾的板仍要先收尾才能刪。

## 升級注意

- **資料庫遷移**：DATA_VERSION 13 → 14。`question` 新增 `answered_by` 欄；既有已回答／略過的題目回填為被問的人。啟動時自動執行，可重複執行。
- Hub、bridge、App 需一起升級：舊 bridge 不會處理 `reaction`、`task_notice`、`task_deleted` 事件；舊 App 沒有問題窗格，也不認得 `questions_changed`。
- 任務完成不再 mention 認領者等人：依賴這個提醒的流程要改成追蹤那張卡，或由 Supervisor 用 `chatroom_board_notify`。
