# Module: historical-service-accounting

## Parent
- domain: `client-finance`
- subsystem: `client-finance`

## Responsibility
由歷史逐月嫂服務天數總量、案件 `client_payment_terms` 費率快照與正式補助政策推導客戶單薪應收及比例樓層費。天數更正依同一外層交易的差額計畫同步未結清原期款（由後往前分攤）或保存待核對差額，保留原收付款、核銷與已結清／人工鎖定保護；舊版未同步案件亦可於差額處理查詢歷史計算基準並採用最新計算。

## Implementation
- `domains/client_finance/historical_obligation_calculation.py`
- `infrastructure/mysql/historical_service_accounting_repository.py` — reads calculation inputs and persists the Orders comparison snapshot.

## Contracts
- `.arch-map/requirements/27_歷史訂單生命週期與服務天數帳務正式規格.md`

## Verification
- test_root: `tests/domains/client-finance/subsystems/client-finance/modules/historical-service-accounting/`
- 靜態來源（`domains/client_finance/historical_obligation_calculation.py` L35–101）：驗證服務天數、每日工時及費率，按補助身分分支計算服務應收，再加上傳入的歷史樓層費以產生候選。此處不證明上游樓層費分攤、快照保存、正式更正或實際結算。

## Change triggers
Reconcile when historical service-volume pricing, subsidy/self-pay split, correction direction or owner-version contract changes.
