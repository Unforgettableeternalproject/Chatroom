# Chatroom 執行器（runner）

遠端派工的本機執行端（`docs/REMOTE-OPS-PLAN.md` P2）。它做的事只有一件：
**從 Hub 領一筆 run，在允許的工作樹上起一個 `claude -p` 子進程，回報結果。**
佇列與狀態的真相在 Hub，不在這裡——執行器重啟不影響佇列。

## 安裝

1. 複製設定：

   ```powershell
   New-Item -ItemType Directory -Force "$env:LOCALAPPDATA\UEP\Chatroom\runner"
   Copy-Item runner\config.example.json "$env:LOCALAPPDATA\UEP\Chatroom\runner\config.json"
   ```

   改裡面的 `hub_url`、`label`、`workspaces`（工作區底下的專案路徑與允許分支）。
   `agent_token` 留空、用 `token_env_file` 指到 `server/.env` 比較安全——
   那個檔案本來就不進版控。

2. **首次登入獨立設定目錄**（只要做一次，而且要在艾斯維爾離開前做）：

   ```powershell
   $env:CLAUDE_CONFIG_DIR = "$env:LOCALAPPDATA\UEP\Chatroom\runner\claude-config"
   claude /login
   ```

   用獨立的 `CLAUDE_CONFIG_DIR` 是為了不載入使用者全域的 hooks（persona 注入、
   記憶健檢那些）。⚠️ **連接器（Atlassian）在獨立設定目錄下是否仍可用，
   只能實機驗**：登入後跑一次 `claude mcp list` 確認顯示 connected。
   不行的話退回共用設定目錄，並在 run 的 `--settings` 裡覆寫掉不要的 hook。

