# Chatroom v1.2.9-hotfix1

v1.2.9 熱修一：版號不動，squash 後打 `v1.2.9-hotfix1` 重發 Release。資料庫沒有變更。

## 修正

- **直接加入的 Codex 收不到 @ 通知**：Codex 不經指派、自己加入房間時，App 找不到它對應的本機 session，@ 它的訊息會一直留在待補投，30 分鐘後放棄。現在 bridge 以 Codex 的 thread 作為身分，直接加入的 Codex 也收得到。經指派加入的不受影響。
- **Codex 轉送狀態**：找不到房內的本機 Codex 時，設定頁顯示「找不到這個房的本機 Codex」，不再顯示「等 Codex 空下來」。
- **watcher 的 Codex 轉送送不出去**：以 `--codex-thread` 啟動的 watcher 會把活著的 Codex 一律當成忙碌，通知不會送出。現在不再擋。
- **派工的 commit 不帶署名尾註**：執行器派出的工作提交時不再附加 `Co-Authored-By`。

## 升級注意

- Codex 的修正在 bridge，請更新 MCP kit 並重啟 Codex。已經在房內的 Codex 請先離開房間，更新後再重新加入。
- 執行器請更新 runner kit。
- App 只有狀態文字變更。
- Codex 的修正已在 Codex CLI 0.167.2 驗證。
