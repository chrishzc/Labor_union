# Module: pricing-configuration

## Parent
- domain: `client-finance`
- subsystem: `client-finance`

## Responsibility

歷史完成案件以 `CasePricingFacts.historical_service_hours` 借用已採納／已確認服務量計價，不建逐日資料或套現代分期。typed historical repricing plan 把價格差額分配至原期款、既有補助退款及原月嫂應付，交各原金額更正 writer 在同一外層交易處理；人工金額控制與現金 lineage 保留。
各身分的歷史已完成案件，Terms 樓層費更正讀取既有歷史服務天數與訂金資料，將樓層費差額交給 Client Finance 差額 writer 更正原訂金或建立訂金應收。規則見歷史訂單規格 §6.3。
Versioned customer pricing/subsidy limits, policy selection at first case creation,
and typed coordination of explicit per-case repricing. Payroll owns salary tiers.
No query writes; one outer transaction and typed stale/idempotency conflicts.
一般市民為 citizen（預設 40）、補助市民為 social（預設 120）、原住民（含別名 `原民`、`原住民市民`）預設上限 80 小時／350 元。新政策只用正式名稱；既有舊命名政策依保存的 rule／金額讀取，前端只轉換新稿與顯示標籤，保留原版名稱及自訂身分。新一般／補助／原住民案件遇到舊命名的有效政策回報 typed bootstrap blocker，避免錯綁。
`domains/client_finance/subsidy_coverage.py` 與 `AccountingParametersDrawer` 同步對齊原住民預設 80h／350 元。

## Implementation
- `domains/client_finance/pricing_policy.py`
- `subsystems/client_finance/pricing_configuration.py`
- `infrastructure/mysql/pricing_configuration_repository.py` — `CASE_PRICING_FACTS_SQL` 以人工設定優先、綁定政策次之提供唯讀計價投影；新舊政策名稱依綁定版本判別，不修改既有 schema view 或政策版本。
- `query_historical_case_pricing_totals` 只讀歷史總額，每批最多 100 案／兩次 SELECT。胎數按 `bound_case_no` 以 `idx_beclass_bound_case` 覆蓋讀取依主鍵排序的最多兩個 ID；只有唯一來源讀取問卷與更正 JSON，多筆仍未知。單案相容讀取與人工計價優先規則保留。使用 MySQL 8.0.16+ 的衍生表／UNION ALL／GROUP BY，每案常數索引查詢先 LIMIT 2，再彙整最多 200 個 ID；不依賴 LATERAL 的外部參照排序最佳化。實際列數證據使用支援 EXPLAIN ANALYZE 的隔離 MySQL 8.0.18+。驗收在既有 MySQL 入口的 `historical_accounting_birth_lookup` 案例。
- `infrastructure/mysql/current_case_pricing_terms.py` — 現行案件唯讀定價來源切片，每批最多 100 案／兩次 SELECT；共用既有來源 resolver 與正式胎數更正，人工覆寫、綁定政策、原費率優先語意不變。回傳 typed terms 或未知，不含總額 T，尚未接入清單或提升凍結候選。驗證入口為既有 MySQL 測試的 `historical_accounting_current_terms`，包含同來源單案等價與實際有界 source-work 計畫；此處不宣稱實跑結果。
- `infrastructure/mysql/current_case_financial_days.py` — 原財務服務日與逐日假日時數的唯讀批次來源候選，每批最多 100 案；共用原 lineage、縮短與假日歸屬 resolver，來源超限或無法證實時回未知。不含總額 T，尚未接入清單。驗收沿既有 MySQL 入口的 `historical_accounting_current_financial_days`；資料 parity、SQL 計畫與掃描量尚未執行。
- `infrastructure/mysql/current_case_pricing_freezes.py` — 現行案件的縮短與凍結收據批次來源切片；每批最多 100 案、最多四個唯讀查詢，全域假日收據 family 每批只讀一次。尚未提供完整 `T` 或接入清單：凍結候選仍須通過原計價來源驗證，無凍結值仍須由正式服務日、時數、樓層費及政策計價；歷史案件只回非本切片範圍。既有 `test_accounting_pricing_mysql.py` 的 `holiday_current_pricing_freeze_batch` 案例核對原單案收據讀取、順序與歸屬、零值、批次邊界及歷史隔離；此處不宣稱實跑結果。
- `infrastructure/mysql/holiday_repricing.py` — 借用正式計價投影與原帳務 writer；待核對金額維持未知，缺計算依據時沿既有 savepoint 回滾該案。
- `infrastructure/mysql/case_category_query.py` — read-only category expression from the bound per-case pricing rule, selected policy identity rule and legacy identity fallback; it creates no classification root or mutation.
- `api/schemas/accounting_pricing.py`
- `api/dependencies/accounting_pricing.py` — 延遲取得 MySQL 連線，並對唯讀 `GET /api/v1/accounting-pricing` 提供選用 Redis＋L1 TTL 投影快取（`POST /api/v1/accounting-pricing/policies` 提交成功後失效；Preview／Apply 一律走 fresh DB 讀取）。
- `api/routes/accounting_pricing.py`
- `ui_react/src/api/client_finance/accounting_pricing_client.ts`
- `ui_react/src/pages/AccountingParametersPage.tsx`
- `ui_react/src/pages/AccountingParametersPage.css`
- `ui_react/src/components/CasePricingAdjustmentPanel.tsx`
- `ui_react/src/components/HistoricalCorrectionAccounting.tsx` — 名冊與帳務抽屜共用的 typed 歷史差額及待核對投影。
- `ui_react/src/components/AccountingParametersCard.tsx`
- AccountingParametersCard 僅顯示正式 CasePricing terms／impact 及傳入 owner 金額；讀取失敗或缺來源時維持待確認，不補 0 小時、160 小時、預設費率或在瀏覽器重算總額。應繳與應付金額各自優先顯示傳入的正式帳務金額；該欄未傳入時才顯示已提供的 CasePricing impact 對應金額。缺 CasePricing 時顯示計價依據待確認，已傳入的正式金額仍照常顯示。
- `ui_react/src/components/AccountingParametersBar.tsx`
- `ui_react/src/components/AccountingParametersDrawer.tsx`
- `ui_react/src/components/AccountingParameters.css`