3. 自檢（不會領單、不會起 agent）：

   ```powershell
   $env:PYTHONPATH = "$PWD\runner"
   .\.venv\Scripts\python.exe -m chatroom_runner --selfcheck-only
   ```

   ⚠️ `runner\` 不在 repo root 的 import 路徑上。**手動前景跑**時用
   `PYTHONPATH` 補；常駐那條不行（排程工作設不了環境變數），由第 4 步的
   `install-task.ps1` 寫 `.pth` 解決。

   自檢驗四件事：`claude --version`、`claude auth status`（執行器設定目錄
   下有沒有登入——`--version` 沒登入也回 0，不驗的話第一筆真單才炸；那支
   問不出來就退回看 `.credentials.json`，沒過的訊息會印出登入指令）、
   `gpg --clearsign` 探針、每個 repo `git status` 可用且**停在允許分支**。
   任一沒過就不領單（狀態報 offline，原因會出現在房裡與儀表板上）。

4. 常駐：用 `runner\install-task.ps1` 建 Windows 排程工作（登入時啟動、
   失敗重啟、每 5 分鐘存活檢查）。那個腳本**只建工作，不會啟動執行器**。

   它同時做兩件讓排程跑得起來的事：

   - 在直譯器的 site-packages 寫一行 `chatroom_runner.pth` 指向 `runner\`，
     然後**當場驗** `import chatroom_runner`，不通就 throw。
   - 動作用同目錄的 `pythonw.exe`（沒有 console，不會閃黑窗）；找不到
     pythonw 才退回 `python.exe` 並警告。

   搬過位置或換了 venv 就重跑一次（加 `-Force`）——`.pth` 裡是絕對路徑。

## 長效 OAuth token

state_dir 下（與 `claude-config` 同層）放一個 `claude-oauth-token` 檔、內容是 `claude setup-token` 產的 token，執行器起的每一支 claude（run、`auth status`、`mcp list`）都會以 `CLAUDE_CODE_OAUTH_TOKEN` 帶上它，不再依賴設定目錄裡會過期的 OAuth 憑證。每次起進程都重讀，換 token 不必重啟；檔案不在或是空的就照舊用 `claude-config` 的登入。**檔名是與 App 的契約，不要改。** 注意 token 會在 run 的進程環境裡，run 內的 shell 與 MCP 子進程讀得到。

## 設定檔欄位

| 欄位 | 說明 |
|---|---|
| `hub_url` / `agent_token` / `token_env_file` | Hub 位置與 agent 憑證。token 三種來源：設定檔 → `CHATROOM_TOKEN` → `.env` |
| `host` / `label` | 註冊身分。**同 host+label 在 Hub 是同一台**（冪等） |
| `max_parallel` | 同時幾個 run（預設 3）。本地與 Hub 兩端都守 |
| `heartbeat_seconds` | 心跳間隔（預設 30） |
| `stall_warn_seconds` | 進行中的 run 多久沒吐出任何 stream 事件就標成停滯（預設 600，`0` ＝關掉）。**只標記、不殺進程**，數字出現在 `dashboard_json.runs.running[].stalled_seconds`；牆鐘上限照舊管終止 |
| `login_check_seconds` | 執行中多久重驗一次 claude 登入（預設 900，`0` ＝不定期驗，只有啟動自檢與 resume 排的那一次）。沒過就停收新單：status 報 `limited`、`limit_reason=login_expired`，原因放在 `dashboard_json.runner.selfcheck_problems`；重驗通過自動恢復領單。run 本身撞到登入失效（OAuth 過期、refresh 失敗、未登入）時，該筆以 `failed`／`login_expired` 收場並立即走同一條路 |
| `maintenance_hour` | 每日維護窗（預設 4 點）。到點且無 run 時自我重啟 |
| `usage_window_hours` / `usage_soft_cap_tokens` / `usage_soft_cap_usd` | 近 N 小時的軟上限，到了就停收新單。**這是自我約束，不是真實額度** |
| `require_gpg` | 自檢要不要驗簽章（預設 true） |
| `gpg_bin` | 自檢用哪一支 gpg。留空＝跟 git 同源（`git config --get gpg.program`），再退回 PATH 上的 `gpg`。排程工作的 PATH 跟互動 shell 不一樣 |
| `agent_signing_key` | **暫時措施，清空即停用**（預設空）。SSH 私鑰路徑：有值時 run 進程的 commit 改用這把 key 做 SSH 簽章（以 `GIT_CONFIG_*` 覆寫 `gpg.format=ssh`、`user.signingkey`、`gpg.ssh.program`），自檢也改驗 `ssh-keygen -Y sign`、不跑 gpg 探針。本機 git 設定與互動 session 不受影響，仍是 GPG。給 GPG passphrase 快取會過期、又沒有人能按 pinentry 的期間用。私鑰**必須放在 `.ssh` 或 `.gnupg` 目錄下**（例如 `~/.ssh/chatroom_agent_signing`），否則設定載入失敗（啟動不起來；重讀時維持舊設定）：路徑會交給 run，guard 只對這類目錄擋 Read 與 shell 參數。guard 是指令層的防護，擋不住經環境變數或腳本的間接讀取；GitHub 上只登記為 Signing Key，不要登記成 Authentication Key |
| `jira_env_file` | Jira 附件腳本（`jira-ticket-workflow/scripts/jira_attachments.py`）讀的憑證檔路徑（內含 `JIRA_EMAIL`／`JIRA_API_TOKEN`；腳本也認進程環境裡的這兩個變數，優先於檔案）。有值時 run 的 claude 進程會多一個環境變數 `JIRA_ENV_FILE`（只傳路徑），這個檔案同時列入守衛的保護路徑（agent 讀不到內容）。留空＝不帶。部署值例：`E:/ProgramFiles/Chatroom/Runner/jira.env` |
| `agent_allowed_signers` | 搭配 `agent_signing_key`：`gpg.ssh.allowedSignersFile` 的路徑。可空，空＝不覆寫 |
| `ssh_keygen_bin` | 搭配 `agent_signing_key`：簽章與自檢用的 `ssh-keygen`。留空＝PATH 上的 `ssh-keygen`（排程工作的 PATH 可能沒有，Git for Windows 自帶一支） |
| `claude_bin` | `claude` 的路徑。要帶參數請給陣列 |
| `claude_config_dir` | 獨立的 `CLAUDE_CONFIG_DIR` |
| `state_dir` | 狀態根目錄（狀態檔、log、usage.db、run 暫存） |
| `backoff_minutes` | 撞到 rate limit 後的退避階梯（預設 5／15／30／60 分鐘） |
| `allowed_domains` | hook 放行的網路目的地。清單以外的 `curl`／`Invoke-WebRequest` 一律擋 |
| `extra_allowed_tools` | 額外預先授權給 run 的工具名（併進 `--allowedTools`），例如 `mcp__claude_ai_Atlassian_Rovo__*`。只是不要卡在權限提示，硬限制仍由 PreToolUse hook 守 |
| `allowed_mcp_servers` | run 准用的 MCP 伺服器（預設 `["chatroom"]`）。**預設拒絕**：自檢 `claude mcp list` 看得到的每一台（跟著登入進來的 claude.ai 連接器，以及執行器設定目錄註冊的本機 stdio 伺服器），不在這裡也沒被 `extra_allowed_tools` 的 `mcp__<server>__*` 點名的，一律寫進 run 專用 settings 的 `deniedMcpServers`（伺服器不載入）與 `--disallowedTools`／`permissions.deny`（工具移出 context）。App 的「這台機器 → 執行器」分頁有勾選介面。名字也吃使用者全域 `~/.claude.json`（`CLAUDE_CONFIG_DIR` 有設就先看那裡）的 `mcpServers`——fff、mempal 這種自訂伺服器不在執行器的設定目錄裡，點名之後定義會**原樣複製**進每一筆 run 的 `mcp.json`（`env` 不展開）；全域檔不存在或壞掉只記 warning，不擋 run |
| `workspaces.<key>.folder` | 工作區的外層資料夾（絕對路徑，選填）。**執行器的邏輯不依賴它**：給 App 顯示與當新增專案／skill 目錄的預設起點。路徑不存在只在 log 警告，不影響載入 |
| `workspaces.<key>.projects.<name>.path` | 專案（git 工作樹）路徑。**cwd 由這裡決定，brief 說了不算**；不是 git repo（找不到 `.git`）的專案在載入時被排除，並在自檢與 log 點名 |
| `workspaces.<key>.projects.<name>.allowed_branches` | 可以停留／切換的分支 |
| `workspaces.<key>.projects.<name>.push_branches` | `push` run 可以推的分支 |
| `workspaces.<key>.projects.<name>.stable_branch` | 上板（release）要併進去的穩定分支，通常 `main`／`master`。**留空＝這個 repo 不參與上板**，不是「預設用 main」——猜一個出來的代價是把一個週期併進一條沒有人打算上板的分支 |
| `workspaces.<key>.release` | 這個工作區怎麼上板（每個工作區自己一套）。`merge_method` 只吃 `merge`（`--no-ff`）／`squash`／`ff_only`，不認得的值載入時退回 `merge` 並記 log；`merge_message` 是合併 commit 的訊息模板（`ff_only` 不用）；`tag_message` 是 `git tag -a` 的訊息模板，留空時用週期標題。**挑選上版（spec 的 `mode` 是 `pick`，只把勾選的 commit 一顆顆 `cherry-pick -x` 上去）不適用 `merge_method` 與 `merge_message`**，只有 `tag_message` 照舊；同一週期上版多次時 tag 已存在且指在較早的一顆就沿用、不移動。模板的佔位符：`{source}`、`{stable}`、`{objective}`、`{date}`（`MM/DD`）、`{tag}`、`{repo}`，**不認得的佔位符渲染成空字串**（模板是人在 App 上打的，打錯一個鍵不該讓上板炸在渲染那一步） |
| `workspaces.<key>.default_project` | 沒指名專案時用哪一個 |
| `workspaces.<key>.primary_skill` | 這個工作區**不分 kind**都要開工先載入的 skill（至多一個）。驗證與 `skills` 同一套（缺 `SKILL.md` 就是設定錯誤），名字一樣進 `--allowedTools` 的 `Skill(<name>)`，並寫進契約 |
| `workspaces.<key>.skill_dirs` | 起 claude 時每個加一個 `--add-dir`。專案的 skill 放在 cwd 的**上一層**時（cwd 自己是子 repo，skill 發現只往上找到 git root），沒有這個設定就掃不到。啟動自檢驗目錄存在 |
| `workspaces.<key>.skills` | kind → 這種派工**必須遵守**的 skill 名清單，例如 `{"ticket": ["jira-ticket-workflow"]}`。名字會進 `--allowedTools` 的 `Skill(<name>)`，也會寫進契約要求 run 一開始就啟動它。**載入時就驗** `<skill_dir>/.claude/skills/<name>/SKILL.md` 存在，缺就是設定錯誤 |
| `workspaces.<key>.public` | 這個工作區公不公開（預設 `true`）。公開的進註冊的 `projects`，沒標公開的進 `private_projects`——**兩份清單都會報給 Hub**，私人工作區只能被私人房派工，那條規則在 Hub。本機白名單不看這個欄位：派到手的私人工作區照常執行 |
| `workspaces.<key>.extra_write_dirs` | guard 額外放行寫入的目錄（skill 要求的產出落在 repo 外時）。放行的是**位置**，敏感檔名（`.env`、`*.pem` 這類）與敏感目錄的檢查照走 |

### 一筆 run 在哪個專案（repo）做

> 舊鍵 `projects`／`repos`／`default_repo` 仍然讀得進來（新鍵優先，同時
> 存在時 log 會警告）。Hub／App 對外的 `project` 欄位沒有跟著改名：
> 執行器的**工作區 key 就是 Hub 的 project key**。

1. `push`：`ref` 就是 repo 名。
2. brief 裡有一行 `repo: <名稱>` ⇒ 用那個。
3. 工作區只有一個專案，或設了 `default_project` ⇒ 用它。
4. 都不成立 ⇒ 這筆 run 直接 failed。**執行器不猜**：猜錯等於在錯的工作樹上
   commit，而遠端沒有人看得到。

同一個 repo 預設同時只有一個寫入型 run（`ticket`／`stage`／`push`），其餘的
排隊等鎖。房間把 run 的 `single_writer` 設成 `false` 時（欄位由 Hub 從房間
帶出，缺鍵當 `true`）就不排隊，直接與其他 run 並行——log 與第一次 running
回報的附註都會講出這件事。放寬的只有排隊規則，`PreToolUse` 的硬限制不變；
共用工作樹的代價（互相覆蓋、commit 帶走別人的 index）也還在。並行時**派工
前的同步（fetch ＋ `merge --ff-only @{u}`，分岔時自動 merge upstream）仍然一次一筆**
——兩筆同時同步同一份工作樹會搶 git 的鎖，同步完就放鎖，之後 claude 進程並行。

### 上板的自癒（無人值守時自己收斂）

上板（release）要在沒有人看著時也能推上 origin，所以以下情況**不再直接失敗**，
而是由執行器自己處理，並把每個自主動作寫進結果（`自主動作：…`）：

| 情況 | 做法 |
|---|---|
| 本機穩定分支與 origin 分岔（或領先卻不是上次殘留） | 先把本機存成備份 ref `refs/runner-backup/<穩定分支>/<UTC 時間戳>`。`git rev-list <穩定分支> ^origin/<穩定分支> ^<來源> --no-merges` 為空（本機獨有的都已在來源分支裡）⇒ `reset --hard origin/<穩定分支>` 重建；不為空 ⇒ 分岔時以 origin 為基礎併進本機那一邊（衝突交給解衝突 agent），只領先時原樣保留並隨上板一起推 |
| 本機只領先、HEAD == `resume_head` | 照舊補推（不重建、不留備份） |
| 來源分支本機與 origin 分岔 | 在分離 HEAD 上把 origin 併進本機那一顆當暫時的合併結果上板；本機來源分支不動、不推送 |
| 來源 → 穩定分支合併衝突（`merge`／`squash`） | merge 停在衝突狀態，起一支解衝突 agent（`prompts/release_conflict.md`，cwd 是該 repo，工具白名單、網域、預算、wall clock 與簽章環境沿用專案設定）。agent 只解衝突、做簽章 commit、跑便宜的檢查，**不 push**。收工後執行器機械驗證：沒有 MERGE_HEAD、工作樹乾淨、追蹤檔沒有新帶進來的衝突標記、HEAD 的 parent 正確（`squash` 驗單一 parent 且來源的變更都在）、repo 開了 `commit.gpgsign` 時 commit 有簽章（看 `gpgsig` 標頭；SSH 簽章沒設 `allowedSignersFile` 時 `%G?` 一律是 `N`，不能拿來判斷）。不過 ⇒ `reset --hard` 回合併前的 HEAD 並失敗 |
| push 被拒（origin 前進了） | fetch、把 origin/<穩定分支> 併進本機（衝突一樣交給 agent）再推，最多 3 次。遠端 hook 擋下（`remote rejected`）不重試 |
| `ff_only` | 維持不合併，不起 agent |

任何 merge／commit 失敗、逾時、agent 失敗、逾時或被取消，都會 `reset --hard`
回合併前並驗證 HEAD 確實回去，每條離開路徑都保證沒有 MERGE_HEAD 才切回原分支。
還原本身失敗會在結果裡寫「⚠️ 還原失敗」。

結果的失敗代碼：`release_pull_failed`（只剩落後卻快轉不了）、
`release_stable_reconcile_failed`（本機穩定分支對齊失敗）、
`release_source_merge_failed`（來源分支合併 origin 失敗）、
`release_merge_conflict`（agent 沒解掉或驗證不過）、`release_merge_failed`
（非衝突的合併失敗）、`release_push_failed`（含重試 3 次仍被拒）。
`release_source_diverged`、`release_unpushed_unrelated` 已移除。

## 檔案位置

| 東西 | 位置 |
|---|---|
| 設定 | `%LOCALAPPDATA%/UEP/Chatroom/runner/config.json`（`CHATROOM_RUNNER_CONFIG` 可覆寫） |
| log | `%LOCALAPPDATA%/UEP/Chatroom/runner/logs/runner.log`（輪替 5MB × 5） |
| 執行器身分與 token | `.../runner/state.json`（權限只限使用者，**不要外流**）。同時記著現在手上有哪幾筆 run（`active_run_ids`），啟動對帳靠它認出上一次崩潰留下的孤兒 |
| 用量視窗 | `.../runner/usage.db` |
| 每筆 run 的暫存 | `.../runner/runs/<run_id>/`：`settings.json`、`mcp.json`、`guard.json`、`stream.jsonl`、`tool.log`、`handoff.flag`、`compacted`、`report_failed.json`（回報送不出去時的落地，下次 heartbeat 重送）、`downloads/`（`chatroom_get_file` 的落點，`CHATROOM_DOWNLOAD_DIR` 指到這裡；不放在 repo 裡是因為附件會弄髒人類的工作樹，run 結束後隨 run 目錄留著） |

## 硬限制（`PreToolUse` hook）

matcher：`Bash|PowerShell|Write|Edit|MultiEdit|NotebookEdit|Read|Glob|Grep`
（⚠️ **一定要含 PowerShell**：Windows 上模型預設選它；
少了 `Read|Glob|Grep` 則 `.env` 與私鑰換一個工具就讀得到）。

- `handoff.flag` 存在 ⇒ 一律擋，要求立刻交接。
- git：白名單 `status/diff/log/show/add/commit/branch 建立/checkout|switch 到允許分支/stash list/fetch/rev-parse/ls-files/remote 讀/config 讀`，其餘一律擋（含 `push`、`reset`、`clean`、`rebase`、`branch -D`）。
- 一律擋：`--no-verify`、`--no-gpg-sign`、`rm -r*`、`Remove-Item -Recurse`、
  `npm publish`、`az`、`wrangler deploy`、`gh pr merge`、
  `curl`／`Invoke-WebRequest` 到 `allowed_domains` 以外。
- 殼層與直譯器包裝一律擋：`cmd /c`、`powershell`／`pwsh`、`bash -c`、`wsl`、
  `Start-Process`、`iex`／`Invoke-Expression`、`Invoke-Command`、`eval`／`exec`、
  `& {…}`、`python -c`／`-m`（只留 `-m pytest`）、`node -e`／`-p`、`perl -e`、
  `ruby -e`。允許 `python`／`node` 跑 cwd 以內的腳本與 `npm`／`npx`／`pnpm`
  的 test／run／lint 類。
- git 全域選項先剝除：`-C`／`--git-dir`／`--work-tree` 出現即拒絕，
  `-c credential.*`／`core.hooksPath`／`gpg.*`／`commit.gpgsign=false` 也拒絕。
- 改 git 憑證設定（`$env:GIT_*=`、`set`／`export GIT_*=`、
  `Set-Item env:GIT_*`、`SetEnvironmentVariable`、`git config credential.*`）
  一律擋——一般 run 的環境是刻意清掉憑證的。
- 寫入型工具：路徑必須在 cwd 內，且不是 `.env*`／`*.pem`／`.claude`／`.gnupg`／
  執行器自己的目錄。
- 讀取型工具（`Read`／`Glob`／`Grep`）：**不限 cwd**，但路徑或 glob 命中
  `.env*`／`*.pem`／`*.key`／`*.p12`／`id_rsa*`／`.ssh`／`.gnupg`／`.claude`／
  `.claude.json`／`credentials*`／執行器自己的目錄就擋。
- **Jira 附件腳本**（`<允許根>/.claude/skills/jira-ticket-workflow/scripts/jira_attachments.py`）：`list`／`download` 以 `--allowedTools` 的精確前綴規則（`python`／`python3`／`py` × Bash／PowerShell，路徑為允許根解析後的絕對路徑）對所有派工放行，`upload`（寫入正式 Jira）只給 WRITE_KINDS。cwd 在子 repo 時寫的相對或反斜線路徑，由 PreToolUse hook 改寫成規則比對得到的絕對路徑（只改腳本那一個 token，且指令必須是單一指令，pipe／串接不改寫）。`--out` 與 `upload` 的檔案參數須落在 repo／`extra_write_dirs`／run 附件目錄以內，含 `~`、變數或相對路徑而 cwd 不明者一律擋。開跑前會跑 `acli jira auth status`，登入方式不是 `api_token`（或看不出）時在 running 回報附註告警，不擋開跑。
- **`.claude/skills/` 的唯讀例外**：路徑正規化後（相對路徑以 hook 事件的 `cwd`
  解析——官方文件：呼叫當下 shell 的目錄，隨 Claude 的 `cd` 移動；`..`／大小寫／
  反斜線／Git Bash 的 `/c/...` 都先解開）落在**允許根目錄**（專案的 repo 與設定的
  `skill_dirs`）底下的 `.claude/skills/`，才有這條例外，而且只准「唯讀引用」：
  - **指令頭白名單**：`cat`／`ls`／`dir`／`head`／`tail`／`wc`／`grep`／`rg`／`file`／
    `stat`／`less`／`more`／`type`／`Get-Content`／`Get-ChildItem`／`Select-String`、
    `sed -n '1,60p'`（只有行號範圍加 p／d／q／=）、不帶 `-delete`／`-exec`／`-ok`／
    `-fprint*`／`-fls` 的 `find`；或以 `node`／`python`／`py`／`uv run`／`npx tsx`／
    `bash` 執行該腳本（skills 路徑必須就是被執行的腳本，不能是輸出參數）。其餘
    指令頭一律拒絕。白名單指令也擋 `-o`／`--output`／`of=` 與重導向目標。
  - **管線**：含 skills 路徑的片段後面接 `|`／`|&` 時，同一條管線的每個下游片段都
    必須是唯讀過濾指令（`head`／`tail`／`wc`／`grep`／`rg`／`sort`（不帶 `-o`）／`uniq`／
    `cut`／`tr`／`cat`／`less`／`more`／`findstr`、`Select-Object`／`Select-String`／
    `Measure-Object`／`Format-*`／`Out-String`／`Where-Object`／`Sort-Object`，後者不能帶
    腳本區塊），且不能重導向到檔案（`2>&1`、`>/dev/null` 可以）；`xargs`／`while`／
    `for`／`tee`／`sh`／`node`／`ForEach-Object` 一律拒絕。`$(...)`、反引號、`<(...)`、
    群組會整則停用這條例外。
  - 輸出型參數依指令頭判斷：`-o`／`-o值`／`-O`／`--output*`／`--log-file*`／`of=` 擋掉，
    但 `grep`／`rg`／`ls`／`find` 的 `-o` 不是輸出檔；`sed -n` 的每個腳本（`-e`、
    `--expression`）都只能是行號範圍加 p／d／q／=，`-f` 拒絕；`rg --pre`／`--pre-glob` 拒絕。
  - 事件 `cwd` 在 `.claude`／`.ssh`／`.gnupg` 內時：Write／Edit／MultiEdit／NotebookEdit
    的相對路徑、沒給 `path` 的 Grep／Glob 也一律拒絕。
  - 寫入型工具、`.claude` 的其餘一切（settings、hooks）、`~/.claude`、`.ssh`、
    `.gnupg` 照擋。
  - **cd 進 `.claude`（含 skills）一律拒絕**——cd 之後的相對路徑（`../../settings.json`）
    字面上沒有 `.claude`，後面沒人查得到。要讀 skills 裡的檔案請用絕對路徑、從工作區根
    的相對路徑（`.claude/skills/...`），或 Read 工具。`cd <工作區根> && node
    .claude/skills/...`（含 `-P`／`--`／`2>&1`、`;`、PowerShell 的 `Set-Location`）照常可用：
    追蹤的是 `cd <字面路徑>`（不含變數、指令替換、萬用字元、`~`，且是存在的目錄）。
  - **追不準就整則停用例外**：`pushd`／`popd`、`||`／`|`／`&` 之後的 cd、子 shell 或
    群組裡的 cd、`cd $VAR`，任何一個出現，整則指令裡字面含 `.claude` 的 token 都拒絕。
  - 事件 `cwd` 不可用，或本身在 `.claude`／`.ssh`／`.gnupg` 裡時，相對路徑一律拒絕
    （只認絕對路徑）。事件 `cwd` 只用在這條例外，寫入範圍仍以 `guard.json` 的固定
    cwd 與 repo 為準；它也會寫進 `tool.log` 的 `cwd` 欄位供事後對照。
- UNC（`\\host\share`、`//host/share`）與擴充長度前綴（`\\?\`）的路徑一律拒絕（解析它會連網路）；指令超過 40 萬字元或 4 萬個參數
  也拒絕（守衛要在時限內檢查完）。
