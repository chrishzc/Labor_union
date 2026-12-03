# 修復工單：月嫂應付日期解耦、共用讀取口徑統一與唯一配對免勾選

> 實作工單草稿。這份 PR 記錄目標、查核點與驗收，不改現行規格、程式或資料庫。稽核依據見 [#492](https://github.com/chrishzc/Labor_union/pull/492)。

## 交接與界線

- #492 保留稽核證據。開始實作前先比對 Muse 已在做的跨月付款日、LIFF 分期與舊 LINE 規格，將可用成果接回同一份驗收清單，不另寫第二套邏輯。
- 附件檔案位置與行號是定位線索，開始實作時按當時的 `main` 核對。暫停應付的呈現、歷史日期回退、台新跨月核銷及舊資料補算，依下列驗收與現行規格先確認邊界。預計付款日有值不代表符合核銷資格；唯一候選免勾選也只進 Preview，不自動核銷。
- 此 PR 未執行正式資料回填、測試或部署；下列 pytest／Vitest 須在實作候選上取證。

## 工單原文

### 背景與目標

- 應付預計付款日只取決於服務結束日與是否全額免自備（預設服務結束月 +1 月 15 日；全額免自備 +2 月 15 日），與「補助方案是否已選擇」無關；已完工訂單不應出現 `due_date = NULL`（未定日期）。
- 消除 LIFF、每月帳務、抽屜、現金需求清冊對分期與暫停狀態的讀取口徑分裂。
- 銀行對帳在「單案、單月嫂、單筆未清月嫂應付」唯一配對時，直接帶入核對、不強制顯示勾選框（正式檢核仍由 Preview／Apply 把關）。

### 改動順序與修改清單

#### Phase 0｜規格裁決對齊（依 `15_正式規格索引與裁決總表.md` §1 先改規格）

- `.arch-map/requirements/03_Payroll_Domain.md`（L79、L102–107、L139）
  - §3.2（L79）：改為「有服務結束日即形成基準預計付款日（+1 月 15 日，全額免自備為 +2 月 15 日）；補助方案未定僅影響是否拆出補助分期，不使主應付付款日留空」。
  - §3.2.1（L102–107）：移除或拆離標註「實作候選，非已上線行為」的非現行段落。

- `.arch-map/requirements/05_Staff_Payables_Export_Domain.md`（L61、L75、L80）
  - §3.1（L61）：明定 LIFF 有分期時依 `staff_obligation_installments.due_date` 歸月、排除 staff-handover: 獨立列，並明確規範 funding_not_held 暫停中應付的顯示規則。
  - §3.3（L75、L80）：同步對齊「已完工歷史案有基準預計付款日，不因補助流向未明而留空」。

- `.arch-map/requirements/20_LINE客服與月嫂自助服務正式規格.md`（L135–146）與 `22B_帳務差額處置與工作台UI正式規格.md`（L70、L92）
  - 修正 20 §4.5 與 03/05/16 衝突的舊文案（發薪日 12/05 → 次月 15 日、寫死 -$15 → 0～100 元動態手續費、尾綴 -C/-S 拆單 → 單筆應付＋來源分期）。
  - 統一 20 §4.5／§5.1.1 與 22B §3.1／§3.3 關於「手動取消結算推播」與「期款催繳手動寄送」是否退役的矛盾。

#### Phase 1｜應付日期與補助方案解耦（寫入端＋讀回回退）

- `domains/payroll/payment_due_date.py`（L27–33）
  - is_full_subsidy_eligible 補入 "原住民"，對齊 15 §4.3 與 22A §2.3，避免舊路徑對原住民全額免自備案誤判並跳過日期計算。

- `subsystems/payroll/historical_baseline_obligation_sync.py`（L766–828 _funding_schedule）
  - 將「主應付基準日期（due_date）」與「補助分期（portions）」解耦：只要 completed_on（actual_end_date，若缺再視規格回退 end_date）存在，即依是否全額免自備計算 due_date。
  - 當 scheme 未定（L798–803）、staff_subsidy_reason 非空（L792–797）或多人分攤待確認（L805–810）時，僅維持 portions=()（不拆補助分期）並保留待核對提示，不再回傳 `due_date=None`。

- `infrastructure/mysql/payroll_rebuild_repository.py`（L403–431 _payment_due_date）
  - 有 completed_on 時，不再因 client_payable_ntd 暫缺（None 或非免自備的 0）就退回 existing（可能為 None），改預設算出 +1 月 15 日（確認全額免自備則 +2 月 15 日）。

- `infrastructure/mysql/staff_payout_repository.py`（L1683–1688、L910–923）
  - _query_obligation_rows（L1683–1688）：單一分期 remaining_ntd is None 或缺日期時，不將整筆 item['due_date'] 清為 None，改保留其他未付分期最早日期或回退主表 due_date。
  - 連動確認（L910–923 _verify_taishin_subsidy_month）：原邏輯在 due_date 全為 None 時直接 continue 放行；補齊 due_date 後，需確認台新補助跨月且無六碼的實務核銷是否仍應阻擋或改交單筆人工核對。

- `infrastructure/mysql/case_staff_accounting_repository.py`（L207、L286）
  - 組裝 StaffAccountingItem.due_date 時，改為依序回退：未清分期最早 due_date → `staff_obligations.due_date` → `orders.staff_payment_due_date`。

**既有舊資料補算**

- 依 `10_Global_保留資料Migration與Cutover_Subsystem.md` 針對已完工且 `staff_obligations.due_date IS NULL` 的現有案件補算基準 due_date（不覆寫已核銷／已有正式日期的紀錄）。

#### Phase 2｜多入口共用讀取口徑統一

- `infrastructure/mysql/staff_payout_self_service_query_repository.py`（L125–173）
  - `_SUMMARY_SQL` 與 `_TRANSACTIONS_SQL` 改透過 `infrastructure/mysql/payroll_installments.py` 讀取 staff_obligation_installments 的分期金額與 due_date（無分期才回退主應付）。
  - `_TRANSACTIONS_SQL` 補上 AND obligations.obligation_identity NOT LIKE 'staff-handover:%%'，與 `_SUMMARY_SQL` 對齊。
  - 兩段 SQL 依 Phase 0 裁決統一套用 staff_obligation_funding_not_held()（或明確標示暫停狀態）。

- `subsystems/finance_import/monthly_accounting.py`（L109–114、L161）
  - MonthlyAccountingQuery._items() 處理 case.staff_items 時，若存在 item.funding_portions，展開為各分期的 due_date 與金額歸月，避免方案一跨月補助款全擠在主應付月、次月漏列。

- `subsystems/staff_payables/cash_requirements_query.py`（L141–145）
  - 當 confirmation_required 且 not case.confirmed_subsidy_plan 時，若 case.subsidy_ntd 與 case.planned_end_date 已知，保留唯讀預估金額與預計日期（不覆寫成 None），僅在 pending_reasons 標註方案待確認。

#### Phase 3｜唯一配對不強制勾選框

- `subsystems/finance_import/query.py`（L1560–1615）
  - 在案件唯一（len(cases) == 1）、月嫂唯一（target_staff_id is not None）、且本案未清月嫂應付僅 1 筆（len(scoped_rows) == 1）時，直接選定該筆 obligation_identity 且不設 `requires_selection: True`（解除目前必須同月且金額差 <= 100 元才免勾選的過度限制）。
  - 僅當 len(scoped_rows) > 1（多筆候選）時才設 `requires_selection: True`。

- `ui_react/src/components/FinanceCaseAccounting.tsx`（L353–354、L551–566）
  - `requiresSelection === false` 時不顯示核取方塊，直接載入 StaffPayoutRemediationWorkbench，並在上方以唯讀摘要呈現該唯一款項的金額與預計付款日。

#### Phase 4｜需同步更新的既有測試

**應付日期規則變更：**

- `tests/domains/payroll/subsystems/payroll/modules/historical-service-accounting/unit/test_historical_baseline_obligation_sync.py`（L52、L103、L221、L280、L317、L343、L534、L595、L624）

- `tests/domains/payroll/subsystems/payroll/integration/test_payroll_rebuild_workflow.py`（L121、L498、L516）

- `tests/domains/staff-payables/subsystems/staff-payables/integration/test_historical_payroll_reconciliation_decoupling_mysql.py`（L440、L987、L1745）

- `tests/domains/finance-import/subsystems/finance-import/integration/test_statement_workspace.py`（L367、L430）

**唯一配對免勾選變更：**

- `tests/domains/finance-import/subsystems/finance-import/integration/test_finance_import_query.py`（L648、L782、L1114、L1601、L1653）

- `ui_react/src/tests/domains/finance-import/subsystems/finance-import/modules/statement-workspace/bank_reconciliation_workspace.test.tsx`（L832、L1034、L1586）

- `ui_react/src/tests/domains/finance-import/subsystems/finance-import/modules/statement-workspace/compact_case_drawer.test.tsx`（L1424、L1448，以及若前端加單筆免勾選防呆時一併檢視 L430、L546、L747、L915、L1073、L1206）

### 驗收條件（Acceptance Criteria）

1. 已完工、補助方案未定、非全額免自備案件（例如「一般市民 40h、胎數待確認」案例）：建帳／同步後 `staff_obligations.due_date` 為服務結束月 +1 月 15 日，對帳抽屜顯示確切日期而非「未定日期」。
2. 原住民全額免自備案件（H <= L）：走 payment_due_date.py 舊路徑與新計價路徑皆一致產出服務結束月 +2 月 15 日。
3. 方案一跨月分期（如 11 月自備 36,000＋12 月補助 12,000）：LIFF「我的薪資」、每月帳務「到期款進度」與應付清冊在 11 月與 12 月呈現相同金額與筆數；LIFF 摘要與明細加總一致且不混入暫停中應付。
4. 銀行對帳唯一配對：單案、單月嫂、單筆未清月嫂應付（即使跨月或金額差超過 100 元待選方案一／部分付款），開啟核對交易直接進入核銷預覽、不顯示勾選框；多筆未清應付時仍正常顯示勾選框。
5. 既有已核銷保護：已形成付款或核銷關聯的原義務與原 due_date 不被重算覆寫；相關 pytest 與 Vitest 全數通過
