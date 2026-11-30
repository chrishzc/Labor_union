# Module: obligation-planning

## Parent
- domain: `client-finance`
- subsystem: `client-finance`

## Responsibility
計畫客戶各付款階段的 obligation、日期替換與唯一的客戶現金方向；中途取消依已確認實際服務量重算，並依實際服務量同步獨立 subsidy-return payable。未結清義務只改到期日不得建立應收或退款。
尚未排班且 Scheduling root 不存在的取消，以明確零服務量計算既有訂金退款，不補造 Scheduling generation。
第二期有金額時，stage plan 預計繳款日由第一期預計入帳日加 15 個曆日計算；零金額不產生第二期日期。契約及訂單資訊重用此 owner 日期投影。
原已收期款取消歸零而產生退款時，若 stage plan 不再產生日期，退款保留原義務的到期日；不把既有已知退款日期清空，原本未知則保留待確認。
完整進件及計價條件保存時，在同一outer UoW同步各期應繳。全額免自備唯一沿規格22 §17.4.1：補助市民／原住民H≤本案有效L時各期為0，不以固定120／80或費用覆蓋作第二門檻；既有收付款／退款衝突回blocker，不自動轉換歷史。客戶補助退款只在正式服務結束後，沿規格16 §2.5.5借用最後人工方案與真實墊款依據、Government Subsidy正式金額承接；無新人工方案的歷史案件不轉換。人工方案更正不自動改寫既有應付、快照及已形成日期；須由原合法更正流程處理。由原帳務writer同步，不由身分或客戶費率另建；缺帳戶保留待補。原收款、政府整期及合法資料保存交易沿同一outer UoW接線，獨立child identity避免與前序期款自我衝突，沒有hidden commit。已形成日期／實付保留，歷史actual-service owner不變。

## Implementation
- subsidy policy: `domains/client_finance/subsidy_coverage.py` — canonical 一般市民 40／補助市民 120 小時，社福／低收入戶／中低收入戶為補助市民來源別名。
- primary: `domains/client_finance/obligation_planning.py`
- calculation: `domains/client_finance/order_amount_calculation.py`
- adapter: `infrastructure/mysql/client_finance_terms_writer.py`
- query: `subsystems/client_finance/accounting_source_query.py` — reads case accounting inputs and collection terms, with BeClass source resolved by its bound case.
- recorded terms batch: `infrastructure/mysql/client_payments_query_repository.py::query_recorded_collection_terms_batch` — 最多 100 案，唯讀 scalar 付款條款原值、帳戶／current event 存在與一般／歷史標記；尚未接清單。不替換義務到期日，不證明零額、不計算完整 funding／歷史付款證據；型別與已計算的 `ClientCasePaymentTerms` 分開。
- normal zero-stage producer: `subsystems/client_finance/case_accounting_query.py::confirm_normal_zero_payment_stages_batch` — 最多 100 案的已備齊 `ClientFinanceTermsFacts`，重用 Domain `confirmed_zero_payment_stages`；單案 `query_case_payment_terms` 共用同一 producer。唯讀且無 I/O，不把 scalar 條款當計算結果，不替換日期。歷史／取消／缺 facts／服務日不完整回 `None`，正式義務金額不符沿 Domain 不提供零額證明。完整 MySQL 批次 facts reader 與清單消費尚未接線。
- effective service-date source batch: `infrastructure/mysql/client_payments_query_repository.py::query_effective_service_dates_batch` — 最多 100 個 requested cases，沿 current effective generation 讀取正式逐日班次、實際身分、指派及 4／8 小時覆寫；不截斷服務日或補助上限。`complete_service_hours` 只在逐日唯一、指派有效且全案時數相符時可用；11×8 小時只讀到 10 日不能當作 80 小時全量，合法拆併則按時數守恆判斷。未排班、歷史與取消保留具體 unknown；承諾／確認／允許的計畫日期尚未批次讀取，不冒充無資料或免繳。此來源不提供改期回執至原財務日期的配對、假日／費率／有效上限／正式義務，不等於完整 `ClientFinanceTermsFacts`，尚未接清單或零額 producer。
- automatic adapter: `infrastructure/mysql/automatic_client_accounting.py` — 沿 caller transaction，同步應付與應退補助；不 commit、不發送。

## Contracts
- `.arch-map/requirements/04_Client_Finance_Domain.md` — Client Finance direction 與未結清 obligation 規則。
- `.arch-map/requirements/01_Orders_Domain.md` — Actual Start 重建未結清 Client Finance projection 與日期，不建立付款或收款事實。
- cross-owner evidence: `tests/domains/orders/subsystems/orders/integration/test_order_cancellation_absent_roots_disposable_mysql.py` — deposit refund without Scheduling or Payroll, replay and controlled reopen; Orders owns this integration proof.

## Verification
- test_root: `tests/domains/client-finance/subsystems/client-finance/integration/test_automatic_accounting.py`
- test_root: `tests/domains/client-finance/subsystems/client-finance/integration/test_accounting_source_projection.py`
- integration_root: `tests/domains/client-finance/subsystems/client-finance/integration/test_order_amount_calculator.py`
- layout_status: `custom_current`
- test_root: `tests/domains/client-finance/subsystems/client-finance/integration/test_client_finance_cancellation_direction.py`
- 既有日期案例（上列測試 L60–98）：第二期有應繳金額時，日期由第一期預計入帳日加 15 個曆日（含跨年／閏年案例）；第二期金額為零時不產生日期；已收第二期取消並形成退款候選時，保留原義務到期日，原本未知則仍無日期。僅核對候選層斷言，未驗證資料庫或實際付款／退款。
- routing: `.arch-map/tests/domains/client-finance/subsystems/client-finance/index.md`

## Provenance
- Direction contract — `architecture_declared` — current Client Finance and Orders specifications.
- Source and focused test path — `source_observed` — current workspace.

## Change triggers
Reconcile when Client Finance direction mapping、open obligation replacement、Actual Start projection handoff或focused test location changes。

## 國定假日計價接線 ^obligation-planning-holiday-pricing

```yaml archmap-impact
- kind: implements_requirement
  source: obligation-planning-holiday-pricing
  target: ".arch-map/requirements/04_Client_Finance_Domain.md#^holiday-service-pricing"
```
- 假日計價接線由下列 owner 實作，驗證見既有測試入口。`CasePricingFacts`／`pricing_policy.py` 提供客戶適用費率與條款，Scheduling 提供實際有效日時數及假日旗標，`obligation_planning.py` 與 `order_amount_calculation.py` 共用服務費結果。`automatic_client_accounting.py` 沿 caller UoW 交既有 writer，同步總額與各期。正式 ledger／allocation 與月嫂正式付款來源由兩方 owner 鎖定重讀，雙邊保護引用22A，不以 UI 狀態代替。

- 調整後有效時數的財務配對與缺少來源處理由 Scheduling 提供。Client Finance 與 Payroll 共用同一逐案重算結果；精準重啟來源由 `order_terms_read_model.py` 既有 `orders_historical_precision_restart` 查詢提供，假日 writer 與正式 Query 使用一致來源，不只看目前狀態。
