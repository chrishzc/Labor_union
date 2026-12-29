# Contract Signing、月嫂與客戶簽約完成及正常驗收資料鏈正式規格

## 1. 文件邊界與所有權

- 狀態：`current-spec`
- Owner：Contract Signing Integration（`domains/contract_signing/`、`subsystems/contract_signing/`）
- 單一負責範圍：契約 Excel 模板上傳與欄位映射版本管理（`CTM-01～06`）、兩類契約現行欄位投影與瀏覽器 A4 列印、送交外部平台交接記錄、分開文件簽回與完整集合完約、本機測試手動跳過門禁（`testing_skip_allowed`）、`precontract_service_commitment` 守恆與 execution conversion，以及簽約前 Scheduling 檔期衝突檢核（`signing_blockers`）。
- 關聯引用：見 [Global 共同契約](00_Global_共同契約.md)、[Orders Domain](01_Orders_Domain.md)、[Assignments / Scheduling Domain](02_Assignments_Scheduling_Domain.md)、[Payroll Domain](03_Payroll_Domain.md)、[Client Finance Domain](04_Client_Finance_Domain.md)、[Global Migration 與 Cutover Subsystem](10_Global_保留資料Migration與Cutover_Subsystem.md)、[External Integration / Access Control](17_External_Integration_LINE_Access正式規格.md)、[Case Import 與非市民待審](17B_Case_Import與非市民Redis待審正式規格.md)、[LINE 客服與月嫂自助服務](20_LINE客服與月嫂自助服務正式規格.md)、[Controlled File Storage 正式規格](30_Controlled_File_Storage正式規格.md)、[案件與月嫂整合名冊](33_案件與月嫂整合名冊正式規格.md)。

## 2. 核心架構、SSOT 與狀態機

```text
完整案件／服務條件保存 → 自動計算訂金與各期客戶應付（可先核銷）
月嫂承接意願 → 客戶接受推薦方案 → 齊備確認服務日期後自動鎖定 waiting-deposit 檔期
→ 契約瀏覽器列印（可另存為 PDF）→ 人員送交外部簽署平台並在工會系統記錄送交
→ 分別上傳回收全部月嫂與客戶已簽署 PDF（或本機受控 TEST-ONLY 跳過）
→ 歸檔人員已確認的簽署 PDF，同一交易記錄 Orders contract_completed
→（訂金已核銷使訂單成立 AND contract_completed AND commitment_ready）
→ commitment exact conversion → execution assignment／schedule
```

