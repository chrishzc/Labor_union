# 資料匯入、報表與維運：操作掃描存證

第 1 輪第 4 批，固定 main `e4afe4ab21b51fee8996aa3000e7e4839b83a25c`。只有程式碼核對，未跑瀏覽器、Windows 工作排程器、MySQL 或 CI。未碰正式資料，也未修改程式。

| 實際入口 | 固定版核對 |
| --- | --- |
| 批次資料匯入 → HCM 案件 → 匯入 | `DataImportPage.tsx:179–205,410–413` 讀一次檔、正式預檢、確認 digest 與 preview fingerprint，再 Apply；`hcm_import.py:118–153` 預檢及提交分開，提交沿原鍵。檔案切換有 generation guard；未實測重開。 |
| 批次資料匯入 → 客戶 BeClass → 匯入 | 同一頁送不同 multipart 預檢，`client_beclass_import.py:34–70` 明確走 manual pairing；有待配對列時畫面顯示配對介面，不自動 Apply。套用沿正式指紋及使用者配對結果；未實測讀回。 |
| 批次資料匯入 → 月嫂歷史資料 → 匯入 | 打開現行頁籤，選正常大小 XLSX，preview + apply。已確認錯誤信封丟棄具體原因及原結果待確認語意，見下。這是月嫂資料工具，不是退役的歷史訂單匯入。 |
| 每月帳務 → 進階查詢 → 下載每月摘要 Excel | `FinanceMonthlyAccounting.tsx:327–346,354` 依已查詢區間及目前到期／實收口徑下載；無可歸屬現金資料時停用。`finance_statement_workspace.py:180–240` 重新依同參數查正式報表並回傳 XLSX。與上輪會計十欄版是不同入口、不同 API。未實測檔案內容。 |
| 資料庫備份 → 啟用每日備份／儲存時間 | `DatabaseBackupPage.tsx:25–33,58–63` 需 NAS 可用並送當前版本，成功更新畫面；`database_backup.py:45–55` 經實際管理員身分及版本錯誤合約；`nas_database_maintenance.py:1459–1491` 檢查版本、平台、寫入位置，設定排程後保存。只核入口；未變更平台排程或產生備份。 |

## 確認缺口：月嫂歷史匯入遺失錯誤種類與續查選項

1. 錯選另一份可讀 XLSX 是合法操作，不需造不可能的案件狀態。若工作表沒有唯一符合月嫂欄位，`staff_historical_workbook.py:54–60` 明確丟 `staff_historical_sheet_contract_not_unique`。但 `api/routes/staff_historical_workbook.py:48–53` 回舊式 `detail.code`，且 `api/exception_handlers/typed_errors.py:278–302` 的允許表未含該 code，正式 HTTP 變成通用錯誤。前端 `staff_historical_workbook/errors.ts:46–57` 也只依 422 顯示未通過預檢，承辦無法區分工作表與其他驗證問題。
2. 同一合法檔案由兩位管理員匯入，`DataImportPage.tsx:116–122,199–205` 為月嫂檔案以 digest 產生同一鍵。若第一筆仍持鎖，第二筆等待超過 repository 的 5 秒上限，採納服務回 `staff_historical_workbook_lock_timeout`；同一個全域 fallback 會換成通用 503，沒有 Retry-After 時 retryable 為 false。mapper 原碼的 `_lock_timeout` 分支因此進不去，`DataImportPage.tsx:38–46,237–245` 也不會進同鍵續查。這不是已證實重複入帳；問題是 UI 誤把尚未確認當一般失敗，和 503 文案所說的原操作續查不一致。

修復時先用具名業務錯誤回正式信封，再讓生產 mapper 保留已知錯誤原因及 lock timeout 的待確認語意；不得把所有 422 當可重試。隔離驗收：錯工作簿得到明確工作表原因且零 Apply；同鍵持鎖時可保留原鍵續查，釋鎖後讀到原收據且不重複採納；正常合法檔案仍可依原流程匯入。測試用同回合真 HTTP 回應，不用手填已被全域邊界消去的 code。完整驗證待修復階段執行。
