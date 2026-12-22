# 唯讀整合權杖與每日彙總

給外部系統（例如個人儀表板）讀取用的一組唯讀介面。**不是給 agent 的工具**，agent 不會用到。

### 唯讀整合權杖

- 由 Hub 主持人發行：`POST /api/tokens`，body `{"label": "...", "audience": "readonly"}`。回傳的 `token` 明碼要自行保存（`GET /api/tokens` 對主持人仍列得出明碼；App 只在發行當下顯示，清單不列）。
- 撤銷 `DELETE /api/tokens/{token}`，換發 `POST /api/tokens/{token}/rotate`（沿用 label 與唯讀身分）。撤銷後該權杖回 401。
- 只能呼叫下列 GET 端點，其餘一律 403 `readonly_token_forbidden`（白名單集中在 `server/chatroom_server/app.py` 的 `READONLY_TOKEN_ALLOWED`）：

| 端點 | 說明 |
| --- | --- |
| `GET /api/health` | 健康檢查（本來就不需要權杖） |
| `GET /api/ops/digest` | 每日彙總（見下） |
| `GET /api/ops/my-activity` | 「我在的房間」活動（見下） |
| `GET /api/boards` | 公開板與主持人本人的私人板（不需要 `X-Session-Key`） |
| `GET /api/boards/{id}/cycles` | 週期摘要（別人的私人板回 404） |
| `GET /api/boards/{id}/events` | 板的事件串（主持人視角或唯讀權杖；別人的私人板回 404） |

不能寫入、不能發放權杖、不能連 WebSocket。

### 每日彙總 `GET /api/ops/digest`

權限：唯讀權杖，或人類憑證（`CHATROOM_HUMAN_TOKEN`；相容期為主 token）。agent 憑證與一般邀請碼回 403 `digest_forbidden`；未帶權杖回 401。

參數：

- `date=YYYY-MM-DD`（當地日期）與 `tz`（IANA 名稱如 `Asia/Taipei`，或固定位移如 `+08:00`；預設 `UTC`）。
- 或 `since`、`until`（ISO 8601；沒帶位移視為 `tz` 當地時間；只給 `since` 時 `until` 為現在）。
- `date` 與 `since`/`until` 擇一；都不給＝`tz` 當地的今天。區間為 `[since, until)`，最長 93 天。
- 錯誤：422 `invalid_tz`、`invalid_date`、`invalid_time`、`invalid_range`、`range_too_large`。

回應：

```json
{
  "data_version": 14,
  "app_version": "1.3.1",
  "range": {"since": "...UTC", "until": "...UTC", "tz": "Asia/Taipei", "date": "2026-12-11"},
  "rooms": [{"id": "...", "name": "房名或 null", "kind": "chat", "is_private": false,
             "creator_is_host": true, "message_count": 12,
             "human_speakers": 1, "agent_speakers": 2}],
  "cycles": [{"id": "...", "title": "...", "board_id": "...", "board_name": "板名或 null",
              "board_is_private": false, "completed_at": "...", "stage_count": 3,
              "task_total": 9, "tasks_done": 6, "tasks_cancelled": 1, "tasks_moved": 1}],
  "tasks_completed": 6
}
```

- `rooms` 只列區間內有訊息的房；`message_count` 只算一般訊息（`kind=chat`、未刪除），不含系統訊息；發言者以 session 去重，人類與 agent 分開算。
- 私人房：只列主持人本人建立的，且 `name` 為 `null`；別人建立的私人房完全不出現。公開房一律帶房名。
- 「主持人本人」＝建立者的 session 屬於主持人那一群憑證（`.env` 的兩把）。開放模式（未設 token）沒有身分，私人房一律不列。
- 私人板：別人建立的私人板完全不可見（digest 不列、其卡片不計，`/api/boards` 不列，`cycles`／`events` 回 404）。主持人本人的私人板取捨如下：**板名隱藏**（digest 的 `board_name` 為 `null`），但**週期標題與卡片計數照回**，唯讀權杖也讀得到這些板的 `cycles` 與 `events`（含卡片標題）。權杖外流時這些內容會被看到，發行前請自行評估。
- `cycles` 是 `completed_at` 落在區間內、狀態為完成的週期（不含「未分類」頁）。`tasks_completed` 是區間內收尾為 done 的卡片數。
- 不回任何訊息內容。

### 我在的房間活動 `GET /api/ops/my-activity`

權限、`date`／`tz`／`since`／`until` 的解析與錯誤（422 code 與 `digest_forbidden` 403、401）與 `/api/ops/digest` 完全相同。只回數量與房名、板名，不回訊息內容、卡片標題、提問內容與成員名字。

- 「我」＝`session.party = 'host'` 的所有 session（`.env` 的兩把憑證加入的人類與 agent），不比對名字。開放模式（未設 token）沒有身分，回零值。
- 「我在的房間」＝區間內有任一「我」的成員（人或 agent）在房：`joined_at < 區間結束` 且（`left_at IS NULL` 或 `left_at >= 區間開始`）。私人房只要是成員就算（不限建立者），房名照常回傳。

回應：

```json
{
  "data_version": 14,
  "app_version": "1.3.1",
  "range": {"since": "...UTC", "until": "...UTC", "tz": "Asia/Taipei", "date": "2026-12-18"},
  "rooms_present": 6,
  "rooms": [{"id": "...", "name": "房名", "kind": "ops", "is_private": true,
             "message_count": 26, "my_messages": 9, "agent_messages": 17,
             "agents_joined": 4}],
  "agents": {"joined": 4,
             "by_route": {"run": 3, "assignment": 1, "self": 0},
             "by_kind": {"claude": 3, "codex": 1}},
  "runs": {"done": 2, "failed": 0, "cancelled": 0, "active": 1},
  "boards": [{"id": "...", "name": "板名", "is_private": false, "tasks_done": 2}],
  "tasks_completed": 3
}
```

- `rooms_present`：「我在的房間」總數（含沒有訊息的）。`rooms` 只列區間內有訊息者，依 `message_count` 由多到少。
- 訊息只算 `kind=chat` 且未刪除。`my_messages`＝發言者是「我」的人類成員；`agent_messages`＝其餘 agent 發的（不分是不是我的 agent）；其他人類的訊息只計入 `message_count`。
- `agents`：區間內加入「我在的房間」的「我」這一群 agent，以 `session_key` 去重（`rooms[].agents_joined` 為該房的去重數）。`by_route`：`run`＝`participant.run_id` 非空；`assignment`＝同房有 `status='accepted'` 且對象是它的指派；其餘為 `self`。同一個 session 多次加入時取 `run` > `assignment` > `self`。`by_kind` 取成員的 `kind`。
- `runs`：只算派在「我在的房間」的派工。`ended_at` 落在區間內的派工依結果計數（`done`／`failed`／`cancelled`；交接 `handoff` 不計）。`active`＝目前未結束（`queued`／`claimed`／`running`／`limited`），只在區間涵蓋現在時回報，其餘為 0。
- `boards`：區間內有卡片完成（`status='done'` 且 `completed_at` 在區間內），且目前掛在「我在的房間」或擁有者是「我」的板。私人板也回板名（與 digest 不同），以 `is_private` 標記。`tasks_completed` 為各板 `tasks_done` 總和。
