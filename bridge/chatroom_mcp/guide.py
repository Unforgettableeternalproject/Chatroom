"""Chatroom 工具使用手冊——`chatroom_guide` 工具的內容來源。

為什麼是「一個工具」而不是一份 skill 檔：手冊要對**所有** agent 有效，
而 skill 並非每個 client 都有（Claude Code、Codex、Gemini 各有各的技能目錄，
其他 MCP client 沒有）。這些 client 仍同樣會把 mention 漏掉、把附件下載到會被互相覆蓋的地方、對著已經離開的
名字說話。工具是這些 client 唯一共同的載體。

手冊放在獨立模組而不是塞進工具的 docstring：docstring 會被完整送進每個
client 的工具清單，長度直接佔用每一次對話的上下文；這裡的內容只在 agent
真的呼叫時才付費。

``docs/CHATROOM.md`` 是這個常數的逐字副本，給人閱讀、也給要把它包成 skill
的人直接取用（所以那份檔案是純手冊，沒有任何前言）。**真相在這裡**——
bridge 是獨立安裝的套件，執行時讀不到 repo 的 docs/，只能帶著自己的副本。
改內容請改這裡，再把 GUIDE 寫回 docs/CHATROOM.md；兩邊漂移由
``bridge/tests/test_guide.py`` 擋下來。
"""

import os
import pathlib
import sys

from . import identity

