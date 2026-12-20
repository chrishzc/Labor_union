# Global Entry Point Governance

## 1. 文件邊界與所有權

- 狀態：`current-spec`
- Owner：Global Entry Point / Shell Governance
- 單一負責範圍：管理端 React 正式導航／render 路由、相容 hash alias、已停用 API（410 Gone）邊界、本機標準開發入口與本機資料庫維護腳本契約。
- 關聯引用：見 [Global 共同契約](00_Global_共同契約.md)、[Global Deployment 與治理](18_Global_Deployment與治理正式規格.md)、[案件與月嫂整合名冊正式規格](33_案件與月嫂整合名冊正式規格.md)

## 2. 管理端 React 正式入口

管理端唯一前端為 `ui_react/`。對同一個 page identity，必須同時找到以下兩處；只找到導航或只找到 render 分支，均視為 registry drift：

1. `ui_react/src/components/MasterLayout.tsx` 宣告可達 navigation entry；
2. `ui_react/src/App.tsx` 對相同 page identity 具備 render branch。

### 2.1 現行導航與頁面清冊

- `order-workbench-v2`
- `scheduling`
- `staff`
- `clients`（`#data-browser`、`#databrowser`、`#client-roster` alias 均解析至此頁，使用 `ClientRegistryPage`）
- `data-import`
- `reports`
- `line-management` — LINE 營運（身分與授權、案件群組）
- `line-notifications` — [通知與發送及範本分類](17A_LINE_Gateway_Inbox與通知投遞正式規格.md#5-rich-menu通知文案編輯與表格圖片)
- `line-interface` — LINE 介面設定（圖文選單、表單、LINE 流程圖、引導動作）。引導動作分頁可用 `#line-interface?tab=guidance` 直接開啟。
- `line-faq` — LINE 常見問答（題庫、聊天室版面）
- `finance`
- `accounting-parameters`
- `payment-reminder-settings` — 帳務通知排程與通知條件
- `database-backup` — 每日備份時間與狀態（owner 為 [單機 Docker MySQL Fresh 初始化與維護復原](10A_單機Docker_MySQL_Fresh初始化與維護復原規格.md)）
- `account-management`
- `contract-templates`

### 2.2 相容 Deep Link 解析規則

- `#line-ai`／`#line-ai-events` → `line-faq`；`#line-llm`／`#line-llm-settings` 退役，沿未知 hash 規則。
- `#line-studio`／`#line-liff-studio` → `line-interface` 表單分頁。
- `#line-management?tab=push_queue|richmenu|message_flow|liff` → 依責任導向 `line-notifications` 或 `line-interface`。
- 舊 `#line`、`#line-management`、`#line-notifications` 的 `tab=delivery` 改由桌面「通知事項」承接。具合法單筆識別者沿原查詢權限核對；無法定位者顯示指引。獨立寄送與異常分頁及批次結清入口退役。
- `#finance?tab=payment-destination` → 導向 `finance` 每月帳務。
- 排班的 `leave_sub` 分頁與開工、延期、局部代班需求的 `#scheduling?tab=coordination&case_no=<case>&request=<id>` 連結不開啟代班工作面。需求類型與案件由服務端授權查詢結果判定，不以 query string 推測。能確認原案件且具權限時導向 [案件人力配置](31_MultiCaregiver_Admin_UI正式規格.md#case-staffing)；無法確認案件或無權限時沿現行查詢與授權規則顯示阻擋，不自動建立、續辦或提交需求。服務中換人連結仍依其原案件入口處理。
- 已移除側欄入口之未知或 retired hash（包含 `#anomalies`、`#storage-management`、`#file-settings`、`#historical-service-accounting`、`#line-security`、`#order-tracker`、`#orders`、`#system-status`）：沿用 App 未知 hash 預設規則顯示待辦看板，不建立替代獨立頁面。
- `system-status` 雖無獨立頁面，仍保留右上角 shell 狀態指示器與 `GET /api/v1/system/status/performance-snapshot` 唯讀 Query。

## 3. API 與 CLI 入口治理與已停用契約

### 3.1 入口保留判斷基準

API endpoint 與 operator CLI 不得僅因前端無 static caller 即刪除，必須逐一確認 current owner、public／operator contract、replacement、實際 callers 與 focused readback。

### 3.2 已停用／移除之端點與替代邊界

依各條區分：明定 `410 Gone` 的停用入口仍按原契約回應；明定自路由與 OpenAPI 移除的入口，不應拿 `410` 當作驗收結果。保留或替代入口只依各條明載的範圍。

- **銀行無案件人工新增**：`POST /api/v1/finance-import/statements/manual` 經認證後固定回 typed 410；案件手動補登改用案件抽屜正式補登入口。既有備查紀錄另保留 `GET /api/v1/finance-import/statements/manual/export` 唯讀下載。
- **政府補助舊逐案入口**：改用 `/api/v1/government-subsidy/periods` 月／季／年整期核銷；原 claim planning／submission／approval、逐案 receipt、`/api/v1/government-subsidy/overpayments/offset/{preview,apply}` 與逐案 advance settlement POST 端點回 410，durable worker 拒絕建立舊命令。歷史未清案件仍可依既有合法條件新增抵扣，沿用 `POST /api/v1/government-subsidy/overpayments/disposition/{preview,apply}`；不恢復舊 `/offset` 入口或政府溢付款退回。歷史 Query 與原交易沖正保留。
- **舊帳戶維護端點**：`/api/v1/client-finance/payment-destination`（GET、`/preview`、`/apply`）已自路由與 OpenAPI 移除。
- **LINE 簽署提醒**。`/api/v1/orders/{case_no}/contract-external-signing` 下的 `POST /reminders`、`POST /staff-segments/{segment_id}/reminders` 及 `GET /staff-segments/{segment_id}/reminder-readiness` 自路由與 OpenAPI 移除。工會人員在 LINE 官方帳號聊天後台手動選用範本，送交記錄與簽回確認繼續使用既有工會系統入口。
- **LINE 契約下載通知**。`/api/v1/orders/{case_no}/contract-signing` 下的 `POST /client/send` 及 `POST /staff-segments/{segment_id}/send` 自路由與 OpenAPI 移除。歷史文件的授權下載、簽回與人工證據入口繼續沿用。
- **客戶確認包履歷下載退役**。舊入口 `GET /api/v1/matching-confirmation-files/{token}`、`GET /line-matching-resume` 與 `POST /api/v1/line/matching-resume/download` 均回 410。客戶月嫂資訊的替代入口依[月嫂個人網頁規格](35_月嫂個人網頁與照片審核發布正式規格.md#23-客戶個人網頁staff-web-03)，確認包組合依[媒合規格](02A_媒合候選池與客戶決定及通勤規格.md#32-客戶推薦確認手動更正與服務前整案換人r-04)。
- **Data Browser 原始資料表端點**：僅依名冊契約保留 `GET /api/v1/admin/data-browser/sources/{source_id}` 之 authenticated bounded archive Query；移除 `GET /api/v1/admin/data-browser/{table}` raw table metadata 與 generic PATCH／source-correction 路由。
- **非市民歷史補登**：移除表單與 `POST /api/v1/admin/registration-applications/manual-non-citizen/check`，手動建案只接受後端正式配號的新案。既有案件及虛擬帳號對照保留。
- **HCM 修正版工作簿端點**：移除 `/api/v1/case-import/hcm/resubmissions/{preview|apply}` 與頁面入口；保留 `/hcm/reviews`、單筆 Query、逐欄略過、一般 workbook intake 與既有 outbox／證據。
- **管理員通知對象設定**：移除 `line-security` 頁與 mutation；管理員系統狀態顯示於 `line-mobile-admin?target=staff_review` 頂端唯讀卡片，歷史 target 查詢保留。
- **公開 LINE FAQ／AI 問答退役**：既有 `/line-service-help` 及舊 LIFF target 只回 410 聊天室指引；舊公開 `/api/v1/line/service-help/{faq,ask}` 回 typed 410。模型設定路由不再掛載；舊 LIFF 問答來源的新回饋預覽／送出回 410，不影響其他回饋或既有紀錄。後台正式題庫讀回移至受權限保護的 `GET /api/v1/line/faq-layout/published-questions`；不影響其他 LIFF 表單、LINE 引導動作或已保存歷史。
- **LINE 加入好友歡迎訊息設定**：`GET /api/v1/line/onboarding`、`POST /api/v1/line/onboarding/preview` 與 `PUT /api/v1/line/onboarding` 原契約為 typed `410 Gone`；目前實作未註冊路由且回 `404`。此為尚待裁決的契約差異，不以文件勘誤視為取消舊相容承諾；加入好友歡迎訊息改由 LINE 官方帳號後台設定，通知工作台與公版目錄不再列管歡迎詞。
- **LINE 客服工單退役**。舊客服工單摘要、列表、明細、客服提醒、客服回覆與行動客服 API 回 `410 Gone`。切換結案保留原授權。
- **客戶資料與訂單異動申請退役**。自路由移除舊客戶表單頁面（`/line-profile-guard`、`/line-profile-update`、`/line-order-update`）及送審、查詢、審核 API（`/api/v1/line/client-profile/*`、`/api/v1/client-profile/requests*`、`/api/v1/line/mobile-admin/client-profile/requests*`、`/api/v1/line/order-change/{query,preview,requests}`、`/api/v1/orders/change-requests*`）。舊 `POST /api/v1/line/order-change/apply` 已移除且不列於 OpenAPI，維持路由未命中的原生 `404 Not Found`，不再由舊 API 回傳 `410` 指引；替代方式仍是在 LINE 聊天室留言。
- **歷史服務天數與檔案／異常頁面**：獨立「歷史天數確認」管理端 UI（`ClientRegistryDetailEditor`、`AccountingParametersDrawer` 中的「調整歷史訂單服務天數」／`HistoricalServiceAccountingWorkbench` 及 `HistoricalServiceAccountingPage`）與 `POST /api/v1/orders/{case_no}/historical-service-accounting/{preview,apply}` 自介面、路由與 OpenAPI 移除；單月嫂未排班的歷史天數／時數更正改由 `OrderTerms`（「目前訂單條件」）承接，多月嫂排班與服務歸屬改由「更正排班與薪資」（排班日曆 `/api/v1/orders/{case_no}/historical-service-accounting/attribution/{preview,apply}`）承接。後端仍保留 `GET /api/v1/orders/{case_no}/historical-service-accounting`、`/precision-restart/*`、既有已採用資料讀回、30 天排程清理（`run_automatic_retention_cycle`）與資料。

- **請假送件與代班待辦入口**。排班頁移除「代班待辦」分頁及其中的歷史請假畫面，桌面與行動通知不提供開工、延期衝突或局部代班待辦續辦入口。`staff_leave_apply` 連結顯示雙方合意延期指引。月嫂直送 `POST /api/v1/line/staff-self-service/leave-results/submit` 及雙邊確認 `/api/v1/line/staff-self-service/leave-requests/{id}/confirm` 回 `410 Gone`。工會端原服務開始 `dates` 動作的局部代班分支拒絕新提交並回 `410 Gone`。歷史記錄及成功操作收據保留唯讀與原鍵讀回，不恢復請假或代班續辦流程。正常開工、合意延期與服務中換人依 [Scheduling](02_Assignments_Scheduling_Domain.md#service-start-and-substitution) 各自契約處理，管理員排班由 [案件人力配置](31_MultiCaregiver_Admin_UI正式規格.md#case-staffing) 承接。
- **手動帳務 LINE Push 入口退役**：帳務通知僅保留「繳款提醒排程」（`GET/PUT /api/v1/line/payment-overdue-reminders/schedule`）及無 LINE Push 的「入帳通知待辦」（`GET /api/v1/line/payment-overdue-reminders/receipts`、`POST /api/v1/line/payment-overdue-reminders/receipts/send`）。舊桌面手動逾期提醒 `POST /api/v1/line/payment-overdue-reminders/send`、`POST /api/v1/line/payment-overdue-reminders/cases/send` 已移除且不列於 OpenAPI，維持原生 `404 Not Found`，不建立通知工作。行動端手動催繳（`POST /api/v1/line/mobile-admin/payment-overdue-reminders`、`POST .../send`、`POST /api/v1/line/mobile-admin/deposit-payments/remind`）與手動取消結算通知（`GET /api/v1/line/payment-overdue-reminders/cancellation-notices/{case_no}`、`POST .../{case_no}/send`）仍回傳 `410 Gone`；不恢復對應管理端 UI。

### 3.3 Windows 本機資料庫維護入口

- `initialize_nas_schema.bat`：僅執行備份後的 candidate 安全升級，不委派 fresh／reset（低階 Python／Unix `.sh` 仍保留供單機空庫／disposable 環境初始化）。
- `backup_nas_database.bat` 與 `restore_nas_database.bat`：提供明確備份／還原操作。
- `GET /api/v1/system/database-backup` 與 `PUT /api/v1/system/database-backup/schedule`：限已認證管理員查閱狀態與設定每日備份時間，不提供 reset、SQL 執行、備份下載或網頁復原。

## 4. Standard local runtime

標準本機管理端固定為：

1. FastAPI `127.0.0.1:8000`
2. React/Vite `127.0.0.1:5173/admin/`

`scripts/launchers/start_local_development.bat` 與 `.sh` 僅啟動 FastAPI 與 React/Vite（透過 relative `/api` proxy 連線）。`--dry-run` 僅檢查 current dependencies；`--smoke-test` 僅啟動 owned FastAPI＋React 執行 GET-only readiness 後清理。

## 5. 驗收標準

管理端入口的最低充分驗證為：

- `MasterLayout.tsx` navigation identity 存在；
- `App.tsx` render branch 存在；
- page module 可被 TypeScript build／test 載入；
- 直接相關 typed API client 與 focused UI test 通過；
- 明定停用的端點回預期的 typed `410`；明定自路由與 OpenAPI 移除的端點，驗證不再註冊於兩者。兩類皆不得造成寫入副作用。

| S 情境與前提 | T 任務 | A 操作 | R 可判定結果 |
|---|---|---|---|
| 有排班權限，並持有開工或延期衝突的代班待辦連結 | 從原案件處理排班 | 開啟排班頁、`leave_sub` 或指定案件及需求的 `coordination` 連結；再以無權限與無法確認案件驗證 | 排班頁不顯示代班待辦及歷史請假畫面。合法案件導向原案人力配置，其餘顯示阻擋，開頁零寫入，不恢復待辦或自動提交 |
