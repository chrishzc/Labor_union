# 帳務稽核：共用讀取與顯示規則

基準：`4e6a6e197b447d32eb44e99711ce4188f153494f`（包含 #487）。本文件只記錄證據、修正方向及驗收，不改產品行為，不代表整套帳務已驗收。只使用合成資料。

## 已重現：我的薪資 LIFF 依主應付月份歸整案，漏掉後續分期

- 正式路徑：`api/routes/line_staff_self_service.py` 的 `/payouts` → `StaffPayoutSelfServiceQuery` → `infrastructure/mysql/staff_payout_self_service_query_repository.py`。
- `_SUMMARY_SQL` 和 `_TRANSACTIONS_SQL` 用主應付的 `obligations.due_date` 篩選，不讀 `staff_obligation_installments`。相對地，`infrastructure/mysql/accounts_payable_export_sources.py` 會用 `payroll_installments.py` 的 `installment_export_sql` 讀各分期日期；沒有分期才回到主應付。
- 從固定版本直接取 `_SUMMARY_SQL`，只替換參數佔位符，在隔離 SQLite 執行。合成案例總額 48,000 元，11 月客戶款 36,000 元已付，12 月補助款 12,000 元未付。11 月回傳整案 48,000 元（已付 36,000、未付 12,000）；12 月只回傳另一筆 8,000 元的一般薪資，完全沒有這筆 12,000 元。同資料集另一位月嫂的案件沒有出現。MySQL API、交易明細與 LINE 畫面尚未實跑，不能由此判定首次引入缺口的 PR。

## 修正方向

「我的薪資」、後台薪資顯示和付款清冊應共用 Payroll／Staff Payables 的薪資讀取與顯示規則：金額、期別、預計付款日、已付及剩餘金額都讀領域的同一份定義。先找出清冊既有分期資料能否供共用，避免 LIFF 或前端再算一次。畫面可各自排版；清冊保留其出款資格，LIFF 保留本人授權、唯讀、按月查閱，不把匯出篩選當成所有入口的規則。不得重複建立薪資、改銀行核銷、增欄或改資料庫。

## 驗收

| 情境與操作 | 通過條件 |
| --- | --- |
| 建立上述跨月兩段，從本人 LIFF 查 11 月、12 月，再與後台、付款清冊核對。 | 11 月呈現 36,000 元已付；12 月呈現 12,000 元未付，兩月不重複計入、不漏帳。原已付款紀錄不變。 |
| 以同月兩段、一般未分期及另一位月嫂案件為對照。 | 同月不重複加總；一般未分期維持原結果；不可看到其他月嫂資料。 |
| 從正式更正入口調整月嫂薪資，分別查抽屜、LIFF、清冊。 | 各入口讀同一個生效應付及分期，不重算或覆寫既有已付款。若只是更正客戶款，按領域規則處理，不直接複製到 Payroll。 |

## 仍在查核，未判為缺陷

- #466 案件帳務清單由既有 PR 處理；核對清單、單案是否由同一 Pricing／帳務定義取案件總額 T，不拿月嫂應付替代，也不把未知硬補成零。
- #469 補助代付由既有 PR 處理；沿用 Client Finance 差額與期別餘額，非現金代付不得改客戶現金或新增一般退款。正式入口、並行與沖銷結果以 #469 的實測為準。
- 全額免自備是否誤建工會退款、改班後是否只改預計日期而保留既有收付、手動調整是否由各薪資入口讀到同一生效金額，需逐一核對正式入口。未跑不得標成通過或已找到缺陷。

## 已核過的回歸證據

