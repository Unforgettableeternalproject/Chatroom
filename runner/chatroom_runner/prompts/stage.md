# 任務：做完一個階段（stage）

房間 `{{room_id}}`，目標 checklist `{{ref}}`。

這個專案底下的 repo（**都可以動**）：

{{repos_block}}

主工作目錄是 `{{cwd}}`。

## 你要做的

1. `ToolSearch` 找出 chatroom 工具 → `chatroom_join` → 讀這個階段底下已有的卡
   與想法板相關段落，再用 `chatroom_stage_files(checklist_id="{{ref}}",
   room_id="{{room_id}}")` 讀這個階段的素材——**那就是這輪的附件**，
   不要掃整間房的歷史。
2. 缺的工作自己開卡（一張卡一件事，寫清楚驗收條件），然後**逐張**做：
   認領 → 實作 → 驗證 → commit → 在卡上回報 → 下一張。
   每顆 commit 訊息結尾加 `Chatroom-Card: <那張卡 id 前 8 碼>`（卡 id 是建卡
   或讀卡時工具回傳的 id，取前 8 個字元），讓這顆 commit 對得上卡。
3. 一次只動一張卡。做不完就照交接規則把現況寫進卡裡結束，下一輪會接。
4. 產出要給下一輪看的檔用 `chatroom_stage_file_add` 掛回這個階段。

## 硬限制

與 ticket 相同：不 push、不刪分支、不繞過簽章、只動上面列出的那些 repo（{{repo_names}}）以內的檔案。
commit 前看 index。

{{brief_block}}