- 其餘放行，並寫進該 run 的 `tool.log`。
- **fail-closed**：hook 以 UTF-8 讀 stdin；空輸入、非 UTF-8、壞 JSON、缺
  `tool_name`、受守衛的工具帶非物件的 `tool_input`、`guard.py`／`config.py` 載入失敗
  （語法錯、缺檔）與任何未預期的內部錯誤都 exit 2（這一輪不放行）。寫 `tool.log`
  失敗不影響判決。
- **逾時**：Claude Code 對 command hook 的預設逾時是 600 秒，**逾時是非阻斷**
  （工具不被擋，照常走權限流程）。所以守衛自己有 25 秒的時限，到了就 exit 2；
  run 的 `settings.json` 另外明設 `"timeout": 60` 當外層保險（`run.HOOK_TIMEOUT_SECONDS`）。

被擋時 stderr 的理由會原樣回給模型，開頭一定是「這是系統限制」並指出替代路徑
——實測模型被擋之後會換工具再試一次然後放棄，不講清楚它只會在那裡繞。

### 推送憑證隔離（裁決 2026-09-16）

一般 run 的子進程環境清空 `credential.helper`（`GIT_CONFIG_*` 只作用在那個進程，
本機 git 設定沒動）、`GIT_TERMINAL_PROMPT=0`、`GIT_ASKPASS` 指到
`hooks/askpass-deny.*`（永遠 exit 1）。`push` run 的 `fetch`／`push` 明確帶
`-c credential.helper=manager`，不改 remote URL、不存 token。

⚠️ 同一個 Windows 帳號下，決心繞過的對手仍讀得到 Credential Manager——
真正的硬隔離要第二個帳號，已裁定不做（規劃書 §6.4「結構性限制」）。

## 退出碼

| 碼 | 意思 |
|---|---|
| 0 | 正常收工 |
| 1 | 啟動自檢沒過 |
| 2 | 設定檔有問題 |
| 75 | 請立刻重新拉起（維護窗、`restart` 命令）。排程工作看這個碼 |

## 測試

```powershell
.\.venv\Scripts\python.exe -m pytest -q
```

不要指定路徑（`pytest.ini` 的 `testpaths` 含 `runner/tests`，命令列給了路徑會
把另外兩半排除掉）。測試**不會**起真的 `claude`、不會註冊排程工作、
不會連外部 Hub：假的 claude 在 `runner/tests/fake_claude.py`，Hub 走
in-process ASGI。
