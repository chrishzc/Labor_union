# LINE 常見問答題庫 Production 匯入操作手冊

## 用途與邊界

本手冊供 production 或 production-like 測試環境首次建立獨立資料庫時，將 repository 內建的 54 題 LINE 常見 QA 匯入正式 Knowledge catalog。UI 與 CLI 都只補缺少的題目，不覆寫既有人工修訂；內建標示啟用且仍為原始 v1 草稿的題目會發布並建立索引工作。

本操作不修改 schema、不啟動 Knowledge worker、不部署服務，也不直接呼叫 LINE provider。需要 release／cutover plan、backup 與 terminal receipt 時使用 CLI；一般獨立主機首次補齊可使用受權限保護的管理端按鈕。

## 前置條件

- 使用與目標服務相同的程式版本及 `.env`。
- `APP_ENV`、`DB_HOST`、`DB_DATABASE` 必須明確設定；`--target-database` 必須與 `DB_DATABASE` 完全相同。
- 資料庫已套用 current Knowledge schema。
- 指定的 `--actor-username` 必須是資料庫內已啟用的管理員，操作會以其 ID 保存 audit／publisher lineage。
- Apply 前必須完成該目標資料庫的 MySQL／MariaDB dump；dump header 必須可辨識目標 database。
- plan、backup 與 terminal receipt 應保存於受控、非公開的位置；不得包含密碼或連線密鑰。

## 1. 從管理端一鍵匯入

1. 登入管理端，進入「LINE 常見問答 → 常見問答題庫」。
2. 先確認目標環境，再按「匯入／補齊內建 54 題」。按下即送出，不另跳確認視窗；只補缺，不覆寫既有人工修訂。
3. 等畫面重新載入，確認總數、本次補入數與發布數。
4. 核對本次發布的正式版本。聊天室 Reply 使用已發布答案，不等待搜尋索引。另在同一頁以「問答搜尋資料」核對索引狀態。

操作帳號必須同時具有 Knowledge 管理、發布與重建索引權限。重複執行是安全的：已存在的題目會跳過，人工修訂不會被內建內容覆寫；若沒有可發布的新草稿，也不會建立多餘的索引工作。

## 2. CLI：產生零寫入計畫

以下命令會連線唯讀檢查 target、schema、actor 與既有題庫，但不寫入資料庫：

```powershell
.venv\Scripts\python.exe -m scripts.import_builtin_knowledge_catalog `
  --dry-run `
  --target-database <DB_DATABASE> `
  --actor-username <管理員帳號> `
  --receipt-path scratch\knowledge-catalog\plan.json
```

執行者必須確認輸出：

- `catalog_count` 應為 54，`enabled_count` 應為 40。
- 新資料庫通常是 `missing_count=54`、`publish_candidate_count=40`。
- `preserved_modified_count` 非 0 代表已有人工修訂；這些題目會保留且不自動發布。
- `target_database`、`target_server`、`actor_username` 必須符合本次核准範圍。

## 3. CLI：Apply

先依既有資料庫備份程序產生 `<backup.sql>`，再執行：

```powershell
.venv\Scripts\python.exe -m scripts.import_builtin_knowledge_catalog `
  --apply `
  --target-database <DB_DATABASE> `
  --actor-username <管理員帳號> `
  --confirm-apply "IMPORT BUILTIN QA INTO <DB_DATABASE>" `
  --plan-receipt scratch\knowledge-catalog\plan.json `
  --backup-receipt <backup.sql> `
  --receipt-path scratch\knowledge-catalog\apply.json
```

Apply 前工具會重新讀取 source 與 target；題庫檔案、資料庫狀態、server identity、actor 或 environment 與 plan 不一致時會停止且不開始匯入。成功 receipt 的 `receipt_status` 必須是 `committed`。

匯入與初始發布是兩個可恢復階段：如果題目已補入但發布階段失敗，不可手動刪除資料；修正原因後重新產生 plan，再重跑同一工具。已存在題目會被跳過，仍為原始 v1 draft 的 enabled 題目可繼續發布。

## 4. 正式發布驗收與搜尋索引讀回

Apply 成功且 `published_count` 大於 0 時，receipt 會包含 `index_job_id`。以該 ID 查核這次 Knowledge worker 工作與索引版本；`READY` 只證明搜尋索引可用，不是 LINE 聊天室 Reply 的發布或生效條件。

驗收項目：

1. 初次空庫匯入後，管理端「常見問答題庫」顯示 54 題。
2. 初次空庫匯入應有 40 題「已發布」；14 題維持不可自動回答狀態。
3. 透過受權限保護的[正式題庫讀取](../../.arch-map/requirements/29_LINE服務說明、客服互動與選單角色正式規格.md#41-共用問答與聊天室版面)核對該題發布版本。在已發布分類點該題，聊天室 Reply 只回一則與正式答案逐字一致的純文字。未發布的題目不得回草稿；既存正式版仍生效時，須回該正式版。
4. 若有索引工作，獨立記錄該次索引的終態。不得以搜尋索引狀態或舊公開問答 API 替代正式答案驗收。
5. 保留 plan、backup、apply receipt 與驗收結果，供本次 production 測試追溯。

## 失敗與停止條件

- schema incomplete、actor 不存在／停用、target 不一致：停止，先修正環境。
- plan drift：重新 dry-run 及人工確認，不得沿用舊 plan。
- `preserved_modified_count` 超出預期：停止並由 Knowledge owner 審核，不得強制覆寫。
- worker 或 index failed：題庫資料不回滾。依工作回執處理搜尋索引失敗；不得宣稱本次索引可用。LINE 聊天室 Reply 仍依正式版本獨立驗收。
- 需要回復時，透過正式 Knowledge retire 流程停用已發布題目並保留歷程；不得直接刪除 Knowledge tables 或 revisions。