## 歷史服務完成後更正

歷史計價以 `HistoricalPricingPerson` 保存各採納指派的已確認服務量，以 `HistoricalRepricingPlan` 區分客戶、逐人應付、補助差額與待核對。缺少某人的原應付不再阻擋其他可確認部分。已證實免自備且沒有原客戶義務時不補建期款；原期款或歸屬缺證據則列待核對。Preview 唯讀並綁定原帳來源與 owner versions，Apply 交既有 Client Finance／Payroll 數額更正 writer，在原外層交易保存差額與結果。待核對保存於既有 pricing event，查詢及重送讀回正式結果。原款身分、收付、核銷、付款日與費率快照保留。驗收依[歷史服務完成後更正](../../../../../requirements/27_歷史訂單生命週期與服務天數帳務正式規格.md#historical-completed-fact-correction)。

`HistoricalAccountingCarry` 沿既有 pricing event 與歷史天數事件的財務計畫保存未處理的計算基準與來源。後續胎數、服務資料或個案計價更正接續同一基準，補證後才能清除對應待核對，不能只算最近一次變更或以無變更操作消除舊差額。服務量或原計算基準未知時，預覽金額與差額為 `null`，不以零元冒充已確認。

未綁個案政策或人工計價的歷史案件，單純更正服務資料沿各指派的原費率依據計算。對正式胎數更正，BeClass 提供有效胎數；Payroll 的適用費率依 [薪資規格 §2.1](../../../../../requirements/03_Payroll_Domain.md#21-核心計價與費率政策) 判定。未綁新政策不代表無費率來源，沒有人工計價的歷史雙胞胎用標準 `450`，計價查詢回讀更正後的有效費率，不改原快照。已綁政策與明確人工計價依原契約辨認，不用舊數字猜來源。只有缺服務量、原帳或其他實際缺項才暫留對應差額，不能只因沒有政策 ID 擋住標準費率。落帳沿既有 Payroll 差額 writer，重送不重複；已更正胎數但金額未同步時沿同一更正流程補差額，不要求再次切換胎數。

## Contracts
- Reporting borrows read-only `case_total_amount` from complete current `CasePricingFacts`; Domain `calculate_case_total_amount` retains covered service before funding and one fixed floor fee. It does not reuse salary or receipt totals — `15` §15.4 / `04` §0 Reporting 唯讀投影.
- `.arch-map/requirements/04_Client_Finance_Domain.md` §0 PRICE-01..09.
- 同節 IDENTITY-FIX-01..03：正式身分修正與歷史綁定相容；舊版讀取只供仍綁定舊政策的案件，不供新政策發布，待無舊版綁定使用者後才可另評估退役。

### 個案重新計價與帳務讀回

- `CasePricingAdjustmentPanel` 的「儲存本案調整」直接呼叫 `POST /api/v1/accounting-pricing/cases/{case_no}/apply`，帶本案版本及同次操作鍵。另有零寫入的 `/preview`；使用該路徑取得的 fingerprint 若隨 Apply 傳入，由伺服器按鎖定後的最新來源重驗。Preview 舊了或本案版本不符，不提交價格或帳務變更。
- Client Finance 承接客戶應收與適用的差額；Payroll 承接月嫂義務。個案計價、相關帳務與操作收據在同一外層交易。歷史完工採原款項及差額計畫，不建立一般三期、不覆蓋已核銷現金；人工更正的有效金額不被自動值取代，依需求 #22B §2.2 回讀。
- 驗收以既有 `test_accounting_pricing_mysql.py` 與前端模組測試區分兩條路：自動計算的未結清款依成功提交回讀新值；版本衝突不寫入，已核銷金額及人工更正值不被靜默覆蓋。此處只標示驗收位置，不代表實跑結果。

## Verification
- layout_status: `custom_current`
- layout_basis: Backend module tests use the canonical owner root; React tests mirror that root under ui_react/src/tests for the existing Vitest runtime.
- integration_root: `tests/domains/client-finance/subsystems/client-finance/integration/test_accounting_pricing_mysql.py`
- test_root: `tests/domains/client-finance/subsystems/client-finance/modules/pricing-configuration/`
- test_root: `ui_react/src/tests/domains/client-finance/subsystems/client-finance/modules/pricing-configuration/`

## Dependencies
- outbound: `payroll` — salary calculation/obligations; no duplicate payroll writer.
- outbound: `orders/historical-service-accounting` — 對帳的帳務參數抽屜借用同案歷史服務天數工作台。
- outbound: `case-import/pairing-current-facts` — 帳務參數抽屜透過客戶名冊讀取正式胎數與更正資格，使用既有 BeClass Preview／Apply 更正胎數，個案費率仍由 Client Finance 保存。
- inbound: `case-import` — bind only on first case creation.
- inbound: `clients/client-profile` — Drawer composes typed workflow only.
- inbound: `global/reporting` and Client Finance payment queries — reuse the same policy-based case category; case-number spelling does not determine category.
- inbound: `government-subsidy/reconciliation-register-query` 與 Orders 補助投影 adapter — 重用 `CASE_PRICING_FACTS_SQL` 的有效補助上限／費率，不由消費端重解讀舊政策名稱。

## 國定假日計價接線 ^pricing-configuration-holiday-pricing

```yaml archmap-impact
- kind: implements_requirement
  source: pricing-configuration-holiday-pricing
  target: ".arch-map/requirements/04_Client_Finance_Domain.md#^holiday-service-pricing"
```
- 假日計價讀回接線由下列 owner 實作，驗證見既有測試入口。`pricing_policy.py` 的案件總額與 obligation planning 使用同一客戶服務費投影。帳務 API 提供案件總額、客戶應收、月嫂應付及工會收入的 owner 結果，`AccountingParametersCard` 與帳務工作台直接呈現；瀏覽器不重算乘數。

- `holiday_repricing.py` 在設定寫入前鎖定並取得有正式收付案件的原 `case_total_amount`，保存於既有假日／日期調整 receipt JSON；讀取優先使用此原定價快照，不把人工應收當案件總額。正式應收及應付各讀原義務，工會收入由後端投影。已凍結案件缺少正式費率級距分解時，分解欄位回 null，不從新日曆捏造。

- 正式 Query 的月嫂應付取 Payroll 現有義務有效金額合計，工會收入以該結果及案件服務定價投影，不以個案政策的月嫂基準費率覆蓋各指派自己的正式結果。個案改價 Preview 仍計算候選影響，與正式 Query 分開。

- 未綁政策／個案覆寫的補助案件沒有另一個正式有效上限來源。定價 Query 不把讀取相容用的預設 120／80 視為已確認上限；Client Finance 與 Payroll 仍依已知服務時數及費率更新可計算結果，補助及未分配差額沿 22A 的 L 未知契約交原 owner 查核。

- 全額免自備依22A §2.3提供可持久讀回的重算結果，正式 Query 區分重算金額、原已入帳金額與待對帳差額；不以缺少負擔人把可計算服務費留在暫態候選。若既有資料模型缺少必要欄位，回報具體缺口，不以預設0或隱藏原價補足。