- 方案三：[#487 隔離 MySQL](https://github.com/chrishzc/Labor_union/actions/runs/46919661779/job/143597264578) 實跑 `97a0e3946486049a639b779c9bba8f89fc2b33f6`（PR 頭 `dc00ccc` 對當時 main）。具名 `test_confirmed_direct_preserves_normal_refund_entry_and_receipt` 通過；正式確認政府直付後沒建工會補助退款，原 48,000 元實收保留，另以既有人工一般退款入口核銷 500 元。該 500 元應退款義務是前置測資，這項沒有驗證「方案三完工時自動建立一般退款」。
- 同批 MySQL 隔離測試通過完工退款的 26 個具名情境，包含只匯入未核銷、提前完工、退款沖正、免退後再調整，以及方案二兩筆出款的不同次序。這批證據不涵蓋 LIFF 的薪資顯示與全部正式業務組合。
- 薪資更正現有 MySQL 案例會核對「人工生效金額保留」及「重新採用自動值」與付款清冊一致；沒有核對同一案例的 LIFF。保留已付款、另立調整或追回的情況要把各金額用途列清楚，不把畫面數字相同當成驗收。

## 新增：排班與帳務交界的回歸缺口

固定 main `4e6a6e1` 重跑四個排班／薪資讀取相關測試檔，69 passed、2 failed。

1. **測試失效，尚未證明產品錯誤。** `test_date_without_formal_assignment_is_not_projected_as_service_started` 還用兩個參數呼叫 `_service_started`，正式函式需要第三個 `status`，測試未跑到任何業務斷言。補齊正式狀態，重新驗有／無班表及尚未進服務中的反例，不改產品函式迎合舊呼叫。
2. **預覽候選狀態跟訂金阻擋不一致。** `test_formal_assignment_preserves_only_current_unpaid_override` 的正例未改條款，回傳「服務中」、無阻擋；改變客戶時薪的反例確實撤掉人工放行並回傳 `waiting_lock_conversion.deposit_required`，但候選生命週期仍回傳「服務中」而非測試預期的「洽談中」。`AssignmentPlanWorkflow` 在保存前會拒絕該阻擋，未證實有案件被錯誤寫成服務中。先核對正式 UI／API 是否會展示這個未生效候選，再決定是讀取問題或測試應對準原入口，不能停用訂金阻擋。驗收：同案未改條款可沿用有效放行；改時薪後 Preview／Apply 必須阻擋，不寫正式班表、不切細估、不建月嫂應付。

全額免自備另以固定 main 跑了 25 個共用規則／讀取契約案例，通過。包含只走月嫂應付、沒有工會客戶補助退款、錯誤來源不混入清冊；不是實際 MySQL 核銷或前端驗收。

## 新增：正式班表重算沒有共用同一個流程

固定 main 的檢查已看到三條協調路徑。這是共用流程的結構缺口，不等於三套薪資公式，也還沒證明每條路徑會算出不同金額。

| 情境 | 現有接法 |
| --- | --- |
| 正式配班 | `subsystems/scheduling/assignment_plan_workflow.py` 的 `_persist` 儲存班表，再依序提交 Client Finance 與 Payroll 的影響結果。 |
| 訂單條件更正需要換班表 | `subsystems/orders/terms_workflow.py` 的 `_persist` 依自己的預覽決定是否換班表、是否持久化各領域的差額。 |
| 確認實際開工日並重排 | `infrastructure/mysql/order_actual_start_repository.py` 的 `synchronize_accounting_after_actual_start` 另呼叫 `synchronize_client_charges` 與 Payroll rebuild。這條另外判斷是否已有 Payroll account，以及是否需要保護已核銷假日金額。 |

要求仍是所有「正式班表成功儲存」都透過同一份帳務重算契約；各入口可保有不同前置條件，不把「儲存成功」改成按鈕各算。先用同一組服務日期、已付款、未付款與雙倍薪案例實驗三條原入口，比對單案、預計付款日和既有核銷。重用現有 Client Finance 與 Payroll 各自的公式；確認差異後再決定最小共用範圍，不另造通用事件系統，也不要求金額與日期由同一函式計算。

## 新增：銀行明細可能把暫停出款的月嫂應付列為核銷候選

**證據狀態：** 已從 main `4e6a6e1` 確認候選與核銷門檻不同。尚未走真實入口重現畫面；沒有證據顯示款項會被錯誤核銷。

- [銀行明細候選](https://github.com/chrishzc/Labor_union/blob/4e6a6e197b447d32eb44e99711ce4188f153494f/subsystems/finance_import/query.py#L1327-L1391) 查月嫂、開放應付與月份，排除 `staff-handover:` 明細，但不檢查共用的 `staff_obligation_funding_not_held`。若該筆仍屬開放或部分已付，符合對象和月份，就可能被放入核銷候選。
- [自動配對](https://github.com/chrishzc/Labor_union/blob/4e6a6e197b447d32eb44e99711ce4188f153494f/infrastructure/mysql/finance_import_owning_domain_composite.py#L1255-L1290) 用 [共用的款源暫停條件](https://github.com/chrishzc/Labor_union/blob/4e6a6e197b447d32eb44e99711ce4188f153494f/infrastructure/mysql/staff_payable_correction_sql.py#L24-L31) 排除應付。此條件取案件最新帶有 `funding_review` 的正式服務歸屬更正／確認事件。即使人工指定候選，[Staff Payables Preview](https://github.com/chrishzc/Labor_union/blob/4e6a6e197b447d32eb44e99711ce4188f153494f/infrastructure/mysql/staff_payout_repository.py#L338-L355) 仍會以 `staff_installment_funding_unconfirmed` 擋住。要確認的是銀行明細是否讓人先選一筆已知不能核銷的應付，不是放寬寫入檢查。

**地端重現：** 選正式服務歸屬更正後、薪資款源仍待確認的案件。先核實最新事件的 `funding_review.obligation_ids` 含目標應付，且同筆應付仍開放或部分已付。用同月、同案、同月嫂的永豐待核銷款，在原銀行明細讀候選，再核對重新配對與 Staff Payables Preview。若明細提供該應付但 Preview 拒絕，判定候選規則不一致。正向對照是同條件但款源已正式確認的應付仍可配對；反向對照是款源未確認時沒有核銷事件、分配或餘額變動。若無法透過正式操作形成此前提，標為未重現，不為合成資料另設流程。

**最小修正方向：** 若地端重現，讓銀行明細沿用現有款源資格或明確標示暫不能核銷。不要刪除明細、繞過 Preview／Apply 的檢查或增修資料庫。
