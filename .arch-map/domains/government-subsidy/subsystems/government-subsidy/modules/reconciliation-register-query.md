# Module: reconciliation-register-query

## Parent
- domain: `government-subsidy`
- subsystem: `government-subsidy`

## Responsibility
依已因訂金核銷成立、服務中或已完成，或具有同等已付訂金語意的歷史 Orders facts、案件 Payroll 凍結費率與有效服務結束日產生獨立季度／年度報表；另為營運報表依 `end_date` 年度，選取同民國案件年度的正常／歷史訂單，以及上一民國案件年度但同西元核銷年度的 carry-in rows，並維持專用欄位格式。相同補助金額與服務結束日投影亦可依案件提供給客戶名冊訂單帳務匯出，不以 Client Finance 補助返還義務是否存在為前提。正式 claim batch `submitted_at` 的 bounded 送件期間 query 保留為 Government Subsidy owner 能力，但不再供營運報表使用。

## Implementation
- finance estimate: `subsystems/government_subsidy/reconciliation_register_query.py::project_receivable_estimate` — 共用既有公式供 Orders 政府補助 projection／Finance 清單；缺值或已存在的目前排班關聯失效時保持未知，不寫 claim。報表不略過失效關聯湊成可核銷總額。
- weekly operations statistics: `build_operations_report_annual_subsidy_rows` 在營運年度讀取時才納入 `成立後未服務`，以有效日期分組並在零服務分支略過計薪與排班門檻。同案只計一次，統計列以零時數、零天數、零金額及不適用單價 0 呈現。營運週報保留來源狀態做零值驗證；React adapter 與 XLSX 的「結案/核銷」欄統一投影為「結案」，不改 Orders 狀態或核銷事實。正式季度／年度核銷查詢保留原篩選與正數欄位契約。
- schedule-rule: `domains/government_subsidy/claim_schedule.py`
- pricing-rule: `domains/government_subsidy/pricing.py` — bound/manual case subsidy cap and covered caregiver rate; no excess-rate or blended-rate claim calculation.
- primary:
  - `subsystems/government_subsidy/reconciliation_register_query.py`
  - `api/schemas/government_subsidy_report.py`
  - `api/routes/finance_reports.py`
  - `api/routes/finance_reports.py::_subsidy_report_row`
  - `api/routes/finance_reports.py::_subsidy_report_view`
  - `api/routes/finance_reports.py::preview_quarterly_reconciliation`
  - `api/routes/finance_reports.py::preview_annual_reconciliation`

## Dependencies
- outbound: `client-finance/pricing-configuration` — 重用 `CASE_PRICING_FACTS_SQL` 唯讀來源，人工／綁定政策優先且保留舊版 rule 與金額；來源身分為一般市民／補助市民／原住民，社福等為補助市民別名、`原民`/`原住民市民` 為原住民別名。沒有有效綁定時沿原規則一般 40／原住民 80（350 元）／補助 120。
- inbound: `global/reporting/weekly-operations-report` — `end_date` 所屬年度的營運專用三軌補助統計（`general_citizen_rows`、`subsidized_citizen_rows`、`indigenous_citizen_rows`）readback。
- inbound: `domains/clients/subsystems/client-profile/modules/profile-change` — 客戶名冊訂單帳務匯出依案件讀取相同補助金額與服務結束日投影。
- outbound: 季／年度與營運年度統計均使用 Orders lifecycle、Client 補助身分、訂單服務 facts、歷史實際服務時數 projection 與案件 Payroll 凍結費率，並納入同等已付訂金語意的歷史 Orders 狀態；歷史實際時數已確認時優先使用，未確認時以原約定天數乘每日時數，40／120 僅作政策補助上限。正式採用的歷史案件依唯一 pairing/adoption 關聯取其凍結費率，其他案件沿原案件快照。Case Import 正式雙胞胎事實固定投影 450，缺少非雙胞胎快照即 fail closed；不依賴 claim batch。尚未建立正式排班的案件依既有完整案件資料估算；已存在的目前 generation 關聯須符合 Scheduling owner 的 id／案件／effective 狀態。

