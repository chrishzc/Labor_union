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


## 帳號權限：五個 Root 寫入入口

固定同一 main。導覽只向 Root 顯示（`MasterLayout.tsx:106–112`），五條正式 API 各自使用 `require_root`（`account_center.py:74–167`）。以既有正常工作人員帳號及 Root 合法管理流程核對，未操作任何帳號。

| 實際操作 | 固定版證據 |
| --- | --- |
| 建立工作人員帳號 | `AccountManagementPage.tsx:133–144,231–263`；`authentication_session.py:446–510` 先查原收據，正式建帳與收據同交易。正常同名重複輸入無法辨識實際拒絕理由，見下。 |
| 停權／啟用同一個狀態切換 | `AccountManagementPage.tsx:146–154,371–380` 對既有非 Root 帳號取反、帶預期版本；`authentication_session.py:533–558` 停權同交易撤銷工作階段。 |
| 重設密碼 | 畫面確認且至少十字元（`AccountManagementPage.tsx:265–301`），`authentication_session.py:563–589` 只對非 Root 目標，改密碼雜湊、撤銷工作階段與寫受保護收據同交易。 |
| 重設 MFA | `AccountManagementPage.tsx:228,354–362`；`authentication_session.py:623–652` 撤銷因素與既有工作階段、保留同鍵收據，未實測登入後重新綁定。 |
| 強制登出 | `AccountManagementPage.tsx:228,363–370`；`authentication_session.py:594–618` 版本遞增與工作階段撤銷同交易，同鍵先讀收據；未實測舊工作階段失效。 |

**確認缺口：重複帳號已被拒絕，畫面卻建議當成結果未明重試。** 以 Root 重建一個既有非 Root 使用者名稱，是正常表單可達的拒絕路徑。DB 唯一鍵衝突在 `authentication_session.py:483–507` 映射為具體原因，`account_center.py:92–95,195–205` 卻回通用 `admin_account_conflict`，而 `AccountManagementPage.tsx:38–44,115–130` 又把任何 `CONFLICT` 說成「資料已更新，請重新整理後再操作」。實際應提示換一個帳號名稱，不能歸類為舊版本或不明結果。

**確認缺口：清冊刷新不能更新已開抽屜的版本。** 兩個合法 Root 操作頁在同非 Root 帳號上操作，A 已完成狀態變更、B 再送時由 `authentication_session.py:678–687` 明確安全拒絕。B 的抽屜仍保留舊 `commandTarget.user`（`AccountManagementPage.tsx:65,81–88,146–154,225–301`），刷新只換清冊（:98–113,215–221），不會更新該抽屜的操作版本或目標狀態。關閉再開可復原；否則同一抽屜再送仍衝突。不能為了解卡而自動重送或悄悄反轉停權／啟用的意圖。

回歸：隔離帳號透過正常 API 建立後，以 Root 重送同名但不同意圖，驗證 409 具名原因、沒有第二帳號／收據；以兩個合法表單製造並行版本變更並用真 HTTP 回應驗證拒絕後的同頁讀回、重新確認及下一次成功。另保留真正未知結果使用原鍵，以及非 Root 帳號管理被拒絕的反例。未跑瀏覽器、MySQL 或 CI；只存證，不改程式。


## 管理後台：登入、首次設定與登出

固定同一 main。只靜態核對這五個正式操作，未觸碰帳號、驗證器或備份。

| 實際操作 | 固定版核對 |
| --- | --- |
| 首次建立最高管理員 | `main.tsx` 掛載 `FirstRootSetupGate`，`FirstRootSetup.tsx:25–67,91–113` 查 required，再送建立；結果未明時重新查設定狀態而非直接重建。`admin_setup.py:78–127` 限合法同源入口並拒絕已有 Root。只適用已初始化、尚未有 Root 的隔離測試環境。 |
| 帳密驗證後進下一步 | `LoginPage.tsx:203–245` 正式驗證帳密後轉挑戰入口，清除密碼；`admin_auth.py:87–125` 回挑戰而非登入 Session，未驗登入失敗／限流實際畫面。 |
| 驗證並登入 | `LoginPage.tsx:252–319` 先檢查挑戰有效再送；`admin_auth.py:129–145,171–209` 有正常二次驗證與錯誤；`authentication_session.py:966–998` 鎖定及消耗挑戰。未驗過期重開、舊憑證重放等分支。 |
| 確認綁定驗證器 | 可由正常首綁或 Root 重設後再登入到達；`LoginPage.tsx:280–288,434–438` 綁定成功後顯示復原碼，要求重新登入；`authentication_session.py:1077–1132` 綁定和一次性復原碼雜湊同交易完成，不發 Session。另列待重現：服務端提交後才掉線，不能把 UI 重試視作恢復原復原碼，未補做未授權復原機制。 |
| 確認登出 | `MasterLayout.tsx:425–453` 確認後，`App.tsx:217–224` 回登入。正常 `admin_auth.py:293–306` 撤銷並確認；本機清除與伺服器撤銷未確認時的畫面沒有區別，見下。 |