上圖描述簽署及承諾轉換的作業順序。一般案件的自動首排依 [Scheduling §3.3](02_Assignments_Scheduling_Domain.md#service-start-and-substitution) 僅以訂金義務已滿足觸發，可在完約或服務承諾建立前先保存原案正式班表。此作業不建立簽署、客戶同意或完約事實。歸檔亦不以上圖順序為前置條件。送交紀錄只供追蹤；沒有送交紀錄時，人員仍可從回收區直接歸檔已簽 PDF，依 §3.4 取得完約結果。

### 2.1 分責與 SSOT

| Owner | Root facts／責任 | 不擁有 |
|---|---|---|
| Contract Signing | `template-catalog/` 核准版本、不可變 `contract_document_version`（opaque controlled-file reference + digest）、`contract_signing_event`、外部交接 receipt、歷史契約寄送 access grant | Orders status、應收金額、execution schedule、LINE delivery 結果 |
| Scheduling Commitment | `precontract_service_commitment` 與服務日、`waiting-deposit` 自動鎖定與 exact conversion、正式排班／occupancy | 契約文件、應收、LINE |
| Client Finance | 訂金／第一二期應付／到期日與專屬虛擬帳號（`CLIENT_DEPOSIT_BANK_CODE` + 本案虛擬帳號） | 簽署證據、Orders status |
| Orders | `contract_completed` 事件、`contract_identity`、訂單生命週期 | 外部簽署檔案、assignment 日 |
| LINE Integration | 身分綁定、committed delivery task 與試送狀態 | 契約完成或 Orders 成立條件 |

- **嚴格分離原則**：訂金核銷（`訂單成立`）、簽約完成（`contract_completed`）、commitment 成立與 execution conversion 為四個正交事實。簽約完成以人員回收並確認客戶及所有現行月嫂的簽署文件為準。訊息發送、送達、LINE 回覆、檔案下載及瀏覽器列印均不構成簽署完成。
- **統一用詞**：介面與流程區分「**所有月嫂簽約完成**」與「**客戶簽約完成**」；`commitment` 為內部人員與精確服務日記錄，不得作為額外人工簽約關卡；應收一律於資料齊全時由系統自動同步（資料缺漏顯示「待確認」，不另設「建立付款義務」操作）。
- **雙方簽約完成作為通知前提**：客戶與所有月嫂皆完成簽約（Orders `contract_completed` 且 `contract_identity` 吻合現行契約）始可發送訂金繳費提醒與各期逾期待辦；未完成前不阻擋各期應付計算、到期日確定或合法銀行核銷。
- **非市民契約**：完全接受 [Case Import 與非市民待審](17B_Case_Import與非市民Redis待審正式規格.md) 之 `A＋民國年＋3碼流水號`、非市民自費政策與 5 天訂金／專屬虛擬帳號（禁止套用一般 9 碼公式或要求 HCM 來源）。

### 2.2 `waiting-deposit` 自動保留與代班例外

- **自動鎖定等待檔期**：客戶接受推薦方案（M3 `accepted` decision 不等於完成簽約或排班）與 Orders `confirmed_service_dates` 雙條件齊備時，後到條件的 Apply 在同一 outer UoW 借用 Scheduling writer 取得 `waiting-deposit` 檔期鎖（先鎖 staff occupancy mutex，再鎖 Orders／Matching；日期解析沿單月嫂原詢問區間與多月嫂明確分段，衝突回 typed error 全筆 rollback；不另設獨立「保留月嫂檔期」按鈕）。
- **服務中代班文件例外**：已有 assignment-owned 實際服務日後發生代班屬 Scheduling substitution lineage，不重開整案簽約；人員可選填 `substitution_supplement` 補充證據（archive 不可用亦不阻擋代班與薪資，文件本身不能改變金額或日期）。

## 3. 公開契約與流程

<a id="contract-template-versioning"></a>

### 3.1 契約 Excel 模板與欄位映射版本管理（`CTM-01～06`） ^contract-template-versioning

- **`CTM-01`（受控上傳）**：`system_admin` 於「稽核與系統 → 契約模板管理」上傳 `.xlsx`、選工作表並檢視文字、欄寬、列高、字級、邊框、合併格及內嵌 PNG／JPEG（伺服器重驗；拒絕巨集、外部連結與圖表；非映射公式轉固定值）。
- **`CTM-02／03`（映射與零寫入示範預覽）**：映射僅可對應兩類契約既有 typed owner 欄位（合併格僅綁左上角）；預設可選擇「沿用目前版本映射」（超界／落在合併格內部須明確調整或捨棄後方可保存），缺少必填來源或重複位置即拒絕。示範套值 Preview 使用明示虛構資料（含銀行代碼設定），零寫入且不讀真實案件。
- **`CTM-04／05／06`（不可變版本存儲）**：原始 `.xlsx` bytes 與已驗證映射保存於契約 archive `template-catalog/`（以檔案鎖、`expected_catalog_version`、actor、idempotency key 原子更新目錄 head，不進入案件 DB 交易）；保存與啟用分離，啟用僅影響後續新產製版本，已產生／簽回文件維持讀取當次不可變模板摘要。

<a id="contract-current-projection-print"></a>

### 3.2 目前資料投影、缺值提醒與瀏覽器 A4 列印 ^contract-current-projection-print

- **預覽／列印不依賴業務進度**：訂單資訊－1、訂單資訊－2、每週服務時間、客戶契約與個人服務人員契約直接投影目前系統有效資料（HCM／BeClass 有效更正及目前方案）。
  - 預覽、下載或列印均**不以同意、accepted plan、簽約工作、付款、正式排班或開工為前提**。下列列印端點仍須登入。
  - **欄位狀態與休假公式**：缺值回傳 `missing | optional_empty | not_applicable` 提醒而不列技術 blocker；服務方式為「無休」或空白一律按「連續服務」推導預期日期、結束日與分期金額（已選休假星期與自訂休假維持有效；無法辨識非空值保留提醒）。多月嫂案個人契約僅列該人員各自區段與薪資（嚴禁跨人複製或顯示全案總額）。
  - **客戶契約關鍵欄位映射**：D29／B25 讀取 Client Finance 客戶時薪（不讀月嫂時薪）；C34／C35／C36 分別顯示訂金／第一期／第二期**預計繳款日**（C37 樓層費同訂金日；嚴禁寫入實際入帳日）；D36 固定顯示「`(CLIENT_DEPOSIT_BANK_CODE) 本案虛擬帳號`」（例如 `(807) 99781699...`）。
- **瀏覽器列印（零寫入）**：
  - Endpoints：`GET /api/v1/orders/{case_no}/contract-signing/client/print` 與 `GET /api/v1/orders/{case_no}/contract-signing/staff-segments/{segment_id}/print`（authenticated、不快取 HTML）。
  - 版面契約：A4 直向、8 mm 頁邊、194 mm 內容寬，等待字型載入後呈現完整條文與套值（維持合併格比例，避免列內斷頁）；列印不建檔案版本、receipt 或簽署狀態。
- **`preparing` 準備查詢**：`GET /api/v1/orders/{case_no}/contract-external-signing` 於尚無簽約工作時回傳 `HTTP 200`（`state=preparing`、`staff_segments` 與 `documents`），零虛構 session（案件不存在回 404）。

### 3.3 檔期衝突檢核、送交記錄與官方帳號提醒

- **簽約前檔期衝突檢核**：契約工作區 Query 即時投影 Scheduling canonical 占用、等待檔期鎖與不可服務期間，存在 hard conflict 時回傳 typed `signing_blockers`（提示「更換推薦月嫂／調整服務日期」並停用送交）；送交命令在 UoW fresh-read 遭遇衝突固定回 `signing_staff_occupancy_conflict` 或 `signing_service_dates_unavailable`（零寫入；同案既有 waiting lock 不自相衝突，buffer 僅警示）。
- **登錄簽約日期**：管理員可登錄或更新簽約日期，媒合日期不一致不阻擋此欄位登錄；契約生成及實際送簽仍依各自資格與 [簽約前同人服務日期對齊](02A_媒合候選池與客戶決定及通勤規格.md#3-公開契約與流程) 守門。尚未完約歸檔且存在已登錄日期時，介面提供獨立的「清除簽約日期」操作，送出空日期且不連動訂金應繳日；空白日期不得用一般儲存動作送出。儲存或清除成功均重新讀取案件狀態，不以訂金應繳日是否異動為條件。
- **瀏覽器列印與送交記錄**：
  - 工作台以「瀏覽器列印」提供未簽契約，可在列印視窗另存為 PDF，再由工會人員交第三方平台簽署。工作台不提供重新產生或直接下載契約的按鈕。
  - 「記錄已送交簽署平台」核對現行簽約條件並保存交接，不產製未簽 PDF，也不以 LINE 綁定為前置。缺少簽約工作時，保存案件層級 receipt（`session_id=null, version=0, matching_plan_id`）。已有工作時沿用既有交接與重複記錄規則。
  - 送交紀錄供人員追蹤。已簽 PDF 可從回收區直接上傳。
- **簽署提醒**。需要提醒時，工會人員在 LINE 官方帳號聊天後台手動選用範本，發給對應的客戶或月嫂。LINE 流程圖以文字說明此操作。工會系統記錄送交與簽回，不發送簽署提醒或契約下載連結，案件畫面不呈現提醒狀態。既有提醒回執、契約寄送與投遞歷史保留供查閱。簽署提醒及契約下載通知的既有工作不得投遞或重試。

### 3.4 分開文件回收、手工證明與本機測試跳過

- **人工確認後歸檔即完約**：
  - 人員自行核對簽名與契約內容，確認完約後選擇已簽 PDF。回收區從頁面開啟即顯示。按客戶與案件目前可列出的月嫂分段歸檔，一個欄位一份 PDF。沒有可列出的月嫂分段時，仍可歸檔客戶 PDF。
  - 系統驗證案件存取權、檔案格式與大小，以及檔案能否完整保存。簽名與內容由人員核對。歸檔不要求送交記錄、LINE 綁定、未簽文件、內部契約版本、簽約工作、客戶接受推薦、檔期、服務時段、服務承諾、訂金或帳務就緒。
  - 歸檔命令在同一交易納管全部檔案、保存歸檔回執及記錄 Orders `contract_completed`。同一現行輪次已有完約事實與契約識別時保留原值。歸檔失敗保留選檔，且不記錄完約。完約後列出現行已歸檔檔名。排班及帳務依各自規格判定是否可進行。
- **服務前換人的簽回刪除**。經辦在 [R-04](02A_媒合候選池與客戶決定及通勤規格.md#32-客戶推薦確認手動更正與服務前整案換人r-04) 預覽核對並確認後，由外層交易清除同案原簽約輪次的客戶與月嫂簽回、歸檔回執、完約狀態及其必要的簽約關聯，使原附件即刻退出查詢與下載。原服務承諾停止生效。原輪次遲到的提交不得復活舊資料，新一輪依正常流程重新簽約、回收並辦理完約。
- **原簽回來源**。換人清除範圍包含歸檔收據、逐份工作簿簽回及正式定稿，依同案的文件、原輪次及儲存關聯核對。三種來源均可預覽與確認。確認時從屬關聯依序清除並提交檔案刪除工作，預覽只讀。仍被其他有效資料引用的檔案不得刪除。
- **實體檔案清除**。依 [受控檔案規格](30_Controlled_File_Storage正式規格.md#72-stagingcleanup)，同交易提交只涵蓋前述簽回件的清除工作。完成結果須核對刪除範圍與檔案結果。工作未完成時顯示待清除或處理失敗，沿原工作接續。換人結果保留操作收據及刪除結果，收據不提供原簽回附件。資料庫升級只更新結構與命令範圍，既有案件資料由授權經辦逐案確認後才異動。
- **原操作結果查核**：
  - 已送出歸檔且結果未明時，以原案件及原 idempotency key 唯讀查核整次操作。只有該操作的 committed 歸檔回執可證明原操作成功；案件最近一次文件清單、檔名相同、暫存或 Orders 狀態均不能替代原回執。
  - `GET /api/v1/orders/{case_no}/contract-external-signing/signed-archive/result` 沿用已登入 persisted admin 的案件讀取權限，必須提供原 `Idempotency-Key` header。成功回應以 `case_no`、`idempotency_key` 綁定查詢，`state=committed` 並列原回執的非空 `files`，每項包含 `target`、`filename`、`file_id`；查無原回執回 `state=unresolved`，不帶 `files`。經服務前換人作廢的簽回，回執查核不得再傳回原附件資料，也不得回報為現行有效簽回。
  - 查無回執不表示原請求不會稍後提交。查核失敗或 unresolved 均保持結果未明，只允許再次唯讀查核，不自動重送或建立另一筆歸檔。原操作查核不要求目前推薦分段仍與送出時相同，亦不寫暫存、正式檔案、完約或回執。若已確認原簽回因換人作廢，畫面顯示「原簽回已作廢」，結束該筆查核並引導回收本輪重新簽署的文件。
  - 管理端在送出前於同一分頁保存案件、操作人及原命令識別，以支援重開案件及重新整理後查核；不保存 PDF bytes 或檔名，保存失敗不送出。結果未明時鎖住新選檔及歸檔，原回執確認成功後才解除。沒有原 key 的案件檔案查詢只表示案件已歸檔，不宣稱原操作結果；不以時間經過解除未明狀態。
- **手工證明（`manual_attested`）**：線下紙本／現場簽回時，管理員可透過獨立人工認證 Preview／Apply 上傳真實簽回證據並填寫 `confirmation_method` 與必填 `reason`，形成 `staff_signed_received`／`client_signed_received` 與完約（不宣稱 LINE 送達）。
- **本機受控測試跳過（`testing_skip_allowed`）**：以 `APP_ENV=development|dev|local|test`、loopback MySQL 與無 deployment profile 判定。符合條件的本機資料庫（含還原庫）共用相同操作。呼叫 `final-document/testing-skip` 產生完整目標 `TEST-ONLY-` 占位 PDF（明示未驗真實簽署），並搭配互斥 `testing_skip_confirmed=true` 完成完約（若案件既有 `contract_identity` 或 `commitment` 則予以沿用不覆蓋）。

<a id="contract-execution-conversion"></a>

### 3.5 Execution Conversion、Idempotency 與 Typed Errors

- **Execution Conversion**：從簽約承諾轉換排班時，僅在 `訂單成立 AND contract_completed AND commitment_ready` 下執行。鎖定 commitment、Orders、Finance settlement、matching plan 與相關 staff occupancy，驗證同案方案、分配結果與總服務日數。月嫂回報及代班沿 [Scheduling SSTART](02_Assignments_Scheduling_Domain.md#service-start-and-substitution) 核對人員與人日。工會依 [多月嫂排班](02_Assignments_Scheduling_Domain.md#multi-caregiver-service-correction) 以預覽及具原因的確認分配首份班表，記錄新分配並保留原 commitment days、已簽文件及原簽回人員。訂金條件自動首排依 Scheduling §3.3 的獨立資格辦理，不要求補建承諾或簽約事實。
- **直接歸檔後的一般首排**：文件歸檔仍依 §3.4 辦理，不新增服務承諾或帳務就緒前置。正常案件已成立且完約、已有現行已接受方案與完整確認日期，但尚無承諾時，首排 Apply 在原 outer UoW 鎖定並重讀上述事實，由 Contract owner 依現行文件及方案建立精確人日承諾，再沿原 Execution Conversion 檢核與 writer 建立正式排班。Preview 只投影相同候選，不建立承諾；缺少合法方案、確認日期或現行必要文件時回 typed blocker。既有承諾保留原內容，不覆寫、不偽造舊 `signed_received` 事件，不重建 Finance 期款。任何步驟失敗須一併回滾新建承諾與排班。
- **首排缺件錯誤**：完約、已接受方案、現行必要歸檔與確認日期缺件，分別回 `office_schedule_contract_completion_blocked`、`office_schedule_accepted_plan_blocked`、`office_schedule_signed_archive_blocked`、`office_schedule_confirmed_dates_blocked`。畫面沿伺服器原因引導補齊；不得將所有缺件混成不明的可排班狀態。
- **群組首次確認後的承諾**。符合 [Scheduling 群組首次確認](02_Assignments_Scheduling_Domain.md#service-start-and-substitution) 的案件，Contract owner 可依現行已接受方案、已歸檔的必要簽署文件及本次雙方合意建立的逐月嫂服務日期，在首排交易建立缺少的服務承諾。逐月嫂服務量須符合方案，任一步驟失敗時一併回滾。已有有效承諾時沿既有轉換規則驗證服務量與新確認結果。
- **Idempotency 與 Conflict**：同鍵同指紋重播回原 receipt；同鍵異指紋回 `contract_signature_idempotency_conflict`；stale 版本固定 typed 409 且前端保持同一 idempotency key 供重試／查詢。
- **Commands／Stable Errors**：`GenerateContractDocumentVersion`、`DownloadUnsignedContractPdf`、`UploadReturnedContractDocument`、`Preview/RecordManualStaffContractAttestation`、`Preview/RecordManualClientContractAttestation`、`Preview/ApplyFinalSignedContractUpload`、`ConvertCommitmentToExecution`（命令回執寫入既有 `contract_signing_command_receipts`，條款 C34／C37 到期基準沿 Client Finance `deposit_due_date` 讀取）。Errors：`contract_document_empty | too_large | type_not_allowed | digest_mismatch | archive_failed`、`contract_status_version_conflict`、`contract_document_version_stale`、`signing_staff_occupancy_conflict`、`signing_service_dates_unavailable`、`external_signing_session_facts_unavailable`、`manual_contract_evidence_missing | confirmation_method_invalid | reason_missing | preview_stale | customer_acceptance_required`、`commitment_service_days_invalid | not_effective`、`contract_signature_idempotency_conflict`、`assignment_occupancy_conflict`。
- **Writer Exit**：所有可控模板與未／已簽文件存取一律經 `TemplateCatalog`、`ContractRenderer`、`ImmutableDocumentArchive`（`services/` 或 API／UI 嚴禁直改 `orders.contract_identity`、commitment 或 Finance obligation）。

## 4. 驗收標準

1. **`CTM` 模板管理與列印**：`.xlsx` 合併格／樣式檢視、巨集拒絕、沿用／缺件攔截、示範套值零寫入、版本啟用不改既有檔案、A4 8mm 194mm 瀏覽器列印雙模板驗證與 `state=preparing` 查詢。
2. **直接歸檔**。
   - **情境**：沒有送交、簽約工作、未簽文件或排班／帳務就緒資料。
   - **任務與操作**：人員上傳已簽 PDF，並以同一操作重送；也確認故障或欠缺應上傳檔案時的結果。
   - **可觀察結果**：上傳已簽 PDF 仍可記錄完約；故障或缺檔時零完約寫入；重送回原歸檔結果。工會系統不發送簽署提醒或契約下載連結，歷史投遞保留。
3. **本機受控 DB 驗收**：依 [Global Migration §6.1](10_Global_保留資料Migration與Cutover_Subsystem.md#61-本機開發-db-受控驗收91) 於受控 `union_db`／`lu_test_*` 通過 Module、Subsystem、Domain（訂金→訂單成立＋簽約→conversion、代班不重簽）與 Browser E2E。
4. **回收區塊持續顯示**。首次開啟頁面即顯示「回收簽署文件」。案件載入後可直接選檔，完約後可讀回檔名。

| 驗收 ID | S：情境與前提 | T：使用者任務 | A：可重現操作 | R：可觀察結果 |
|---|---|---|---|---|
| CONTRACT-ARCHIVE-RECOVERY-01 | 已簽 PDF 歸檔已提交，但回應逾時或斷線；同分頁仍持有原操作識別。 | 重開案件或重新整理後確認原歸檔。 | 用原案件與 key 查核原回執。 | 顯示原回執的檔名及成功，查核沒有 POST、暫存、完約或回執寫入。 |
| CONTRACT-ARCHIVE-RECOVERY-02 | 原回執查無、查核失敗，或案件已有另一操作的歸檔。 | 避免將未知結果當成失敗或別次成功。 | 重開案件並查核原 key，再次查核。 | 維持原操作結果未明；另一操作的檔案不使原操作成功；不開放新歸檔或自動重送。 |
| CONTRACT-OFFICE-FIRST-01 | 正常案有現行已接受方案及完整確認日期，已直接歸檔現行所需文件，訂金已核銷或依原規則人工放行，尚無服務承諾。 | 儲存首份正式班表。 | 核對服務日及人員後提交首排 Apply，重新查詢承諾、正式排班、訂單與帳務。 | 同交易建立一份精確承諾及正式班表，回讀人日與提交內容一致；不補造簽回事件或更動原期款、已核銷金額，人工放行仍不等於實際收款。 |
| CONTRACT-OFFICE-FIRST-02 | 缺必要文件、合法已接受方案或完整確認日期，或 Apply 時版本／檔期已變。 | 判斷是否能完成首排。 | 查詢或 Preview，再以原候選提交。 | Preview 零寫入；Apply 回 typed blocker／conflict 並指出原因，不留下新承諾、assignment、排班或帳務部分寫入。 |
| CONTRACT-OFFICE-FIRST-03 | 首排已有承諾或同一命令已成功。 | 重查或重送同一首排命令。 | 使用相同冪等鍵及內容提交並重新查詢。 | 原承諾不可覆寫，同鍵同內容回原結果，不重複建立承諾、人日、排班或收付款。 |

> **首排交易失敗的對照（CONTRACT-OFFICE-FIRST-02）**：使用文件已直接歸檔、案件已完約且符合成立條件、已接受方案與確認日期皆齊備、訂金已人工放行但尚未實收、尚無承諾或正式班表的案件。只有在隔離測試中，在首排 Apply 已實際寫入新承諾、且外層交易尚未提交時，觸發可控故障。先確認交易內的寫入確實發生；返回失敗後，用新交易讀回：新承諾、指派及班次未持久化，原歸檔回執、完約、確認日期和放行證據維持，未新增實收、核銷或期款。若故障點設在承諾與班次均已寫入之後，才可聲稱同時驗到兩者的寫後回滾。對照無注錯的合格案件能成功讀回新承諾和班表；預檢直接拒絕不是這項回滾驗收。