## Contracts
- 報表沿同一 Staff join 額外輸出 nullable 公會編號（API `staff_union_no`），僅供管理畫面標籤；既有姓名、金額計算、年季歸屬及 XLSX 欄位保持原契約。
- Finance 政府補助清單的報表預覽是管理員唯讀 GET：年度 `/api/v1/finance-reports/subsidy-reconciliation/annual?application_year=YYYY`（不帶季度）；季度 `/api/v1/finance-reports/subsidy-reconciliation/quarterly?application_year=YYYY&quarter=Q`（西元年度，Q 為 1 至 4）。`/api/v1/government-subsidy/periods` 是整期核銷工作台 Query，不是這兩個報表預覽。
- 預覽用 `BaseResponse[GovernmentSubsidyReportPreviewView]`，由 `subsidyReportQueryClient` 核對種類、年度、季度、分區與合計；格式版本 `source_revision` 不表示來源資料版本。預覽查詢失敗不產生新成功結果，不把錯誤當空報表。各期 XLSX 沿同一路徑加 `/export`，由伺服器以選定條件重算；不下載前端暫存或之前的檔案。
- 報表預覽 API 不管理畫面回切。從此 API 接手年度回切時，先讀 [WF-05 年度回切](../../../../../requirements/22B_帳務差額處置與工作台UI正式規格.md#35-wf-05-政府補助清單與-wf-06-每月帳務) 的重用與失效條件，再沿 [Reporting 接線](../../../../global/subsystems/reporting/modules/weekly-operations-report.md#finance-annual-preview-return) 找既有通知。此畫面狀態不新增後端快取、來源版本、條件式 GET 或資料寫入。
- Government Subsidy reconciliation formula — `.arch-map/requirements/14_Government_Subsidy_Domain.md`
- 營運報表專用年度補助統計契約 — `.arch-map/requirements/15_正式規格索引與裁決總表.md` §15.1。

<a id="weekly-subsidy-zero-source"></a>

### 營運週報零服務列：來源及資料保證

- 依 [#34 的業務規則](../../../../../requirements/34_營運報表與統計口徑正式規格.md#subsidy-established-unserved)；輸出契約見 [Reporting](../../../../global/subsystems/reporting/modules/weekly-operations-report.md#reporting-subsidy-established-unserved)。Orders 權威狀態與案號、正式 Client 身分及既有實際／約定日期是輸入。空排班、無費率、無核銷或「歷史」字首不構成零服務。
- 營運年度 builder 獨立接受 ESTABLISHED_UNSERVED，再依既有申請年度候選與上一年度帶入規則、有效服務結束日分年季。只在確認未服務的營運列略過計薪、排班及 claim batch 門檻。按案號去重，來源 join 重複不重計。缺有效日期不造日期或假季度。
- 政府季／年度核銷、按案共用查詢與其他狀態的公式維持原結果。無資料寫入、遷移、回填或新 counter；DB 只核對受影響的讀取欄位與來源，不另在 SQL 定義業務合計。

## Verification
- test_root: `tests/domains/government-subsidy/subsystems/government-subsidy/modules/reconciliation-register-query/`
- higher-boundary consumer verification is owned by the Global Reporting weekly-operations-report Module.

## Provenance
- 季／年度正常及同等已付訂金歷史訂單納入、有效服務結束日歸屬、案件 Payroll 凍結費率優先與訂單補助公式由Government Subsidy query owner組成 — `architecture_declared` — `14_Government_Subsidy_Domain.md`與current source。
- 營運報表補助分頁使用 `end_date` 年度；同民國案件年度均為候選，上一民國案件年度僅在有效服務結束日衍生的核銷年度等於報表西元年度時帶入，並保留既有專用欄位格式及正常／歷史已付訂金狀態 — `architecture_declared` — `14_Government_Subsidy_Domain.md`、正式規格§15.1與current source。

## Change triggers
Reconcile when claim submission-period inclusion、正常／歷史成立訂單年季報表、補助公式、source roots 或 reporting contract 改變。