**確認缺口：登出遇網路／儲存失敗仍不告知「伺服器撤銷未確認」。** 正常已登入的承辦點確認登出時，若連線中斷或伺服器寫入回 503，`session_client.ts:289–303` 吞掉失敗並清掉本機狀態，`App.tsx:217–224` 無條件切回登入頁，沒有可見結果區分。清本機是必要行為，不應延後；但 `admin_auth.py:293–306` 及 `authentication_session.py:1200–1221` 的服務端撤銷是另一步，不能以回登入頁當作已完成。這不是已主張可繞過權限，也未驗證任何實際帳號。

隔離回歸分開驗：成功時清本機、回登入且服務端讀回撤銷；正式錯誤時仍清本機、回登入並可見提示撤銷尚未確認，不寫入或顯示任何登入憑證。不得以保留憑證、放寬權限或模擬成功替代。狀態：盤點存證，未跑瀏覽器、MySQL 或 CI。


## 營運報表與月嫂表現：五個操作

固定 main `e4afe4ab21b51fee8996aa3000e7e4839b83a25c`。只讀程式，未跑瀏覽器、MySQL 或 CI。

| 正式入口 | 程式核對 |
| --- | --- |
| 營運報表「重新載入」 | `OperationsReportsWorkspace.tsx:369–379,404–479,552` 清報表快取，使用日期範圍重新查詢，且丟棄已取消或落後的回應；`api/routes/operations_reports.py:70–112` 需要管理員工作階段。 |
| 下載營運報表 XLSX | `OperationsReportsWorkspace.tsx:483–518,552–555` 只有報表就緒且日期一致可下載；`operations_reports.py:115–157` 重查相同範圍並產檔。瀏覽器實際檔案與工作表未驗。 |
| 每週推廣與詢問數值「儲存此週」 | `WeeklyMetricsEditor.tsx:30–64,71–79` 以該週送兩個欄位；`operations_reports.py:331–362` 與 `weekly_report_metrics_service.py:76–105` 驗證星期一及非負值並寫入、讀回。其他週草稿會被清掉，見下。 |
| 月嫂表現切換月／季／年 | `StaffPerformancePanel.tsx:79–87,107–108` 清舊畫面、取消上一筆請求，僅接受最新回應；`operations_reports.py:365–396` 驗證統計期間與管理員權限。 |
| 匯出月嫂表現 XLSX | `StaffPerformancePanel.tsx:97–103,112` 送目前篩選與排行欄位；切換篩選會取消匯出；`staff_performance_client.ts` 檢查檔案格式及版本，`operations_reports.py:399–420` 獨立產檔。未驗下載內容。 |

**確認缺口：儲存其中一週會清掉另一週未送出的輸入。** 管理員選跨兩週的合法日期區間，報表會列出兩週，`week_starts_between` 為區間內每週建立一列。先修改兩列，再按其中一列的「儲存此週」。成功時 `WeeklyMetricsEditor.tsx:48–58,71–79` 只送一週，接著呼叫父元件的 `reloadReport`；`OperationsReportsWorkspace.tsx:369–379,574–577` 切至 loading 並卸載編輯器，重載後 `WeeklyMetricsEditor.tsx:30–37` 以伺服端資料重建所有列。另一列修改沒有送出，未經確認就消失。手動重載也走同一路徑。這不需要造不合法案件或變更權限。

回歸：用正式營運報表入口選兩週並各填一值。儲存甲週後讀回甲週新值、乙週 DB 原值，且乙週未送出的輸入必須仍可見；再儲存乙週並讀回兩週新值。舊版應在乙週輸入仍可見的斷言失敗。手動重載另外驗證保留草稿或先清楚確認放棄；未經使用者提交不得代送乙週。此階段只記錄，不修程式。


## 政府補助報表、月嫂明細與非市民統計：五個操作

固定 main `e4afe4ab21b51fee8996aa3000e7e4839b83a25c`。只讀程式，未跑瀏覽器、MySQL 或 CI。

