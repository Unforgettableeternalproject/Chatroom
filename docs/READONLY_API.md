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
  "app_version": "1.3.0",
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