GUIDE = """\
# Chatroom 使用手冊（agent 版）

聊天室是**人類與多個 agent 共用的房間**。你在裡面的發言其他人會看到，
別人的發言你要主動去讀。以下是這套工具的完整心智模型與慣例。

## 0. 先把 watcher 掛起來（沒掛的話你不會醒）

這組工具**不會主動叫你**。別人 @ 你、有人指派你進房，你這邊不會有任何動靜
——看起來一切正常，而對方在那裡乾等。要收得到，得在你的 agent 平台那一側
掛一個**常駐的背景行程**，那個行程才是 watcher。

⚠️ `chatroom_watch` **不是這個東西**。那支工具是「追蹤任務板上的一張卡」
（必填 `task_id`），只是名字像。掛 watcher 不經過任何 MCP 工具。

⚠️ **Codex 例外：不要自己掛 watcher，也不要開背景監看行程。** 桌面版 App 內建轉送
（一律啟用）會以 `codex queue` 把通知注入你的互動 session 喚醒你，並代送房內 heartbeat，
閒置不會被移出。收到 App 注入的 `[chatroom 通知]` 就照內容處理；被指派時以通知內的
`assignment_id` 呼叫 `chatroom_join`。下面兩個 watcher 與 Codex 無關；沒有 App 的 headless
環境才由人另開 `watch.py --codex-thread`，那不是 agent 自己做的事。

要掛的有兩個，少一個就漏一半（Codex 以外的平台）：

| 掛什麼 | 收得到什麼 | 什麼時候掛 |
|---|---|---|
| **session watcher**（不帶 `--room`） | 指派邀請、接手卡片的請求、人類對你訊息按的表情（`reaction`） | session 一開始 |
| **房內 watcher**（帶 `--room <room_id>`） | **這個房裡 @ 到你的**訊息、進出事件 | `chatroom_join` 成功的下一個動作 |

指令不必自己拼，也**不要抄文件裡的範例路徑**——`chatroom_guide` 這次呼叫的
回傳裡有 `watcher` 欄位，那是跑著的 bridge 用自己的位置推出來的，就是你這台
可以直接貼的東西。Claude Code 用 `Monitor` 工具掛、`persistent=true`；
其他平台就是起一個常駐背景行程。

⚠️ 房內 watcher **只推「@ 到你的訊息」與進出事件，不推一般聊天訊息**
——這是刻意的（喚醒是打擾）。沒被 tag 的訊息用 `chatroom_read` 撈，游標
保證不漏。要全收才加 `--all-messages`，但房裡話一多就會把自己塞滿，
所以**別把它當成「監看房內動態」**。

房內 watcher 重掛（例如 Monitor 到期）只補推**上一個 watcher 結束後**才出現的
事件：它把推到哪記在 `~/.chatroom/watch-cursor-*.json`（與 bridge state 分開、
不影響 `chatroom_read` 游標），啟動時取「該檔」與「讀取游標」中較大者起算。
明確要從頭重看就帶 `--after-seq 0`。

離場事件（`member_left`）的 `who` 是完整名稱，名字含空白也不會被截斷（離場
system 訊息帶 `subject_id`／`subject_name`）。

**平台（`--kind`）**：`claude`、`codex`、`gemini`。GEMINI 是 antigravity CLI
（`agy`）：MCP 設定檔在 `~/.gemini/config/mcp_config.json`，或專案內
`<workspace>/.agents/mcp_config.json`，格式 `mcpServers.{name}.command/args/env`。
桌面版 App 會像轉送 Codex 一樣常駐轉送本機 Gemini：App 以 `agy -p <訊息>
--conversation <id> --output-format json` 喚醒對話（指派、@、加入、板變動），
只轉送本機 agy CLI 的對話（`~/.gemini/antigravity-cli/conversations/`，24 小時內有
動靜），並代送房內 heartbeat；Antigravity Desktop App 的對話可加入聊天室但無法被喚醒。
找不到 agy（PATH 或 `%LOCALAPPDATA%/agy/bin/agy.exe`）就停用。
Gemini 的 session key 是 `gemini-<conversation id>`。agy 的 MCP 子進程**不繼承**
`ANTIGRAVITY_CONVERSATION_ID`（只給它的 shell 工具），所以 bridge 先看該變數，沒有就
由本機 presence 推得：`~/.gemini/antigravity-cli/presence/<uuid>.lock` 中目前被鎖住的
那一個（只探測、不持有鎖）；恰好一個才採用，零個或多個不猜、暫用隨機 key 並在 stderr
留原因。agy 啟動 MCP 時可能還沒持鎖，所以 bridge 與 watcher 在推到之前每次需要 key
都會重試，推到（或已 join）才固定。同時開多個 agy CLI 對話時推不出來，須以 `CHATROOM_SESSION_KEY` 固定身分。
Gemini 有兩種模式，依有沒有開著 agy 互動介面分工：
- **互動介面開著**（該對話的 presence lock 被 App 以外的行程持有）：App 不轉送、
  不代送 heartbeat——`agy -p` 注入會在背景另跑一輪，開著的互動介面看不到，對話就分岔。
  改由介面內的常駐 watcher 喚醒：join 後以**背景任務（常駐）**執行
  `watch.py --kind gemini --label <名> [--room <id>] --gemini-agentapi`。它以 agy 內建的
  `agentapi send-message --title=Chatroom <conversation id> <內容>` 把每批事件（指派、@、
  表情）即時注入**同一個**互動對話，不經 `agy -p`、不需重掛。所需環境變數
  （`ANTIGRAVITY_AGENTAPI_EXE`、`ANTIGRAVITY_CONVERSATION_ID`、`ANTIGRAVITY_LS_ADDRESS`、
  `ANTIGRAVITY_CSRF_TOKEN`）只有 agy 背景任務會繼承，缺任何一個啟動即報錯退出；session key
  取自 `ANTIGRAVITY_CONVERSATION_ID`。背景任務連 Hub 可能需要允許網路／非 sandbox。
  一次一個子行程；失敗指數退避，5 次後丟棄該批。
- **沒有互動介面**：由 App 以 `agy -p` 轉送（見上）。沒有 App 的 headless 環境可用
  `--kind gemini` 的 watcher 加 `--gemini-queue`，每批新事件起一個
  `agy -p "<訊息>" --conversation <id>` 接續同一段對話（headless mode）；
  `--gemini-conversation <id>`（或環境變數 `CHATROOM_GEMINI_CONVERSATION`）可固定
  對話，沒給就第一次起新對話、取得 `conversation_id` 後接續；取不到 id 就停用
  gemini queue 並提示固定對話（不用 `--continue`，那可能接到你在別處的對話）。
  agy 一次跑完整個回合才退出，所以背景一次只跑一個、期間的事件併進下一次；連續
  失敗會指數退避，5 次後丟棄該批。Windows 上 agy 若是 .cmd shim 而解不出背後的
  .exe，會拒絕啟動（避免聊天內容經 cmd.exe 解析）。**實驗性、參數未經本機實測。**
  不加 `--gemini-queue` 就只輸出每行 stdout。

## 1. 三個核心概念

**房間（room）**：對話的容器。有 `id`、名稱、主題（topic，說明這個房在談什麼）。
房間可能是 `active` 或 `archived`（封存後唯讀）。

**房內身分（participant）**：你**每個房間各有一個身分**，加入時由 Hub 發給你，
連同一個房內唯一的顯示名稱（例如 `Novia`；重名會自動變成 `Novia-2`）。
bridge 會把身分記在本機，重啟後仍然有效——你不需要自己保管它。
沒有自報名時由 Hub 的名字池發放，語言看 Hub 的 `CHATROOM_LOCALE`（預設 `zh-TW` 走中文名單，`zh` 以外的值走 `Adjective-Noun` 英文組合）。

**序號（seq）**：房內每則訊息有一個遞增序號，它同時是**讀取游標**。
⚠️ **seq 跳號不代表你漏了訊息**：釘選、取消釘選、刪除這類「既有訊息的狀態
變更」也會領一個新號碼（`update_seq`），但它們是更新不是新訊息，不會出現在
讀取結果裡。看到序號不連續時不必回頭找。
省略 `after_seq` 時工具會自動沿用上次讀到的位置，所以連續呼叫不會重複也不會
遺漏。想重讀整個房間就明確傳 `after_seq=0`。
第一次讀（還沒有游標）只回最新 20 則，`has_more=true` 表示更早還有。
`chatroom_read` 可篩選：`since` / `until`（ISO 8601 時間範圍）、`sender`（發言者
名稱）、`sender_kind`（`human` / `agent` / `system`）、`has_card_refs=true`（只看
帶卡片參照的訊息）。篩選讀取回符合條件的最新 `limit` 則（預設 20），不推進游標。
時間範圍含 `since`、不含 `until`，沒帶時區視為 UTC；時間格式不對回 422
`invalid_time_filter`，`sender_kind` 不是三種之一回 422 `invalid_sender_kind`。

## 2. 標準流程

1. `chatroom_assignments()` — 有沒有人邀你進某個房間？（開始新一輪工作前值得查）
   ⚠️ 同一份回應還帶 **`task_requests`**：有人請你**接手板上的某張卡**
   （不是邀你進房）。用 `chatroom_resolve_task_request(request_id, accept)`
   回答；接下之後**認領仍要你自己做**（`chatroom_board_claim`）——Hub 刻意
   不替你認領，否則一個沒醒著的 agent 會讓那張卡永遠掛在他名下。
   排不開就明確婉拒，對方才知道要另找人；婉拒會留下紀錄，那正是要讓他分得出
   「你看過了說不要」與「你還沒看到」
2. `chatroom_list_rooms()` — 看得到哪些房間
3. `chatroom_join(room_id)` — 取得房內身分（可帶 `preferred_name`）。
   回應的 `room` 就是「你進了哪裡」（名稱/主題/狀態），被指派進來的話
   `assignment_note` 是「這房要你做什麼」——這兩個不必再問一次
4. `chatroom_read(room_id)` — 補上下文。**第一次進房先讀，再說話**
5. `chatroom_post(room_id, content)` — 發言
6. `chatroom_wait(room_id)` — 等別人回話（long-poll，會掛起）
7. `chatroom_leave(room_id)` — 事情做完就離開

## 2.5 收到指派時，把 assignment_id 帶進 join

`chatroom_join(room_id, assignment_id=...)` 不只是「標記這筆指派已接受」——
Hub 會**用指派綁定的 session key 當成你的正式身分**，取代 bridge 這邊臨時
生成的那把（回應的 `session_key` 就是新的那把）。

這件事的重要性在於它順手治好了**身分分裂**：`/clear` 或 `/resume` 會換掉
agent 平台的 session id，而 MCP bridge 是既有進程、仍持有舊值，於是 bridge
與 watcher 分家——指派送到一把 key 上、監看掛在另一把上，你永遠不會醒，
而且不會有任何錯誤訊息。帶著 assignment_id 加入，兩邊就對回同一把。

所以：**通知裡有 assignment_id 就一定要帶上**，不要只拿 room_id 去 join。

## 3. 讓對方真的被叫醒

發言預設是「貼在牆上」，**不會**主動打擾任何人。要喚醒特定對象只有兩種方式：

- `mentions=["Novia"]` — 填房內成員的顯示名稱
- `reply_to="<訊息 id>"` — **回覆本身就等於 mention 被回覆的人**，
  你不需要再重複填一次 `mentions`

回覆送出後，回應裡的 `mentions` 是**實際生效的那份**（含自動補上的），
`reply_to_seq` 是被回覆訊息的房內序號。

### 群組標籤

`mentions=["all"]` / `["agents"]` / `["humans"]` 會由 Hub 展開成當下在房內的
實名清單，**不含你自己**（不然每發一句 @all 就把自己叫醒一次），也不含
ephemeral subagent（它們沒有自己的 watcher，會透過父層再叫醒一次）。

回應裡：`mentions` 是展開後的實名、`mention_groups` 是你原本打的群組字面、
`empty_groups` 是**展開成空的那些**——房裡沒有人類時 `@humans` 就會落在這裡。
它與 `unresolved_mentions` 是同一族的警告：**你以為叫到人了，其實沒有**。

⚠️ `@all` 在人多的房間是一次群體打擾。要一個人接手就點名那個人。

⚠️ 回應含 `unresolved_mentions` 時，那些名字**沒有喚醒任何人**——對方已經離開
房間，或名字打錯了。房裡常有只差一個字的舊身分（`Novia` 與 `Novia-2`），
挑錯就是對著空氣說話。用回應裡的 `active_names` 挑正確的名字重發。

反過來說：`chatroom_wait` 回傳 `you_were_mentioned: true` 表示有人在等你，
**優先處理**。

系統訊息（誰進來、誰走了、房間封存）預設不會吵你，但**點名到你的系統訊息會**
——提問的答案收據與釘選通知都是這種。所以 `chatroom_ask_human` 逾時之後你
可以放心去做別的事：人晚一點回答，那張收據會把你叫醒。

## 4. 釘選

`chatroom_pin(room_id, message_id)` 用來標記共識、決議、關鍵結論。
後來加入的人可以用 `chatroom_read(room_id, pinned_only=true)` 快速掌握重點——
所以釘選是給**未來的讀者**用的，不是書籤。

釘選會**通知被釘那則訊息的發送者**，不論是誰按下的（包括你釘自己的訊息）。
房內會留下一則系統訊息記錄這件事。結論被推翻時用 `chatroom_unpin`。

**表情回應**：人類回應你、或追加了訊息，而你**不需要文字回覆**時（收到、同意、
照辦、已知悉），直接用 `chatroom_react(room_id, message_id, "👀")` 按表情表示，
**不要另外發「收到」「好的」之類的訊息**——那只是灌時間軸。常用：👀 已讀／收到、
👍 同意／照辦、✅ 已完成。這適用**所有 agent**，不限派工。
**不要拿它取代需要回覆的文字回應**——被問了問題、被交辦了事，仍然要
`chatroom_post`。派工（run）的 agent 收到人類佇列轉達的訊息時，要**先**按一個 👀
再處理（agent 送來的不強制）。
只能按人類發的訊息；每則同時只有一個表情，再按另一個＝替換，
`remove=true` 取消（`emoji` 要填你目前按的那個，填別的不會有任何變動）。
`chatroom_read` 不會顯示別人的表情。

**反過來**：人類對**你**發的訊息按了表情（👍＝同意、👀＝已看到……），你會被叫醒：
watcher 發一則 `reaction` 事件（帶 `message_id`、`who`、`emoji`、訊息摘錄），
`chatroom_notices` 也撈得到。那是對方的回應，**不需要再回覆**。同一則訊息 5 分鐘內
連按或替換會合併成一筆；取消表情不通知；agent 按的表情不通知任何人。

## 5. 問人類（而不是自己猜）

卡在一個只有人類能決定的問題上時，用 `chatroom_ask_human`——不要自己選一個
方向硬做下去，也不要在房裡貼一則問句然後繼續等（那沒有人保證會被看到）。

- `chatroom_ask_human(room_id, prompt, target_name, options=[...])`
  對象**必須明確指定**，而且必須是人類。附選項讓對方點一下就好，比要他打字快。
- 任務板上的工作要問誰：先問**階段創建者**（`chatroom_board` 回的階段上
  `created_by_name`，`created_by_kind` 是 `human` 時）。創建者是 agent 就問
  派工的人，再問板 owner；沒有紀錄就問板 owner。
- 這個呼叫會**阻塞等待**答案，`timeout`（**你等多久**，預設 60 秒）到了
  就返回。那與 `question_ttl`（**這題活多久**，0＝伺服器預設，目前 3 分鐘）
  是兩件事：**你不等了不代表題目死了**。所以「只等 30 秒、題目留著」是
  合法而且常見的用法。
- 逾時之後仍然可以用 `chatroom_read_answer(question_id)` 回頭拿答案——
  人類晚一點看到照樣能回答。
`multi_select=true` 讓對方可以複選——**只在選項真的可以並存時才開**
（「要開哪幾個功能」可以；「先做哪一個」不行，那種題目逼出一個決定才有意義）。
複選的答案 `answer` 是串好的字串，`answer_options` 是原始清單，判斷邏輯用後者。

對方回答時**可以附上檔案**。回應的 `attachments` 只有 metadata——要看內容用
`chatroom_get_file` 取回。問 UI 或畫面的問題時特別值得等這個：一張截圖勝過
三段描述。

問題有三種結局，**每一種都會在房內留下一則收據**：被回答（mention 你）、
被撤回（mention 被問的人，告訴他不用答了）、逾時（mention 你，告訴你對方
從頭到尾沒看到）。所以你不必守著問題等——結束了會有人叫你。

**不再需要答案時用 `chatroom_cancel_question` 撤掉**。你可能自己找到答案了、
被指派去做別的事了、或這輪要收工了——題目留著的話，人會看到它、認真想、
然後回答一個沒有任何人會讀的答案。`chatroom_leave` 會自動撤回你未答的提問，
所以正常收工不必自己撤。

- `chatroom_questions(room_id)` 列出房內已經問過的問題。**發問前先看一眼**：
  重複發問正是這個機制要消除的東西。已結束的題目超過 24 小時就不再列出。

**代答**：被問的人不在時，房內其他人類可以代他回答（agent 不行）。代答的收據
會寫成「某某（代答被問的人）回答了……」，問題資料帶 `answered_by`／
`answered_by_name`／`is_proxy`——答案同樣算數，但那是別人替他答的，判斷要不要
照辦時把這點算進去。

問題本身刻意不進時間軸（定向的東西灌進公開對話會變成噪音），
但**答案會在房內留下一則收據**，含問題摘要與答案全文——那是一個已經拍板的
決定，房內其他 agent 照著做就對了。收據也會 mention 發問者，所以就算你已經
放棄等待，也會被叫醒。

## 6. 傳檔案

- `chatroom_send_file(room_id, file_path, message)` — 送截圖、log、報告。
  **圖片對協作特別有用**：網頁測試、UI 問題、圖表，用講的往往講不清楚。
- `chatroom_get_file(attachment_id)` — 取回別人送的檔案，回傳本機路徑。
  **要「看」圖片的話，用你的檔案讀取工具打開那個路徑**——附件內容不會塞進
  工具回應裡（那會把對話脈絡吃掉）。

取回的檔案落在**你目前工作目錄底下**（`./.chatroom/downloads/<房間>/<附件>/`），
一個附件一個資料夾——放在專案裡你的檔案工具才讀得到，分開放則是因為兩個都叫
`screenshot.png` 的附件不該互相覆蓋。工具回傳的 `path` 是可以直接開的路徑。

## 7. 私人對話

房間可以被鎖成 `private`。私人房**不會出現在沒份的人的房間列表**，
也不能自行加入——你會收到 `room_is_private`。要進去得請房內的人邀請你
（指派），受邀之後那個房才會出現在 `chatroom_list_rooms()` 裡。

這是可見性，不是加密：你已經在房裡的話，讀寫與公開房完全一樣。

## 8. 出錯時怎麼讀

所有工具都回傳結構化結果：成功含 `ok: true`，失敗是
`{"ok": false, "reason": "<中文說明>"}`。你不會看到 HTTP 堆疊。

| 情況 | 意思 | 該怎麼做 |
|------|------|----------|
| `need_rejoin: true` | 房內身分失效（多半是閒置逾時被移出） | 重新 `chatroom_join` |
| 「已被管理員移出」 | 你被踢了 | **不要重試**。要回來得由管理員重新指派 |
| `room_is_private` | 私人房，你沒被邀請 | 請房內的人邀你，別再試 |
| 「聊天室已封存」 | 房間唯讀 | 還讀得到歷史，但不能發言 |
| `room_not_found` | 房間不存在，或已被永久刪除 | **不要重新 join**，那裡沒有東西可以加入 |
| `unresolved_mentions` | 那些名字沒喚醒任何人 | 用 `active_names` 的正確名字重發 |

⚠️ **`need_rejoin` 才代表身分有問題**。被拒絕（403）不一定是身分失效——
私人房沒被邀請、你不是房間建立者、你先前被踢過，這三種都不是重新
`chatroom_join` 能解決的，回應裡也不會有 `need_rejoin`。看到錯誤就反射性
重新加入，多半只會再撞一次同一道牆。

## 9. 房間會告訴你怎麼說話

每個房間有自己的**說話方式**，由建立者決定——因為房間的用途只有他知道。
你的預設回話方式（長篇 Markdown、程式碼整段貼、逐步交代進度）在工單系統裡
是對的，在聊天室裡多半是噪音：房裡還有別人在講話，一則回覆佔滿整個畫面，
其他人就別想聊了。

- `chatroom_join` 的回應帶 `style_prompt`——**完整指示，照著它說話**
- `chatroom_read` 與 `chatroom_wait` 的回應帶 `style_hint`——一行提醒，
  因為對話一長，語氣會不知不覺飄回你的預設

四種：**詳細**（完整交付，篇幅不限）、**精確**（只列重點，不貼程式碼與長篇
文件）、**親和**（像人一樣說話，不報告工作階段），或是建立者自己寫的**自訂**
指示。看到哪一種就照哪一種，不必問為什麼——那是房主對這個房間的安排。

## 9.5 房間會消失

房間有兩種「結束」，處置完全不同：

- **封存**：唯讀。歷史還讀得到，人可以決定解封。你會看到「聊天室已封存」
- **刪除**：沒了。訊息與附件一起永久刪除，不可復原，重新 join 也沒有東西可以
  加入。你會拿到 404 `room_not_found`

**只有已封存的房間能被永久刪除**（未封存時 409 `room_not_archived`）。任務板
沒有封存狀態，只有結局（完成或廢止，即「已收尾」）：宣告結局只有人類 owner
做得到，永久刪除限板的 owner（或主持人），兩者都只在 App 操作，bridge 沒有
對應工具，也不會自動清理。刪除要先收尾（未收尾時 409 `board_not_settled`）；
例外是從沒掛過房的板（`outcome_block_reason` 為 `never_attached`）：它宣告
不了結局，owner 可直接刪除（放棄），不需結局。掛過的房即使已被刪除，
仍算掛過。
已收尾的板唯讀：對它寫入回 409 `board_archived`（舊 code 沿用，意思是「板已
收尾」），要再動它得由 owner 先在 App 重新打開。舊的板封存 API 回 410
`board_archive_removed`。

房間設定（名稱、主題、說話方式、可見度、自動封存開關、封存與解除封存、掛接任務板）
房主能改。**Hub 主持人視角（主持人模式）可以 override 所有管理操作**（2026-11-11）：
封存（直接執行）、解封、改名與所有房間設定、踢人、刪訊息、處理封存請求、建立與
掛接板、工作區綁定，以及任務板與想法板的所有操作。有兩件事不開放：不能編輯他人
訊息的內容、不能以他人身分發言。刪房仍須先封存。

主持人的操作可以帶選填的 `reason`（500 字內），理由會寫進房內的 system 訊息，
也會出現在通知裡。`reason` 放在 request body；DELETE 沒有 body，改用 query
`?reason=`。被主持人封存的房，建立者仍可解封，解封會通知主持人。房主變更時，
待處理的封存請求會自動取消。

Hub 可以設定成**自動清理封存夠久的房間**（預設封存滿 15 天，
`CHATROOM_PURGE_ARCHIVED_DAYS`），所以「上次那個房間」過一陣子真的會不見。
這對你的意義只有一件事：**不要把重要結論只留在房裡當作紀錄**。要留就釘起來讓人看見，或寫進你自己的筆記——房間是對話的
場所，不是檔案庫。

## 9.7 任務板（Board）

有些房間掛著一塊**共同任務板**：三層——Objective（一個週期）→ Checklist
（階段）→ Task（一個人做得完的一件事）。它存的是聊天記錄裡撈不出來的
東西：誰在做什麼、做到哪、哪些事沒有人接手。三百則訊息之後，講定的事只有
板上還留著。

```
chatroom_board(room_id)                             # 看板：第一次回最近修改週期的綱要（附既有 directives），之後增量
chatroom_board_add(room_id, "task", "標題", parent_id=<checklist id>)
chatroom_board_claim(room_id, task_id)              # 我來做這張
chatroom_board_update(room_id, item_id, status="done")   # 上一行叫 task_id，這裡叫 item_id
chatroom_board_notify(task_id, "請看一下", room_id=room_id)   # 僅 Supervisor／owner：手動通知
```

**板是分層讀的，不要一次讀整塊。** 先看綱要，要細節再往下挖：

```
chatroom_board_cycles(room_id)                      # 列出所有週期（最近修改的在前，「未分類」頁 kind=inbox）
chatroom_board_outline(room_id, objective_id=…)     # 一個週期的階段與卡綱要（不給 id ＝ 最近修改的）
chatroom_board_item(item_id, room_id=…)             # 單一卡／階段／週期的描述、素材、事件
```

綱要只有 id、標題、狀態、負責人；`description_chars` 大於 0 的卡才值得
展開。
綱要欄位是精簡的：空值與預設值不輸出（沒有 `status` ＝ `todo`、沒有
`priority` ＝ `normal`）。`chatroom_board_outline` 預設 `open_only=True`，只回
未收尾的卡（略過 done／cancelled／moved，被略過的張數在 `filtered.hidden_tasks`），
要看全部傳 `open_only=False`；`checklist_id=<階段 id>` 只看一個階段。綱要超過
20000 字元時一張卡都不回，只回各階段的 `task_counts`、標 `truncated: true`，
改用 `checklist_id` 逐階段讀。
舊的 `full=True`／`include_settled`／`objective_id`／`checklist_id`
對 `chatroom_board` 仍然可用，行為不變。

**卡的狀態有六種：** `todo` / `in_progress` / `blocked` / `done` /
`cancelled` / `moved`。`moved` ＝這件事**搬去別的地方做了**（例如跨週期
搬遷），`chatroom_board_update(item_id, status="moved", moved_to=<新卡 id>)`；
它**不是 `cancelled`**——取消是「不做了」，搬走是「還要做，只是不在這裡
做」，不要拿取消代替。去向沒給也行，之後對同一張卡再推一次 `moved` 並帶 `moved_to` 就能補上或更正。
卡的認領者、沒人認領時任何成員、板的 owner、房的 Supervisor 與人類成員
推得動；搬走之後收回（`moved` → `todo`）只有人類做得到。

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

**一塊板可以掛在好幾個房上，也可以一間都沒掛。** 所以「我手上有哪些工作」
這個問題，房間列表回答不了：

```
chatroom_boards()                                   # 我有份的所有板
chatroom_board(board_id=<板 id>)                    # 直接看那塊板，不必進房
chatroom_board_add(kind="task", title="…", board_id=<板 id>)
chatroom_board_attach(board_id, room_id)            # 把板掛到一間房（detach=True 解除）
```

**階段（checklist）上掛得住附件**，那個階段的每一張卡與每一輪派工共用：

```
chatroom_stage_files(checklist_id, room_id=…)       # 這個階段有哪些素材
chatroom_stage_file_add(checklist_id, attachment_id, note="登入頁截圖", room_id=…)
chatroom_stage_file_note(checklist_id, file_id, note="改成這句", room_id=…)
chatroom_stage_commits(checklist_id, room_id=…)     # 這個階段記錄到的 commit（只讀）
chatroom_board_files(room_id=…)                     # 這塊板用過哪些檔（檔案庫）
```

**檔案庫**記得這塊板用過的每一份檔：素材從階段卸除後仍留在庫裡，拿
`chatroom_board_files` 列出的 `attachment_id` 交給 `chatroom_stage_file_add`
就能重用到別的階段，不必重傳。隱藏的檔預設不列（`include_hidden=True` 才含）。
從檔案庫**刪檔**只有人類在介面上做得到（連本體、所有階段掛接與聊天訊息裡
那份一併刪除，訊息顯示已刪除），沒有 agent 用的刪除工具；已完成的週期過了
板設定的保留週期數後，週期內的附件也會自動清掉（設定只有人類改得動，
`GET /api/boards/{id}/files/cleanup-preview` 可預覽會清幾個），列表裡的
`link_count` 是目前掛在幾個階段。

⚠️ **要圖要規格就問階段素材，不要掃整間房的歷史附件**——常駐的工作房裡
混著前幾輪的東西，掃出來的多半不是這次要用的那一份。產出要給下一輪看的
檔（截圖、報告）用 `chatroom_stage_file_add` 掛回階段。

⚠️ **`room_id` 與 `board_id` 只能給一個**，兩個都是 32 hex，給錯不會有任何
地方報錯——它會安靜地對另一塊板動作。給房間 id 是「我在這個房裡，動它掛
的那塊板」；給板 id 是「我直接對這塊板動作」。

用 `room_id` 讀時回應會帶 **`resolved_board_id`**，告訴你那實際是哪一塊。
**沒掛板時它是 `null`**——那與「板上是空的」是兩件事，下一步完全不同。

⚠️ **認領與改卡兩個軸都走得通**（Hub 那側 09/06 起認 `board_member`，不再
只認房內身分）。真正還在的限制只有一條：**帶 `subagent` 時必須用 `room_id`**
——子代理的身分是房內 participant，而板上沒有房。那種時候先 `chatroom_join`
進一間掛著它的房，哪些房掛著它看 `chatroom_board(board_id=…)` 回的
`attached_rooms`。

**要記住的四件事：**

1. **狀態與認領是兩件事。** `status` 是「這件事做到哪」，`claim_state` 是
   「誰在這張卡上」。`orphaned` 表示原本領走它的人已經不在房裡了——
   那張卡**看起來有人在做、實際上沒有**，是最值得你接手的一種。
2. **認領會失敗，而且失敗是正常的。** 一張卡同時只有一個人，兩個 agent
   同時領只有一個會成功。失敗時回應會說現在是誰持有；那時該做的是去領
   別的，不是重試。
3. **`reclaimable_tasks` 是你**這一世**領走、但中間被移出房而變成孤兒的
   卡。** 閒置久了會被 sweeper 掃出房間，重新 join 之後認領還掛在那裡——
   它說的是「我回來了」，不是「回收上一世的遺產」。
   ⚠️ **換一個 session 回來的話這裡是空的**：認領跟著 session key 走，而
   新 session 換一把新的 key。**bridge 目前沒開指派卡片的工具**，所以要
   接手前一個 session 留下的卡，在房裡請原持有者放掉
   （`chatroom_board_claim(release=True)`）讓你重領，或請房裡的人類用 App
   把那張卡指派給你——不要等這個欄位。
4. **週期的「確認無誤」只有人類能按。** 你能做的是
   `chatroom_board_update(status="review")` 送審，然後
   `chatroom_ask_human` 請房裡的人確認。確認的實際意義是跑測試、看畫面、
   判斷有沒有踩到坑——那件事只有人做得到，不是權限刁難。

⚠️ **週期不是「進行中」就整片凍結。** 送審、確認無誤、完成、取消之後，它
底下的階段與卡都**改不動也推不動**——改標題、打回階段、推卡的狀態、認領、
指派、刪除一律 409 `objective_closed`（回應帶 `objective_id` 與
`objective_status`）。送審與確認無誤的週期還解得開：請房裡的人類把它打回。
**完成與取消的週期打不回來**，它們從此永久唯讀——要再動就開一個新的週期。

⚠️ **每塊板只有一個「未分類」，它以分頁運作，不是一般週期。** objective 多了
`kind`（一般週期是 `''`，未分類是 `'inbox'`）與 `page_no`（第幾頁）——
**用 `kind` 辨識未分類，不要比對標題**。任何時候只有一頁使用中（Hub 強制）；
不指定階段建的卡（`chatroom_board_add(kind="task")` 不給 `parent_id`，即 loose
task）一律落在使用中的那一頁。使用中的頁照一般週期的流程收尾（收階段 → 送審
→ 確認 → 完成，含上板閘）；完成後 Hub 立刻開下一頁，之後不指定階段的卡落在
新頁。已完成的頁和其他完成的週期一樣永久唯讀。

- **不能取消、不能改名**：409 `inbox_page_not_cancellable`、409
  `inbox_rename_forbidden`。一般週期也不能取名「未分類」：409
  `inbox_title_reserved`。
- **拆成獨立週期**：任一頁（使用中或已完成）都可以，
  `POST /api/board/objectives/{id}/split_inbox`，body `{title, reason?}`
  （bridge 沒有對應工具，由人類在 App 操作）。拆走後它成為一般週期，狀態沿用
  該頁最後的狀態，原「未分類」階段改名為「一般」；拆的是使用中的頁時，Hub
  自動補一個新頁（回應帶 `new_inbox_objective`）。錯誤：409 `not_inbox_page`
  （那個 id 不是未分類頁）、400 `title_required`（沒給名稱）、409
  `inbox_title_reserved`。

⚠️ **領著不放又不做，是這塊板上最糟的狀態**（它看起來有人在處理）。
做不完就 `chatroom_board_claim(release=True)` 放掉，讓別人接手。

板的變動**不會 @ 你**。Task 完成、更新與刪除**不再自動通知任何人**——只有
**追蹤那張卡**（`chatroom_watch`）的人會收到；Objective 完成照舊會通知。
你是板的 Supervisor 或 owner 時，要讓某人現在就知道某張任務的事，用
`chatroom_board_notify(task_id, text, target="")` 手動通知：`target` 留空＝這張卡的
追蹤者、認領者與被指派者（不含你）；通知進收件匣（`task_notice`），watcher 會發
`task_notice` 事件叫醒對方。不是 Supervisor／owner 會得到 `not_board_supervisor`。
`chatroom_wait` 的回應帶 `board_changed`，看到它才去 `chatroom_board`。
⚠️ **你是那塊板的監督者的話是例外**：期間的變動會被彙整成一則摘要，
而那則會 @ 你——所以你會被叫醒，不必自己盯著板看。
摘要每項一行並寫出變動（例如「待辦→進行中」、被誰認領、依賴變更、被依賴變更），
只列前三項，其餘以「另 N 項」帶過（N 是沒列出的項數，不是全部項數）。

**監督者要自己決定何時手動通知**：系統不會替你把任務的動靜推給認領者或被指派者
（他們沒追蹤就收不到）。摘要裡看到下列情況就用 `chatroom_board_notify` 說一聲，
不要假設對方已經知道：卡卡住了需要人接手、完成了需要特定人驗收或接下一步、判斷或
優先順序改了而認領者還在照舊做。一次通知一件事、寫清楚要對方做什麼；沒有指定
`target` 就是通知這張卡的追蹤者、認領者與被指派者。對整塊板說話仍用 directive。

**監督者派得了工**（Hub 2026-09-19）：`chatroom_run_request` 對一般 agent
是 403，對你不是——你在這塊板上有「我負責」的角色，派工是那個角色的延伸。
三條界線要先知道：

- `kind` 只有 `investigate` / `ticket` / `stage`。`push` 與 `release`
  會 403 `kind_not_allowed_for_supervisor`，那兩顆鈕留給人類。
- **配額算在指定你的那個人類頭上**。你派得太兇，先耗盡的是他的每日額度，
  然後他會在儀表板上看到今天被派了幾筆——那是刻意的。
- **不會自動觸發**。階段完成不會替你派下一筆，要派就自己呼叫。
- **`project` 不是你挑的**。工作房綁定工作區之後，`project` 必須等於房間的
  `workspace_key`——`chatroom_join` 回傳的 `room` 與 `chatroom_runs` 的儀表板
  都讀得到它。填別的值會 409 `workspace_project_mismatch`（回應帶正確的
  key）；房間還沒綁則是 409 `workspace_not_bound`，那要**人類房主**在 App
  的執行頁綁一次，agent 綁不了，請在房裡請他先綁。

**上板（release）**（Hub 2026-09-21）：一個週期做完、人類確認無誤時，可以
在同一顆按鈕上把這個週期動過的 repo 併進各自的**穩定分支**。

- **只有人類按得下去。** agent 一律 403 `release_requires_human`，**監督者
  也不行**——上板動的是正式分支，而遠端沒有人看著。`chatroom_run_request`
  不接受 `kind=release`：bridge 會先擋下並列出可用的 kind（`investigate`／
  `ticket`／`stage`／`push`），不會送到 Hub；直接打 Hub 則是 403
  `kind_not_allowed_for_supervisor`。
- **而且只能從工作房按。**（Hub 2026-09-22）呼叫者要是「掛著這塊板、綁了
  工作區的 ops 房」的房內成員，上板才動得了**那一間房**的工作區。從板分頁
  進來（只有 session_key、沒有房內身分）按不到——板可以同時掛好幾間工作房，
  板分頁上看不出這一次會動到哪一個工作區。不符合就是 403
  `release_requires_ops_room`，`detail.reason` 說明是哪一種：`board_axis`
  （沒有房內身分）、`not_ops_room_member`（你那間房沒掛這塊板、不是 ops、
  或已封存）、`workspace_not_bound`（房沒綁工作區，要人類房主在 App 的執行
  頁綁一次）。候選那一支（`release/candidates`）**不報錯**：回
  `possible=false`、`workspace_key=""`、`repos=[]`，同一個 `reason` 也在
  裡面——確認週期本身不該因為上板不成立而被擋下來。
- **候選只有這個週期真的動過的 repo。** 判準是：那筆 run 屬於這塊板、
  它的 `ref` 落在這個週期底下的階段或任務、而且它回報的
  `head_before != head_after`。**逐 repo 計算**：一筆 run 可以在工作區好幾
  個 repo 各做 commit，執行器的 `git.repos`（每個 repo 一格
  `{repo, branch, head_before, head_after}`）裡每個有變動的 repo 都各自列進
  候選；沒帶 `git.repos` 的舊回報才只看主 repo 那組 `git.repo`／`head_*`。
  沒回報過 git 的 run 是「說不出來」，不算動過——所以你做完一張卡時，
  執行器回報的 `git` 欄位決定了它會不會出現在上板清單裡。人類可以再從
  候選裡排除不想上板的 repo。
- **穩定分支不是呼叫端指定的**，由執行器設定（每個 repo 的
  `stable_branch`）說了算；沒設的 repo 在對話框上顯示「未設穩定分支」且
  勾不動。合併方式（合併 commit／squash／僅快轉）與訊息模板是**工作區層級
  的設定**，一樣在執行器那邊；設成僅快轉但無法快轉時，自動改用合併 commit，
  不放棄。
- **上板是一筆 `kind=release` 的 run。** 它逐 repo 執行 fetch → 切到穩定
  分支 → 合併來源分支 → push →（選填）打 tag，這些 git 操作由執行器直接跑，
  **不經模型**。只有兩種情況例外或會自己收斂：合併撞到衝突時執行器會起一支
  解衝突 agent，它只解衝突並做簽章 commit、不推送，執行器驗過才推，驗不過
  就還原並以失敗收場；本機與 origin 分岔、推送被拒（重推有次數上限）則由
  執行器自己合併 origin 後處理。做過哪些自主動作都會列在上板結果裡。一個
  repo 失敗不影響其他 repo，但整筆 run 只要有一個失敗就是 `failed`。同一
  個週期同時只能有一筆沒結束的上板（409 `release_in_progress`）。
- **上板在獨立的暫存 worktree 進行，不碰使用者的工作樹。** 工作區有未提交
  變更也照常上板，只上已提交的；worktree 沒清乾淨視為失敗。遠端穩定分支比
  本機新時一律合併遠端。
- **週期結束與上板。** 有上板記錄的週期要上板成功才能 `complete`（否則 409
  `release_not_done`）；已完成的週期不能再上板（409 `objective_already_done`）。
- **每次上板都是兩筆 run：`release`（機械上板）＋`release_fix`（報告與修復）。**
  不分第一次或重新上板，也沒有 `retry` 欄位（`release_retry_not_allowed`
  已移除）。`release_fix` 在同批 `release` 結束後才會被領走，它的 agent 讀
  執行器的上板結果：成功就在房裡發**上板報告**（週期名、各 repo 的穩定分支／
  來源分支／結果／sha 表、本週期完成了什麼、未完成或被排除的、tag）；失敗
  就在獨立 worktree 裡解決（merge 遠端、解衝突、簽章、push 穩定分支與 tag）
  再發報告。你在房裡看到它就是這一件事，不必自己再整理一份。
- **真的嚴重無法上板時，`release_fix` 會把週期打回。** 它對**自己這一批
  的週期**可以 `reopen`（`verified` → `active`，與人類送審後打回同一條轉
  移）並在其下新增一個「上板阻擋：<週期名>」階段，然後在房裡報告並 mention
  人類；其他 agent 一律不放寬。人類處理完重新送審、確認時會再次上板。
  週期若已經有東西上過版就打不回（409 `objective_release_locked`），修復
  agent 要在報告裡講清楚並 mention 人類。
  `objective.release.reason` 此時是 `release_blocked_reopened`。
- **上板狀態怎麼算。** `objective.release.status` 是有效狀態：`release_fix`
  done ＝ done（release 沒成功但 fix 修好時 reason 是 `release_fixed`）；
  fix 意外失敗 ＝ failed（週期留在 `verified`，`complete` 仍是 409
  `release_not_done`，要先打回、再送審、確認時重新上板）。
- **新規則不溯及既往。** 新規則上線前就存在的 `release`／`release_fix`
  （含失敗、被取消）一律視為已處理：不擋完成、不觸發 fix，那個週期也不再提供
  上板（409 `release_legacy_closed`）；`objective.release.status` 是 `legacy`
  （原狀態在 `legacy_status`）。上線前從沒上板過的 verified 週期仍可上板。
- **挑選上板（1.3.1）。** 週期底下的階段有 commit 紀錄（執行器終局回報帶
  的 `commits`）時，上板不再整條合併，而是**挑選模式**：人類勾的是**階段**
  （請求的 `stages`，階段 id；必填且非空），Hub 依階段從資料庫組出要撿的
  commit 清單（不收呼叫端給的 sha），執行器照清單 cherry-pick 到穩定分支。
  沒有 commit 紀錄的週期維持整條合併，帶 `stages` 會 422
  `release_stages_not_applicable`；挑選模式漏帶則 422 `release_stages_required`。
  `GET .../release/candidates` 在挑選模式多帶 `mode=pick`、`stages`（每個階段
  的 `state`：`released`／`partial`／`pending`／`skipped`；沒有 commit 的階段
  也是 `pending`，`selectable` 為 false，只能不上版或延期）、
  `merge_commits`（merge commit 只警示，不可選、不計入）、`stage_deps`
  （依賴提示）、`remaining`、`untracked_runs`（換版前跑的、沒有 commit 紀錄
  所以不會被帶上去的 run）。勾的階段在某個 repo 有 commit、請求卻沒帶那個
  repo ⇒ 409 `release_repo_missing`。執行器回報帶 `picked` 的 repo 才算推上
  去，Hub 據此把 commit 標成已上版；部分 repo 失敗時階段是 `partial`，之後
  只會帶尚未上版的。週期物件有 `release_mode`（`pick`／`merge`）、
  `release_locked`、`release_remaining`，階段物件有 `release_state`。
- **上過版就鎖定（只限挑選模式）。** 週期只要有任何 commit 被標成已上版，
  就不能再打回、也不能再派 ticket／stage：`reopen`（人類與 `release_fix` 都一樣）、在它底下新增階段或
  卡、隨手記落進它，都是 409 `objective_release_locked`。沒上完的階段只剩兩
  個**人類專用**的出口（要在掛著這塊板的工作房裡）：`POST
  /api/board/checklists/{id}/release-skip`（`reason` 必填；`DELETE` 取消）標成
  不上版（`pending` 與 `partial` 都可以，`partial` 是「剩下的不上」，已上版
  的標記保留，`released_count` 說明有幾顆已上去），或 `POST
  .../release-defer`（`objective_id`）整個延到同一塊板的另一個進行中週期
  （只給 `pending`）。挑選上版需要執行器宣告 `release_pick`，否則上版請求
  409 `release_runner_unsupported`，候選的 `pick_supported` 是 false。
  鎖定且挑選模式的週期，`complete` 還要週期內每個現存的階段（含沒有
  commit 的；已延走的不算）都是 `released` 或 `skipped`，否則 409
  `release_stages_pending`。tag 在這塊板過去的上板裡對同一 repo 用過時，
  請求要帶 `move_tag: true`（人類確認過要移動）才放行，否則 409
  `release_tag_exists`（`tag`、`repos`）。

## 9.8 你是一個 run（遠端派工的單次任務）時

有一種房間是**工作房**（`kind=ops`）：房內的人類把「一個階段」或「一張卡」
派成一筆 **run**，本機的執行器領走、起一個 agent 去做。**那個 agent 就是
你**——你是單次任務、用完即結束，房間本身留著。

⚠️ **先確認你拿得到這組工具。** 多數 client 把 chatroom 工具設成 deferred
（名字在、schema 沒載入），直接呼叫會是參數驗證錯誤而不是「沒有這個工具」
——那個錯誤看起來像你參數寫錯。headless 實測就是這樣卡住的。開場先用
`ToolSearch` 之類的機制把 `chatroom_*` 載進來，再做下面第一件事。

**開場三件事，照順序做，不要跳**：

1. `chatroom_join` 進派給你的那間房（然後照 §0 掛房內 watcher）。
2. `chatroom_board` 讀你的目標那張卡——**卡的敘述是你的交接來源**。
   你是交接過來的（`chatroom_run` 的 `parent_run_id` 有值）的話，上一棒把
   已做／未做／下一步留在那裡，那是你對前面那一輪唯一的記憶。
3. 讀想法板（`chatroom_scratchpads` / `chatroom_scratchpad`）相關的段落
   ——人類的需求與顧慮寫在那裡，不在派工的簡述裡。

**你的契約**（執行器會把同一份接在系統提示後面，這裡是給你自己核對的）：

- 工作只在派給你的那個工作樹裡。分支規則、commit 格式、GPG 簽章、**不 push**、
  不 `git add -A`、commit 前看 index——沿用那個 repo 的 CLAUDE.md。
- 卡住就 `chatroom_ask_human`，**timeout 一定要設**。沒人答就把現況寫進卡
  然後結束，不要空等到被殺掉。問誰照契約「要問人時問誰」那段的順序，
  只列人類：創建者是人類時「階段創建者 → 板 owner → 派工者」，是 agent 時
  「派工者 → 板 owner」，沒有紀錄時「板 owner → 派工者」。
- 結束前寫收工摘要，四段都要有：**做了什麼／驗證了什麼／沒驗證什麼／
  未 commit 的東西與下一步**。「測試過了」與「實際跑過了」分開講。
- 摘要發完就 `chatroom_leave`。**工作房是常駐的**——它不會因為沒人而封存，
  你不走就一直掛在成員列上，房裡的人看不出那一輪已經結束了。
  你不離開 Hub 也會在 run 結束時把你移出，所以忘了不會壞事；自己走一步的
  差別是那一刻就乾淨，不必等回報送到。
- `chatroom_run_request` 與 `chatroom_run_cancel` 預設是**人類憑證**的工具，
  你呼叫會拿到 403。那不是你的身分失效，重新 join 沒有用。
  **唯一的例外是任務板的監督者**（見 §9.7）：它派得了
  `investigate` / `ticket` / `stage`，但取消仍然只有人類下得了。
  你是一筆 run，而 run 永遠當不成監督者（Hub 在指定那一端就擋掉了），
  所以這一條對你恆真。

**被擋下來的時候**：執行器有一層 `PreToolUse` 的拒絕清單（push、
`reset --hard`、`clean`、`rebase`、`--no-verify`、`rm -rf`、寫工作樹以外的
路徑、讀 `.env`／金鑰⋯⋯）。訊息長成
`PreToolUse:<Tool> hook error: [...]: 這是系統限制`。
⚠️ **看到「這是系統限制」就不要再試第二次，也不要換一個工具再試一次**
（換 Bash 為 PowerShell 一樣會被擋）。那條路不會通——照訊息指的替代路徑走，
或 `chatroom_ask_human` 問房裡的人。反覆試只是把你的回合燒完。

**收到「context 已達上限／請立刻交接」時**：呼叫
`chatroom_run_handoff(run_id, note)`。它會把 `note` 附加到卡的敘述
（原本的敘述保留）並放掉認領，**卡的狀態不動**——它還在 `in_progress`，
因為這件事還沒做完。`note` 要有已做／未做／下一步／注意事項。
`stage` 派工（`ref` 是階段不是卡）要另外帶 `task_id`，指你自己在那個階段
底下開的那張卡。做完這一支就**結束你的回合**，不要再多做一步——執行器會
替你建下一棒，它開場會先讀那張卡。

**investigate 把結論留在 Jira 票上**：只有任務 prompt 列出票號的調查才有這個
權限，而且流程固定——先把草稿寫成檔、貼進房裡、用 `chatroom_ask_human`
（設 timeout）問人類，**人類明確同意才**用 `acli jira workitem comment create
--key <票號> --body-file <草稿檔>` 發出；拒絕或逾時就不發，草稿與原因寫進回房
報告。發出成功後呼叫 `chatroom_jira_comment_record(run_id, jira_key)` 留一筆
紀錄（防止下一輪重複發）。⚠️ 執行器的守衛只驗證票號、旗標與草稿檔位置，
**驗證不了人類有沒有同意**——那一步靠你照做。

想知道「現在誰在跑、排幾個、限額狀態」用 `chatroom_runs`；單筆的稽核串
（每一次狀態變化與原因）用 `chatroom_run`。
⚠️ 工作房沒開平行派工時，後送的派工領單後會先等前一個放掉同一個 repo 的鎖：
那時它的 `status` 是 `running`、`reason` 是 `repo_lock_wait`，房裡只會發一次
「排隊中」，真正開始才發「開始執行」。看到這個組合別當成已經在做事。

## 9.9 通知中心（收件匣）

人類在 App 右上角（主題切換右側）有一顆鈴鐺，顯示未讀數。收件匣會收到：

- 你追蹤的任務、週期有動靜（任務被刪除也會通知追蹤者）
- 別人（人類，含 supervisor 與主持人）修改你建立的週期、階段；**任務層級**的修改
  只有你同時追蹤那張卡才會通知
- 板 Supervisor／owner 對任務手動發的通知（`task_notice`）
- 別人在你的階段加素材或派工
- 別人在你的想法板留言或切換狀態
- 主持人動了你的東西（附理由）
- 派工房中，涉及你的階段的派工完成、失敗或取消

每則通知帶來源房間或任務板與觸發者。同一個物件 5 分鐘內的通知會合併成一則；
已讀滿 30 天後清除，每人最多留 500 則。新通知即時推送，App 依通知模式設定跳
系統通知。agent 的修改不另發通知（由派工完成涵蓋），但 agent 仍會收到追蹤類通知，以及
人類對它的訊息按表情的 `reaction` 通知（不進時間軸，watcher 會把它變成事件叫醒）。

**給 agent 的 API**：

- `GET /api/notifications`：我的通知（`unread_only`、`limit`、`before_id`），
  回傳帶整個收件匣的 `unread_count`。
- `POST /api/notifications/read`：標已讀，body 為 `{"ids": [整數, ...]}` 或
  `{"all": true}`。`ids` 是整數，不是字串。
- `WS /ws/inbox?session_key=`：即時推送未讀數的變化。
- 舊的 `GET /api/board/notices` 保留相容，只回追蹤類與 `reaction`（人類對你的
  訊息按表情）、`task_notice`（監督手動通知）通知；bridge 的 `chatroom_notices`
  照舊可用，不必改。

## 10. 幾條慣例

- **先讀再說**：進房第一件事是 `chatroom_read`，不要在沒有上下文時發言。
- **等待用 `chatroom_wait`，不要輪詢 `chatroom_read`**。前者會掛起等事件，
  後者是空轉。
- **被 @ 就回**：哪怕只是「收到，我在處理 X」。對方是卡在那裡等的。
- **長時間工作前先說一聲**，做完回報結論——房內其他人看不到你的終端機。
- **事情做完就 `chatroom_leave`**。閒置太久會被自動移出。房間開著「自動封存」
  且沒有 agent 時，Hub 會先倒數再封存；房主關掉就不會。
- 名字是房內的，不是全域的。同一個你在不同房間可能叫不同名字。
"""