| 正式入口 | 程式核對 |
| --- | --- |
| 政府補助清單切換季度 | `FinancePage.tsx:596–598` 掛載補助模式工作區；`OperationsReportsWorkspace.tsx:362–367,404–479,547–550` 更新季度並丟棄過時回應。 `subsidy_report_query_client.ts:12–28` 比對回應期間與合計；`finance_reports.py:419–460` 查實際選定年度／季。 |
| 政府補助年度 XLSX | `OperationsReportsWorkspace.tsx:483–518,535–555` 由年度模式與就緒狀態決定匯出；`subsidy_report_export_client.ts:25–50` 送選定年度，檢查 MIME 和非空內容；`finance_reports.py:541–572` 執行年度產檔。未驗 Excel 明細。 |
| 月嫂表現選擇單一月嫂 | `StaffPerformancePanel.tsx:79–87,111,118–120` 更新正式篩選並清舊畫面；`staff_performance_query.py:217–221,240–250,264–271` 回傳選定者，未附全員排名。畫面仍顯示無註記排名，見下。 |
| 月嫂表現「查看明細」 | `StaffPerformancePanel.tsx:48–66,96,120–122` 從已解析的所選列顯示週期、趨勢和案件；讀取無新增 API 或寫入。案件連結的 `?case=` 由 `OrderWorkbenchV2Page.tsx:72–79,112–157` 處理，未以歷史未完成狀態做例子。 |
| 非市民案件統計切換月份 | `WorkbenchCaseStatistics.tsx:44–60,94–101` 以類別和年月季分開快取，依季度限制可選月份，只有期間對上的回應用於統計；`operations_reports.py:45–66` 有管理員依賴並讀 `non_citizen` 分支。 |

**確認缺口：篩到一位月嫂後，排名仍顯示「第 1 名」，卻沒有可比較的月嫂。** 同期兩位正常有工時的月嫂，甲高於乙。不篩選時乙排名較低；選乙後後端只回乙一列，`StaffPerformancePanel.tsx:20–23,59,88–96,118–120` 用該一列重新算排名，正額就會顯示「第 1 名」，排行區仍稱「前 5 名」。工時不用發生任何變動。若產品要比較全體，應沿既有報表資料供同期間母體排名；若只展示個人，單人篩選則不應顯示團體排名。先核對既有報表契約再決定，不把兩種語意混用。

回歸：以正常服務資料在同期間建立兩位工時不同的月嫂。不篩選先斷言乙排第二，再從實際月嫂選單選乙並開明細；乙不可在無母體比較的情況下變成第一，個人原始工時及其他期間資料不改。正例仍保留全員排名，負例包含無資料不顯示虛構排名。只存證，未修改程式。

## 查重用：不修與暫留的判定

| 識別 | 判定 | 重開條件 |
| --- | --- | --- |
| OPS-STORAGE-RETIRED-PAGE | **排除。** `StorageManagementPage` 已由 `d02557d9` 自正式導航退役；原容量錯誤文案不在使用路徑。不影響仍在用的備份排程頁。 | App／正式導航重新提供此頁，或同一 parser 被現行入口引用。 |
| REPORT-PERFORMANCE-PROD-500-CAUSE | **實際 500 已確認，確切來源未定位。** 已在 #540 的 `2faaff8`、`d5eccbf` 對兩個明確計價例外保留報表及補追蹤資訊。不得把缺表、排班血緣不明或單筆工時假設當作這次已定位的根因，也不得吞掉所有例外。 | 有可信追蹤日誌或以合法資料流程重現該具體原因，且可在不假造歸屬／工時下驗證。 |
| OPS-BACKUP-SCHEDULE-STALE | **已由 #540 `7c06930` 實作；定向 Vitest 通過，CI 待完。** 重讀是查詢，不會保存或執行備份。同類線索不另開。 | 最新固定修正版仍在合法兩頁版本衝突測試失敗。 |


## 地端驗收回補（2026-12-11）

- 原版 `d1905d8` 的隔離 Chrome/MySQL 驗收觸發週報 A→B→A 未存資料被捨棄。現有測試只驗同一次查詢內儲存 B 後保留 A，未經日期欄位離焦和切到完全不同的週次。切換查詢範圍是一個唯讀操作，保留畫面工作階段內各週草稿，不開捨棄對話；手動重新載入和真正離頁仍遵守原有防呆。新增真實元件操作測試，跨不相交期間斷言 A 值仍在且零儲存請求。
- 原版在篩選全體、只有一位有效月嫂（1 案／16 小時／5,600 元）時錯列第 1 名。原測試只驗明確選一名月嫂，未驗全體包含無有效服務的人列。圖表／比較欄／個人抽屜與 Excel 依指標至少需要兩個正數可比較值；保留統計數值與足夠有效對象時的排名。新增隔離前端測試與實際 HTTP 匯出 XLSX 斷言；匯出測試使用可控來源事實，不等於 MySQL 或瀏覽器重驗。
- 未取得使用者原現場查詢 500 的 traceback；本次沒有重開該根因。Windows 平台排程未實跑，不動正式資料。
