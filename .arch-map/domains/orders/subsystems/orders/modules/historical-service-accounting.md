# Module: historical-service-accounting

## Parent
- domain: `orders`
- subsystem: `orders`

## Responsibility
接受人員確認的實際服務天數，保存 immutable revision 及帳務比較快照。歷史服務完成案件確認天數時，於同一外層交易沿既有 `historical_repricing_plan` 與原帳務差額寫入器同步未結清客戶期款與月嫂應付，缺來源或已結清／人工鎖定項目保留原款項並標示待核對。
歷史多人服務歸屬透過既有 Preview／Apply 在同一交易保存各人天數、委派 Payroll 應付及 Staff Payables 追償，並在必要時重開歷史帳務。已完工歷史案提交可證實的逐人日期時，委派 Scheduling 保存正式班表。只有起訖或天數時維持原服務量處理。
費率可計算而原實付證據不足時，沿歷史天數事件及收據保存待核對，並阻擋再次結清。補齊原核銷後，沿同一 Preview／Apply 依目前天數接續帳務。

## Implementation
- primary:
  - `domains/orders/historical_service_accounting.py` — 候選要求傳入的每筆指派恰有一筆正整數天數；缺漏、重複或人員不符會拒絕。
  - `domains/orders/floor_fee.py`
  - `subsystems/orders/historical_service_accounting_workflow.py`
  - `infrastructure/mysql/historical_service_accounting_repository.py`
- entrypoints:
  - `api/routes/historical_service_accounting.py`（提供 `GET /historical-service-accounting`、`POST /attribution/{preview,apply}` 與 `/precision-restart/*`；獨立天數 `POST /preview`・`/apply` 已自路由與 OpenAPI 移除）
  - `api/dependencies/historical_service_accounting.py`
  - `api/schemas/historical_service_accounting.py`
  - `ui_react/src/components/HistoricalServiceAttributionPanel.tsx`
  - `ui_react/src/api/orders/historical_service_accounting_client.ts`
- schema:
  - `db/schema_parts/215_historical_service_accounting.sql`
  - `db/schema_parts/1028_historical_service_accounting.sql`
  - `db/schema_parts/1046_client_zero_obligation_establishment.sql` — legacy schema history for zero baseline obligations.
  - `db/migration_releases/labor_union_2026_09_01_historical_service_accounting_v1.json`

## 歷史服務完成後更正

既有歷史服務歸屬 Query／Preview／Apply 接受按已採納指派的實際起訖、時段及每日時數。已有天數基準的更正保存於歷史天數事件的 `result_snapshot.service_facts`，已知的逐人工時保存於既有 day items；不建立逐日班表、不改原完工事件或訂單狀態。未送出的指派沿用已採用的各人資料，天數不由日期跨度推定。服務資料的新例外只適用歷史服務完成，既有天數、樓層費與服務歸屬入口保留。可確認的帳務差額交原 owner，待核對與更正在同一外層交易保存。驗收依[歷史服務完成後更正](../../../../../requirements/27_歷史訂單生命週期與服務天數帳務正式規格.md#historical-completed-fact-correction)。

部分指派歸屬未知但已有歷史天數事件時，保留原比較基準與既有 items，只保存可確認的服務事實，未知天數與工時不補零。初始多人案件沒有天數事件時，沿現有單次命令機制保存可確認的指派事實：`historical_completed_service_facts/v1` 以案件命令 claim 與採納收據身分綁定，在同一交易保存待核對及正式操作收據，不建假天數事件。Query 讀回同一次採納最新更正；Preview 綁其版本，避免舊預覽覆寫。回執的整案比較欄位維持 null，既有天數 revision 不前進。已有正式天數基準後，後續更正沿既有 day event／items；不新增 migration。

尚無正式工作班次時，原服務歸屬入口接受有依據的全案實際開始日更正。Orders 在同一交易更新實際開始日與版本，並保存更正回執。正式班表在保存時同步最早工作日至 Orders，並由該班表收據保存可核對期間的下限供後續更正。Query 同時提供全案實際開始日與日曆期間。

## Dependencies
- outbound: `scheduling/schedule-generation` — 沿用 `infrastructure/mysql/scheduling_replacement_writer.py` 保存已完工歷史案的有效正式班表。正式指派透過排班血緣追溯歷史帳務指派。
- outbound: `client-finance/historical-service-accounting` — 計算客戶端比較金額。
- outbound: `payroll/historical-service-accounting` — 計算逐指派比較金額。
- outbound: `payroll/assignment-terms-impact` — 以歷史各人服務量建立或更正應付，保留原核銷及追償來源。
- inbound: authenticated historical-order administration（查詢／人工處理）。

## Contracts
- `.arch-map/requirements/27_歷史訂單生命週期與服務天數帳務正式規格.md`

## Verification
- test_root: `tests/domains/orders/subsystems/orders/modules/historical-service-accounting/`

## Change triggers
Reconcile when historical day-count revisions, completed-order eligibility, comparison inputs, API/UI resource or schema changes.