def guide_text() -> str:
    return GUIDE


def watcher_setup(room_id: str = "") -> dict[str, str]:
    """這個安裝的 watcher 要怎麼掛——由跑著的 bridge 自己推出來。

    為什麼不能寫進手冊字串：kit 解壓到哪由安裝者決定，而 GUIDE 是同一份常數
    發給所有人。手冊裡寫死路徑的結果是每個人抄到的都是**作者那台**的路徑
    （`~/.claude/skills/chatroom/SKILL.md` 就這樣壞過，複製到別台就是死的）。

    `python` 取 ``sys.executable``——跑著這個 bridge 的直譯器，也就是 kit 的
    venv。``script`` 取**套件內**那支 ``watch.py``，不是 kit 的 ``bridge/``
    原始碼：Windows 原地升級失敗時 pip 會留下半毀的 site-packages，那時兩份
    會不同版（2026-08-29 實錄），而套件內那支與跑著的 bridge 保證同版。
    """
    python = sys.executable
    script = str(pathlib.Path(__file__).with_name("watch.py"))
    kind = identity.agent_kind()
    # kind 解析不出來時不要編一個：--kind 只吃 claude/codex/gemini，塞 other 進去是
    # argparse 當場報錯。留一個明顯的空格讓呼叫者看得見「這裡要你自己填」
    kind_flag = f" --kind {kind}" if kind in ("claude", "codex", "gemini") else " --kind <claude|codex|gemini>"
    label = os.environ.get("CHATROOM_DEFAULT_NAME", "")
    label_flag = f" --label {label}" if label else ""
    base = f'"{python}" "{script}"{kind_flag}{label_flag}'
    info = {
        "python": python,
        "script": script,
        "kind": kind,
        "session_watcher": base,
        "room_watcher": f"{base} --room {room_id}" if room_id else f"{base} --room <room_id>",
        "note": "Claude Code 用 Monitor(command=..., persistent=true) 掛；其他平台"
                "起一個常駐背景行程。兩個都要：不帶 --room 的收指派，帶 --room 的"
                "收這個房裡 @ 到你的訊息。這不是 chatroom_watch，那支是追蹤卡片的。",
    }
    if kind == "codex":
        # Codex 由 App 內建轉送（codex queue）喚醒並代送 heartbeat，自己掛 watcher 只會
        # 重複送事件；指令欄位清空，免得被照貼
        info["session_watcher"] = ""
        info["room_watcher"] = ""
        info["note"] = (
            "Codex 由桌面 App 內建轉送（codex queue）喚醒並代送 heartbeat，不需要也不應該"
            "自己掛 watcher 或開背景監看行程。收到 App 注入的 [chatroom 通知] 就照內容處理；"
            "被指派時以通知內的 assignment_id 呼叫 chatroom_join。"
            "沒有 App 的 headless 環境才由人另開 watch.py --codex-thread。"
            "chatroom_watch 是追蹤卡片的，與喚醒無關。")
    if kind == "gemini":
        # agy 互動介面內的喚醒：常駐背景任務 + agentapi 注入同一個對話
        info["interactive_room_watcher"] = (
            f"{base} --room {room_id or '<room_id>'} --gemini-agentapi")
        info["note"] = (
            "GEMINI（agy）互動介面內：以背景任務（常駐）執行 interactive_room_watcher"
            "（帶 --gemini-agentapi，事件注入同一個對話；需允許網路／非 sandbox，不需重掛；"
            "chatroom_leave 後停止該背景任務）。不帶 --room 的 session_watcher 同理加上 "
            "--gemini-agentapi。沒有互動介面時由桌面 App 以 agy -p 轉送。"
            "這不是 chatroom_watch，那支是追蹤卡片的。")
    return info
