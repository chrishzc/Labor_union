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

## 待證：正式薪資明細能否在款源未確認時成立

**業務前提（已確認）：** 薪資結果只有粗估或細估，不存在「款源未確認」的第三種薪資結果。粗估讀案件條件；正式班表成功儲存後，細估讀該月嫂的正式服務歸屬與應計項目，不等實際開工。第三步詢問意願時仍只是粗估預覽，不建立正式應付。正式薪資、主應付日期及補助分期分開看。已完工且正式結束日與日期規則所需事實齊全時，只差補助方案不能擋建帳，也不代表補助分期已確定或可核銷。不要為人工造出的異常狀態新增顯示、配對或核銷流程。

**靜態觀察：** [候選查詢](https://github.com/chrishzc/Labor_union/blob/4e6a6e197b447d32eb44e99711ce4188f153494f/subsystems/finance_import/query.py#L1327-L1391) 沒有使用[自動配對的款源暫停條件](https://github.com/chrishzc/Labor_union/blob/4e6a6e197b447d32eb44e99711ce4188f153494f/infrastructure/mysql/staff_payable_correction_sql.py#L24-L31)；[核銷預覽](https://github.com/chrishzc/Labor_union/blob/4e6a6e197b447d32eb44e99711ce4188f153494f/infrastructure/mysql/staff_payout_repository.py#L338-L355) 仍會拒絕被暫停的應付。這只證明讀取條件不同，不證明現行正式入口能產生該狀態，也不證明曾錯誤核銷。

**地端查核順序：** 先用同一一般案驗證：未儲存正式班表時讀粗估；成功儲存即切細估，即使尚未開工；只改粗估天數而未成功更新正式班表，不用新天數覆蓋細估。後台與本人 LIFF 應讀同一份適用薪資結果；薪資顯示不等於銀行已付款或已核銷。再用正常建帳及正式服務歸屬更正入口，追蹤何時產生正式薪資明細、何時確定款源。對照更正後最新事件的 `funding_review.obligation_ids` 和同筆正式應付，區分原已成立的應付、差額調整列及更正預覽。不要直接插入合成暫停標記來證明業務可達。若正式操作可達，先定位是哪個寫入入口破壞「有正式明細就有款源」的規則，再決定最小修法；若只有人工造資料才可觸發，維持正常流程，不立候選清單修正項。正式入口尚未實測。

## 追查結果：現行寫入仍可出現款源未確認

查核 `main` 固定版 `91eb9d94848df4e30e0b6eda94adc3e37f970e18`。上一節的靜態觀察仍成立，但「只靠人工造狀態才可能觸發」不成立於所有路徑：下列兩條正式寫入就有相關分支。沒有查正式資料，未重跑 MySQL 或 UI。以具名測試合成前置事實，不把測資特例當作要保留的業務規則。

| 入口 | 查到的行為 | 最小修法 |
| --- | --- | --- |
| 歷史完工案：補建月嫂薪資，單人及多人 | [單人](https://github.com/chrishzc/Labor_union/blob/91eb9d94848df4e30e0b6eda94adc3e37f970e18/subsystems/payroll/historical_baseline_obligation_sync.py#L287-L324)、[多人](https://github.com/chrishzc/Labor_union/blob/91eb9d94848df4e30e0b6eda94adc3e37f970e18/subsystems/payroll/historical_baseline_obligation_sync.py#L514-L534)都只在**已有應付**時，遇到沒有付款日就保留舊帳；**沒有應付**時，仍建立正式應付、付款日留空。原因又要分開：缺實際結束日、[款源／分攤無法確定或衝突](https://github.com/chrishzc/Labor_union/blob/91eb9d94848df4e30e0b6eda94adc3e37f970e18/subsystems/payroll/historical_baseline_obligation_sync.py#L766-L828)。現有 [MySQL 具名案例](https://github.com/chrishzc/Labor_union/blob/91eb9d94848df4e30e0b6eda94adc3e37f970e18/tests/domains/staff-payables/subsystems/staff-payables/integration/test_historical_payroll_reconciliation_decoupling_mysql.py#L1512-L1518)甚至把「另一位已有結算、剩餘款源衝突時仍新增應付」[列為預期，並回讀正式帳](https://github.com/chrishzc/Labor_union/blob/91eb9d94848df4e30e0b6eda94adc3e37f970e18/tests/domains/staff-payables/subsystems/staff-payables/integration/test_historical_payroll_reconciliation_decoupling_mysql.py#L1681-L1730)。 | **以 [#493 Phase 1](https://github.com/chrishzc/Labor_union/pull/493) 取代原先「先有完整付款安排才建帳」的建議。** 已完工且日期所需正式事實齊全，依共用全額免自備規則形成主應付日期（一般次月 15 日、全額免自備次次月 15 日）。只缺補助方案仍建帳；不猜分期、不放行核銷。缺正式事實或正式金額／分攤證據衝突，回報缺項、保留原檢核。不要阻擋同案另一筆條件已齊的應付；既有支付不動，不從銀行日期猜，不把缺值填成 0。 |
| 一般案：正式服務歸屬更正／代班，涉及人工拆款 | [預覽](https://github.com/chrishzc/Labor_union/blob/91eb9d94848df4e30e0b6eda94adc3e37f970e18/subsystems/orders/official_service_date_correction_workflow.py#L488-L502)遇到受影響的舊應付有非自動級距的拆款，或已有待確認事件，就進第二階段。[更正 Apply](https://github.com/chrishzc/Labor_union/blob/91eb9d94848df4e30e0b6eda94adc3e37f970e18/subsystems/orders/official_service_date_correction_workflow.py#L283-L303)會提交，[寫入](https://github.com/chrishzc/Labor_union/blob/91eb9d94848df4e30e0b6eda94adc3e37f970e18/infrastructure/mysql/official_service_date_correction_repository.py#L453-L490)先換正式班表，只存薪資費率快照、不更新正式應付，並把受影響的**既有**應付記成款源待確認。直到[另一個確認入口](https://github.com/chrishzc/Labor_union/blob/91eb9d94848df4e30e0b6eda94adc3e37f970e18/infrastructure/mysql/official_service_date_correction_repository.py#L397-L450)才更新應付與分期。不是新建一筆無來源的薪資，而是班表和應付分兩次生效。 | 能由既有正式方案及歸屬唯一推算就重用同一規則，讓班表、正式應付及付款分期在原更正 Apply 同時生效。不能唯一推算時，不猜人工拆款；先核對能否在同一次更正預覽確認原有拆款資料，若仍不足則先不提交這次正式更正，保留原班表、原款源與已付款。先驗現有入口再定最小改動，不能只讓核銷下拉選單變乾淨。 |
| 已核銷舊帳：銀行來源無法辨認，或分期與付款金額互相矛盾 | [既有核銷證據投影](https://github.com/chrishzc/Labor_union/blob/91eb9d94848df4e30e0b6eda94adc3e37f970e18/infrastructure/mysql/staff_payout_repository.py#L1464-L1527)也會回未確認；這是無法證實某筆**舊付款**應歸哪一段，不等於新薪資建帳時沒決定款源。尚未查到現行合格自動核銷會寫入這種資料。 | 保留證據檢查；只按原銀行紀錄／核銷分配逐案校正，不把舊付款推定成某銀行，更不改實際付款。若正常人工核銷能寫出無來源分配，再追該寫入入口，不能一律放行。 |

**地端驗收重點**

1. 歷史案由原補建 API 重跑具名 MySQL 情境。正例：正式結束日與資格已足而只缺補助方案，仍建具明確日期的主應付，不猜補助分期；有正式分期與款源證據才按既有門檻核對銀行及月份。負例：若缺必要日期事實或正式金額／分攤衝突，回報原因，不把預設日期當作完整付款安排；另一位已結算的薪資和銀行紀錄不變。補齊條件後重送一次只建一筆。測試不能直接插入目標異常列來充當結果。
2. 一般案先用既有正式入口建立一般／方案一不同款源及分期，再透過正式服務歸屬更正或代班異動操作。先驗有足夠資料時，班表、應付、各分期付款日一起生效；按永豐客戶款、台新補助各自核銷，未跨用途，已付款不被覆寫。反向案例在無法推定人工拆款時，原班表與原正式帳不能一新一舊。不要人工寫入 `funding_review` 充當重現。
3. 另驗一般無補助、一般有補助三種方案、全額免自備，以及原已結算的歷史帳。公式與顯示分別驗粗估／細估；缺事實與銀行核銷證據不變成第三種薪資結果。此版未改產品、API、DB 或核銷門檻。

### 歷史方案二：現有衝突案例的確切原因與限制

- [測試對照](https://github.com/chrishzc/Labor_union/blob/91eb9d94848df4e30e0b6eda94adc3e37f970e18/tests/domains/staff-payables/subsystems/staff-payables/integration/test_historical_payroll_reconciliation_decoupling_mysql.py#L1504-L1518)：兩案均為已確認方案二，客戶已付 12,800，補助 5,600。正常對照中 A 舊應付及已付是 7,200、B 待補建 5,600，合計 12,800，B 的預計付款日正常。衝突組**刻意**把 A 的舊應付和實付都改成 7,201，其餘不變，合計為 12,801。
- [比對位置](https://github.com/chrishzc/Labor_union/blob/91eb9d94848df4e30e0b6eda94adc3e37f970e18/infrastructure/mysql/accounting_workspace_repository.py#L334-L342)會比較補助帳務的正式金額與完整薪資合計；[規則](https://github.com/chrishzc/Labor_union/blob/91eb9d94848df4e30e0b6eda94adc3e37f970e18/domains/staff_payables/subsidy_handoff.py#L68-L73)刻意拒絕矛盾來源。取固定版本的純判定函式驗兩組：7,200 組沒有 staff blocker，7,201 組回「正式客戶計價與月嫂應收來源互相矛盾」。這不是完整 API／MySQL 實跑，也沒有證明正常操作會產生多出的 1 元。
- 不能把此案例定義成一般流程，也不要為它新增補助或人工確認步驟。正常對照仍應照原路徑建帳。對已存在的矛盾，只核對正式計價、原應付／已付與服務歸屬；先不讓補建新增無付款安排的正式應付，不改已付或硬讓兩個合法不同口徑的金額相等。另查正常更正是否會留下相同的口徑差異，待原入口證據再定修哪個來源。

### 歷史單人、多人：先核對服務天數的來源，不用款源檢核代替

按本次要核對的業務流程：歷史單人沒有正式排班時以案件條件粗估；歷史案更正成多月嫂並已成功儲存正式排班時，按每人的正式班表細估，仍沿用歷史計薪規則，不補算歷史雙倍薪。不要為舊資料補造班表。

現行補建不完全按這條分流：[單人](https://github.com/chrishzc/Labor_union/blob/91eb9d94848df4e30e0b6eda94adc3e37f970e18/subsystems/payroll/historical_baseline_obligation_sync.py#L257-L281)依序讀歷史更正明細、案件總天數、班表天數；[多人](https://github.com/chrishzc/Labor_union/blob/91eb9d94848df4e30e0b6eda94adc3e37f970e18/subsystems/payroll/historical_baseline_obligation_sync.py#L427-L440)優先採每人歷史明細、沒有才讀生效班表，兩者均無時不拿整案天數攤給同一人。更早已有正式歷史歸屬更正事件時，[補建直接回讀更正後應付](https://github.com/chrishzc/Labor_union/blob/91eb9d94848df4e30e0b6eda94adc3e37f970e18/subsystems/payroll/historical_baseline_obligation_sync.py#L174-L192)，不再跑上述兩支。此處是否有實際錯取，需要用正式更正入口儲存後回讀；不從讀取優先序推定已算錯。前述方案二 +1 元衝突來自測試欄位被刻意改動，與粗估／細估模式切換無關。

## 舊規格與舊模組清理（非正常流程不列缺口）

本節以目前決策對照 `main` `91eb9d94848df4e30e0b6eda94adc3e37f970e18`，將**規格互斥**、**正式入口仍在使用的舊行為**、**可刪除的孤立實作**分開。先找現行入口、呼叫者、正式驗收與資料讀回，再決定取代、合併或刪除。此輪沒有實際刪檔或修改產品，沒有宣告任何核心模組已無使用者。

| 清理對象 | 現況與處置 |
| --- | --- |
| Payroll §3.2 舊規格及對應架構書 | [正式需求 03 §3.2](https://github.com/chrishzc/Labor_union/blob/91eb9d94848df4e30e0b6eda94adc3e37f970e18/.arch-map/requirements/03_Payroll_Domain.md#L76-L79) 和[歷史薪資架構書](https://github.com/chrishzc/Labor_union/blob/91eb9d94848df4e30e0b6eda94adc3e37f970e18/.arch-map/domains/payroll/subsystems/payroll/modules/historical-service-accounting.md#L11-L21) 明寫「先建正式應付，款源／分期／付款日後補」。不是程式偶然漏接，而是舊契約；應隨新版將該條、架構敘述、舊正向測試與現行入口一起改掉。**保留**單人歷史案件不用補造班表的計薪、原應付與已核銷承接、逐人來源及重送防重。不因刪舊規格一併刪掉歷史補建入口。 |
| 正式更正服務歸屬／代班後另確認人工拆款 | [正式需求 03](https://github.com/chrishzc/Labor_union/blob/91eb9d94848df4e30e0b6eda94adc3e37f970e18/.arch-map/requirements/03_Payroll_Domain.md#L134-L140) 仍要求保存人工分期的待核對，[歷史需求 27](https://github.com/chrishzc/Labor_union/blob/91eb9d94848df4e30e0b6eda94adc3e37f970e18/.arch-map/requirements/27_%E6%AD%B7%E5%8F%B2%E8%A8%82%E5%96%AE%E7%94%9F%E5%91%BD%E9%80%B1%E6%9C%9F%E8%88%87%E6%9C%8D%E5%8B%99%E5%A4%A9%E6%95%B8%E5%B8%B3%E5%8B%99%E6%AD%A3%E5%BC%8F%E8%A6%8F%E6%A0%BC.md#L120-L126) 也允許先存班表、薪資待核對。核對一般和歷史兩條入口各自採用哪些句子。若共用流程接管並實測通過，再移除「正式班表已生效但薪資仍待第二次確認」的舊規格、畫面、獨立 Apply 及工作流中只為此行為存在的分支。現有 [funding-review 路由](https://github.com/chrishzc/Labor_union/blob/91eb9d94848df4e30e0b6eda94adc3e37f970e18/api/routes/official_service_date_correction.py#L131-L163) 仍可被正式呼叫，不能先當死碼刪掉；已保存待處理事件是否仍需讀回／結束，要先從可用測試或歷史遷移契約核對，不私自刪 DB 事件。 |
| 驗收資料與舊測試 | 方案二人為改成 7,201 元的資料，只是負向測試；不當作現場漏帳、不新增人工流程來處理。改掉把「寫出一筆未安排付款的正式應付」當通過的斷言，保留正常 7,200＋5,600 與已付款不變的對照。既有銀行沖正、真實來源檢查及跨月分期不能跟著刪。 |

清理驗收：一般／歷史正式入口、粗估／細估、方案一分銀行及已付款保護仍按原業務通過；同一份生效班表不再有兩套重算分支。每個刪除項需有替代入口與引用檢查；沒有證明不再被正式使用的先保留。來源不足的歷史紀錄只保留資料核對責任，不因此擴張正常畫面或流程。

## 12/03 對齊後追查：同日換人與真正改期不能共用同一個「不改帳」判斷

查核版 `30c4ee375a9dab37400732072c9b705c947a46f9`。靜態追蹤正式入口，未使用正式資料，也未跑 MySQL／LINE 場景。後續更新本 PR 前先讀遠端最新 head（含 Gemini 的提交／留言）及 main；以正常合併更新草稿分支、不強推，舊證據保留當時 SHA，新結論另標重查基準。

1. **原日換人是應保留的行為，不是缺口。** [Scheduling 規格 §3.4.1](https://github.com/chrishzc/Labor_union/blob/30c4ee375a9dab37400732072c9b705c947a46f9/.arch-map/requirements/02_Assignments_Scheduling_Domain.md#L124-L130) 明定同一天由別人代班，客戶原應收和到期日要保留。共用帳務重算應能判定「客戶端這次無變更」，不等於每條入口都要重寫客戶帳。
2. **真正改期且跨完工月份，普通未付薪資的預計日可留在舊月。** [服務歸屬更正](https://github.com/chrishzc/Labor_union/blob/30c4ee375a9dab37400732072c9b705c947a46f9/subsystems/orders/official_service_date_correction_workflow.py#L397-L445) 的 `upcoming` 能提交不同日期；[Apply](https://github.com/chrishzc/Labor_union/blob/30c4ee375a9dab37400732072c9b705c947a46f9/infrastructure/mysql/official_service_date_correction_repository.py#L453-L498) 換班表、寫 Payroll，並把案件結束日改成新班表最後一天。可是同一月嫂未付款的原義務，[Payroll 更正](https://github.com/chrishzc/Labor_union/blob/30c4ee375a9dab37400732072c9b705c947a46f9/subsystems/payroll/terms_impact.py#L409-L429) 關閉重建時把舊義務 `root.due_date` 傳給新義務；[付款分期](https://github.com/chrishzc/Labor_union/blob/30c4ee375a9dab37400732072c9b705c947a46f9/infrastructure/mysql/payroll_installments.py#L69-L94) 會用新班表最後一天重算**有分段計薪的部分**，對不分段的薪資直接略過。這是目前找到的分支差異，不表示所有改期都會留舊日。
   - 地端正例：從後台「多月嫂排班」使用正式編輯，讓同一位月嫂的最後服務日由某月 30 日移至次月 1 日；同案無假日額外調整，已建一般非分段薪資且尚未付款。查新班表及新生效薪資義務：例如從 11/30 改到 12/1，原預計 12/15 應改為次年 1/15，原有實付紀錄應不變。用同日換人保留客戶日期、同月改期仍同一薪資付款月、已付款不覆寫、有分段從新班表計日期作對照。若正式介面限制此種改期，請從正式 API 驗條件；若也拒絕，不認定業務入口可達。
   - 最小方向：只更正未付、安全可重算的預計日期，取有效替代班表與既有 Payroll 付款日期規則。不能把舊日期直接搬至新義務，也不能把已實付日期或原核銷連結替換。一般排班、實際開工／改期、正式更正共用同一份生效班表及規則，不先新增日期欄。
3. **另外留一項查證，不先判錯：** 同一路徑的 [排班預覽](https://github.com/chrishzc/Labor_union/blob/30c4ee375a9dab37400732072c9b705c947a46f9/subsystems/orders/official_service_date_correction_workflow.py#L469-L495) 會把原班次的雙倍標記跟著舊日移動，[排班 writer](https://github.com/chrishzc/Labor_union/blob/30c4ee375a9dab37400732072c9b705c947a46f9/infrastructure/mysql/scheduling_replacement_writer.py#L250-L261) 照該標記寫入；[Payroll](https://github.com/chrishzc/Labor_union/blob/30c4ee375a9dab37400732072c9b705c947a46f9/subsystems/payroll/terms_impact.py#L458-L464) 卻重新用啟用假日過濾。下一步用原入口驗平日移到已啟用假日、已啟用假日移回平日，觀察正式班表旗標和雙方帳務是否同口徑。已正式收付時保留兩方原帳，不把政策保護當成錯誤；沒有證明畫面或客戶應收真受影響前，不刪除舊分支。

### 實跑查證：非分段薪資跨月改班，舊日期已進入新應付投影

查核 `30c4ee375a9dab37400732072c9b705c947a46f9`。抽取固定版 Payroll 更正判斷、[應付投影寫入](https://github.com/chrishzc/Labor_union/blob/30c4ee375a9dab37400732072c9b705c947a46f9/infrastructure/mysql/payroll_terms_writer.py#L336-L377)、非分段不寫付款分期的分支與[共用付款日公式](https://github.com/chrishzc/Labor_union/blob/30c4ee375a9dab37400732072c9b705c947a46f9/domains/payroll/tiered_rates.py#L29-L32)。只把 SQL 參數佔位符改成 SQLite 可執行形式；測資是隔離的虛構單案、單一月嫂、原有未付應付，沒有客戶資料。付款日預期獨立由共用公式算出，再讀回資料表中的新應付判斷差異。

| 情境 | 正確結果 | 實際資料表／判定 |
| --- | --- | --- |
| 跨月：2027/11/30 改到 12/1，原應付 NT$10,000 未付、不分段 | 新應付預計 2028/1/15 | 原應付取消；新應付仍開放、金額仍 10,000，日期 **2027/12/15，重現**。 |
| 同月對照：2027/11/29 改到 11/30，原應付未付 | 仍 2027/12/15 | 新應付 2027/12/15，對照通過。 |
| 已付對照：同樣跨月、原金額全額核銷、薪資金額不變 | 不取消、不改原日期及付款分配 | 原應付保留 2027/12/15，原付款連結仍在，對照通過。 |

這已證明舊日期由 Payroll 在產生更正動作時帶入、又被 writer 寫進**新應付**，不是 LIFF／抽屜才讀錯。仍未走正式 Apply、MySQL、前端或重新配對；正式入口驗收同案比對班表最後一天、新應付 `due_date`、付款清冊／銀行配對月份與原付款連結。保持一般無雙倍薪、不含人工拆款；這個重現不代表其他情境已驗。修正仍只應改未付的新預計日期，不改已付原始帳。

## 對照使用者提供的獨立覆核（同版 `30c4ee375a9dab37400732072c9b705c947a46f9`）

| 項目 | 交叉結果 |
| --- | --- |
| LIFF 暫停核銷款 | **已確認條件不同，未證實本人查閱違規。** [LIFF 有日期及未排日期的摘要／交易 SQL](https://github.com/chrishzc/Labor_union/blob/30c4ee375a9dab37400732072c9b705c947a46f9/infrastructure/mysql/staff_payout_self_service_query_repository.py#L125-L222) 沒用款源暫停篩選；[出款清冊](https://github.com/chrishzc/Labor_union/blob/30c4ee375a9dab37400732072c9b705c947a46f9/infrastructure/mysql/accounts_payable_export_sources.py#L449-L461) 有，Staff Payables 在正式出款預覽另擋。出款資格不等於本人能否查閱原薪資或原付款。先處理正常建帳／更正造成的暫停，再核對正式讀取契約，不能靠套用 WHERE 把過往薪資與收付從本人畫面刪掉。 |
| LIFF 更正列混入交易 | **隔離 SQL 重現條件差，不代表正常寫入可達。** 摘要排除 `staff-handover:`，有日期、未排日期的交易 SQL 都沒排除。程式依指派、案件、付款日把交易併入已存在的摘要，所以落在相同分組才會混入；沒有對應摘要的孤立交易不會另外顯示。兩組合成資料（同一付款日及無付款日）均重現：摘要實付 1,000，交易帶出 1,000 及 2,000，另一位月嫂資料未帶入。但 2,000 的更正列付款連結是刻意植入；[正式出款的義務載入](https://github.com/chrishzc/Labor_union/blob/30c4ee375a9dab37400732072c9b705c947a46f9/infrastructure/mysql/staff_payout_repository.py#L630-L645) 排除更正列。須先查其他合法歷史來源是否能留下這種連結，若無就只作契約反例，不把它當現行 UI 缺陷。 |
| 手動選案與無付款日期 | **已確認手動導向可用，不等於可自動核銷。** [銀行明細](https://github.com/chrishzc/Labor_union/blob/30c4ee375a9dab37400732072c9b705c947a46f9/subsystems/finance_import/query.py#L1598-L1615) 在 `due_date_missing` 仍回 `requires_selection: true`，這是保留原入口；[自動配對](https://github.com/chrishzc/Labor_union/blob/30c4ee375a9dab37400732072c9b705c947a46f9/infrastructure/mysql/finance_import_owning_domain_composite.py#L1348-L1371) 仍不猜付款月份。接著驗原手動 Preview／Apply 在缺正式付款日時的實際回應；在那之前，不能從 `requires_selection` 推斷它會正式入帳。 |
| 規格連結、版本、CI | 已確認 main 的規格 27 為「歷史訂單生命週期與服務天數帳務正式規格」；目前本文件的連結已是正確檔名。草稿基底已對齊本版；較舊 SHA 是先前證據固定版本，不改寫成最新實跑。確認 [main 的 Python push CI](https://github.com/chrishzc/Labor_union/actions/runs/47021260391) 通過；Historical job 只接 PR 與手動執行，不以這個 push CI 算 MySQL 或端到端通過。 |

## 獨立覆核續查：舊規格、仍掛載的遷移入口與刻意退役路由

基準 `30c4ee375a9dab37400732072c9b705c947a46f9`。原始碼／規格查核，未呼叫正式端點，也未改產品。覆核已校正規格 27 檔名，這筆不列成文件缺陷。

| 分類 | 證據與處置 |
| --- | --- |
| 現行但與新目標衝突 | [Payroll 03 §3.2](https://github.com/chrishzc/Labor_union/blob/30c4ee375a9dab37400732072c9b705c947a46f9/.arch-map/requirements/03_Payroll_Domain.md#L76-L79)、[歷史服務 27 §6.3.1](https://github.com/chrishzc/Labor_union/blob/30c4ee375a9dab37400732072c9b705c947a46f9/.arch-map/requirements/27_%E6%AD%B7%E5%8F%B2%E8%A8%82%E5%96%AE%E7%94%9F%E5%91%BD%E9%80%B1%E6%9C%9F%E8%88%87%E6%9C%8D%E5%8B%99%E5%A4%A9%E6%95%B8%E5%B8%B3%E5%8B%99%E6%AD%A3%E5%BC%8F%E8%A6%8F%E6%A0%BC.md#L119-L126) 和[歷史薪資架構](https://github.com/chrishzc/Labor_union/blob/30c4ee375a9dab37400732072c9b705c947a46f9/.arch-map/domains/payroll/subsystems/payroll/modules/historical-service-accounting.md#L9-L21)都仍描述「可先建薪資義務／先存班表，處理分期或付款日後再接」。[服務更正正式路由](https://github.com/chrishzc/Labor_union/blob/30c4ee375a9dab37400732072c9b705c947a46f9/api/main.py#L338-L345)及 [funding-review 三入口](https://github.com/chrishzc/Labor_union/blob/30c4ee375a9dab37400732072c9b705c947a46f9/api/routes/official_service_date_correction.py#L131-L163)仍掛載。需先由共用流程接手正規操作及已留存更正事件，再同步清理對應規格、UI、分支與驗收。 |
| 人工改額保護不直接刪 | [Payroll 03 §3.5.1](https://github.com/chrishzc/Labor_union/blob/30c4ee375a9dab37400732072c9b705c947a46f9/.arch-map/requirements/03_Payroll_Domain.md#L134-L140)同時包含兩件事：先存班表、之後補人工分期的流程；以及原人工改額不得被自動試算悄悄覆蓋。前者是本稽核候選；後者是既有人工權責，先保留並驗「保留原值／經確認採新值」，不能因移除第二階段就取消人工值保護。 |
| 真的退役，明確保留舊網址 | [歷史基線 projector](https://github.com/chrishzc/Labor_union/blob/30c4ee375a9dab37400732072c9b705c947a46f9/api/routes/historical_baseline_projector.py#L14-L74)明標 deprecated、從 OpenAPI 隱藏，舊網址回 410 並指向 Orders 作業基準 Query。這不是平行 writer。手動 LINE 逾期發送[同樣已固定回 410](https://github.com/chrishzc/Labor_union/blob/30c4ee375a9dab37400732072c9b705c947a46f9/api/routes/line_payment_overdue_reminders.py#L126-L162)，由 `30c4ee3` 的治理規格明訂；[取消結算通知 410](https://github.com/chrishzc/Labor_union/blob/30c4ee375a9dab37400732072c9b705c947a46f9/api/routes/line_payment_receipt_notifications.py#L105-L133) 也不能誤推整個模組沒用途，同檔仍有[入帳待辦查詢與人工標記](https://github.com/chrishzc/Labor_union/blob/30c4ee375a9dab37400732072c9b705c947a46f9/api/routes/line_payment_receipt_notifications.py#L59-L84)，另有繳款提醒排程。除非正式決定連 410 相容契約都移除，否則只清真正已無引用的內部舊分支，不拆這些掛載。 |
| 名稱舊、功能仍在用或需保留證據 | [歷史採納、名冊修復、歷史重啟與虛擬帳號等掛載](https://github.com/chrishzc/Labor_union/blob/30c4ee375a9dab37400732072c9b705c947a46f9/api/main.py#L404-L413)不能按 `legacy`／`historical` 字樣判死碼。[歷史月曆修復 Apply](https://github.com/chrishzc/Labor_union/blob/30c4ee375a9dab37400732072c9b705c947a46f9/api/routes/historical_calendar_assignment_remediation.py#L90-L131)可實際執行修復；[舊虛擬帳號 Excel Apply](https://github.com/chrishzc/Labor_union/blob/30c4ee375a9dab37400732072c9b705c947a46f9/api/routes/legacy_virtual_account_import.py#L23-L45)仍執行受權限保護的正式匯入。只有在查無 UI、腳本、外部歷史契約，且原資料仍可讀／可回復後，才列移除候選。 |

目前只完成這幾個入口分類，不等於整份歷史路由、排程與測試引用清冊已結案。

## 補充規格裁決：舊流程、歷史帳務與假日邊界

比對 `6741fd28a65650748e5be9fb57fd676839938190` 的 current-spec；本節只記錄規格、使用者已定案方向及補驗項目，不變更規格原文或產品。先前 SQL／writer 重現仍各自以原 SHA 為證據。

| 項目 | 規格判讀與驗收 |
| --- | --- |
| 先建應付、款源／付款日後補 | [03 §3.2、§3.5.1](https://github.com/chrishzc/Labor_union/blob/6741fd28a65650748e5be9fb57fd676839938190/.arch-map/requirements/03_Payroll_Domain.md#L74-L79) 和 [27 §6.3.1](https://github.com/chrishzc/Labor_union/blob/6741fd28a65650748e5be9fb57fd676839938190/.arch-map/requirements/27_%E6%AD%B7%E5%8F%B2%E8%A8%82%E5%96%AE%E7%94%9F%E5%91%BD%E9%80%B1%E6%9C%9F%E8%88%87%E6%9C%8D%E5%8B%99%E5%A4%A9%E6%95%B8%E5%B8%B3%E5%8B%99%E6%AD%A3%E5%BC%8F%E8%A6%8F%E6%A0%BC.md#L119-L126) 明許分步，與「正常案件沿粗估或班表細估形成可用帳務、不將款源待確認當正常結果」的已定案方向不一致。先驗正式更正／補建是否有可用來源卻未同步；由共用流程在原入口處理，再同步修改三節及對應驗收。LIFF 本人查閱、後台選案與匯出／正式出款共用薪資事實，資格不必相同。既有付款與可核實原帳不可因不合出款資格消失；真正缺原始證據的歷史資料是修復例外，不推算或填零、不自動核銷。其跨入口顯示不是此階段已定案。 |
| 歷史原應付與正式補正 | [03 §3.2、§3.3](https://github.com/chrishzc/Labor_union/blob/6741fd28a65650748e5be9fb57fd676839938190/.arch-map/requirements/03_Payroll_Domain.md#L115-L119) 和 [27 §6.3、§6.3.2](https://github.com/chrishzc/Labor_union/blob/6741fd28a65650748e5be9fb57fd676839938190/.arch-map/requirements/27_%E6%AD%B7%E5%8F%B2%E8%A8%82%E5%96%AE%E7%94%9F%E5%91%BD%E9%80%B1%E6%9C%9F%E8%88%87%E6%9C%8D%E5%8B%99%E5%A4%A9%E6%95%B8%E5%B8%B3%E5%8B%99%E6%AD%A3%E5%BC%8F%E8%A6%8F%E6%A0%BC.md#L132-L140) 已有分流：原應付承接是採納／同步的基準，不等於永遠凍結；正式補正按更正後根事實，已採用的實際服務量優先。未付款且自動計算更新有效金額；有付款則保留原帳與核銷，走既有差額；原金額已人工更正才保留人工值並確認採用新試算。不將這三種做成新流程。§6.2.1 是零服務更正，不是已完工條件更正，勿用該節解釋此分流。驗收用同一完工補正操作分別對照這三類。 |
| 無班表的歷史完工退款 | [27 §4 與 §6.1](https://github.com/chrishzc/Labor_union/blob/6741fd28a65650748e5be9fb57fd676839938190/.arch-map/requirements/27_%E6%AD%B7%E5%8F%B2%E8%A8%82%E5%96%AE%E7%94%9F%E5%91%BD%E9%80%B1%E6%9C%9F%E8%88%87%E6%9C%8D%E5%8B%99%E5%A4%A9%E6%95%B8%E5%B8%B3%E5%8B%99%E6%AD%A3%E5%BC%8F%E8%A6%8F%E6%A0%BC.md#L43-L44) 已有採納的實際結束日（來源 `source_actual_end_date`），§6.1 也已以完工日檢查補助退款；[04 §3.2.1](https://github.com/chrishzc/Labor_union/blob/6741fd28a65650748e5be9fb57fd676839938190/.arch-map/requirements/04_Client_Finance_Domain.md#L111-L120) 一般退款則只稱正式結束日，未明講無班表時的讀取來源。建議明定讀 Orders 已採納／正式更正的實際結束日（`actual_end_date`），不為退款另造班表、不拿匯入、修改或匯款日倒推。需實證兩種退款的正式入口共用此有效日期且保留原各自期限；若來源真缺，用缺日期反例驗不猜日期、不自動配對。 |
| 歷史案重啟與假日 | [27 §8](https://github.com/chrishzc/Labor_union/blob/6741fd28a65650748e5be9fb57fd676839938190/.arch-map/requirements/27_%E6%AD%B7%E5%8F%B2%E8%A8%82%E5%96%AE%E7%94%9F%E5%91%BD%E9%80%B1%E6%9C%9F%E8%88%87%E6%9C%8D%E5%8B%99%E5%A4%A9%E6%95%B8%E5%B8%B3%E5%8B%99%E6%AD%A3%E5%BC%8F%E8%A6%8F%E6%A0%BC.md#L175-L179)、[03 §2.2](https://github.com/chrishzc/Labor_union/blob/6741fd28a65650748e5be9fb57fd676839938190/.arch-map/requirements/03_Payroll_Domain.md#L54-L59)、[04 PRICE-04](https://github.com/chrishzc/Labor_union/blob/6741fd28a65650748e5be9fb57fd676839938190/.arch-map/requirements/04_Client_Finance_Domain.md#L25-L28) 已一致：重啟後新正式班次仍按歷史來源排除雙倍，不切新舊段適用；以重啟來源紀錄辨別，不靠狀態名稱。畫面如稱「服務時數」，應顯示實際班次時數，不把假日多付換算成多服務時數；若有計薪資訊，消費 Payroll 的計薪結果／加成，不由前端重算。待驗後台、LIFF 現有欄位與實際值。以同一已開雙倍日的 8 小時正常案、歷史重啟案對照，兩者實際均 8 小時，前者有加成、後者無；已付款紀錄不變。 |
