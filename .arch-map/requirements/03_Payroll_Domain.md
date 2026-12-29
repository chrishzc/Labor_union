# Payroll Domain

## 1. 文件邊界與所有權

- 狀態：`current-spec`
- Owner：Payroll Domain（`domains/payroll/`、`subsystems/payroll/`）
- 單一負責範圍：月嫂應付薪資計算公式、費率政策快照、兩段式計價月嫂時薪、樓層費守恆分配、`staff_obligations`／`staff_obligation_events` 寫入、人工金額結果更正模式、`PAYOUT-002` 晚到來源處置，以及服務中換人薪資承接。
- 關聯引用：見 [Global 共同契約](00_Global_共同契約.md)、[Orders Domain](01_Orders_Domain.md)、[Assignments / Scheduling Domain](02_Assignments_Scheduling_Domain.md)、[Client Finance Domain](04_Client_Finance_Domain.md)、[Staff Payables / Export Domain](05_Staff_Payables_Export_Domain.md)、[Staff Payables 與 Client Refund](16_Staff_Payables與Client_Refund正式規格.md)、[案件帳務三方案與補助流向](22A_案件帳務三方案與補助流向正式規格.md)、[帳務差額處置與工作台 UI](22B_帳務差額處置與工作台UI正式規格.md)、[歷史訂單生命週期與服務天數帳務](27_歷史訂單生命週期與服務天數帳務正式規格.md)。

## 2. 核心不變量與資料模型（SSOT）

| 概念 | 唯一權威 |
|---|---|
| 有效 assignment | Scheduling 的非 `cancelled` assignment |
| 正式服務日 | assignment-owned `staff_schedule` 工作日 |
| 每日服務時數 | Orders Terms |
| 計薪基礎工時 | 一般重建以 Payroll 採用的正式計薪服務日數 × Orders 約定每日時數；純日期調整採原財務服務日。實際班表時數與假日加成、歷史服務量分別依 §2.2。 |
| 月嫂費率 | 版本化 Payroll Rate Policy 於 assignment 建立時凍結的條款快照 |
| 樓層費 | Orders 條款＋實際服務日 ownership 的整數守恆分配 |
| 調整額 | 不可變 adjustment 及其 assignment allocations |
| 逐 assignment 應付 | `staff_obligations` current projection（不可變來源為 `staff_obligation_events`；`staff_payments` 僅唯讀相容投影） |

### 2.1 核心計價與費率政策

1. **案件金額關係**：市民月嫂帳面應付與案件總額、非市民獨立定價及工會收入依 [22A §2.1](22A_案件帳務三方案與補助流向正式規格.md#case-accounting-schemes)；政府補助轉交月嫂包含於 `T` 內，不得額外新增補助薪資或重複應付（三方案關係見 [案件帳務三方案與補助流向](22A_案件帳務三方案與補助流向正式規格.md)）。
2. **基礎身分時薪預設（未綁定個案新兩段政策時）**：
   - 一般市民：`300` 元／小時
   - 補助市民（含低收入戶／中低收入戶）：`350` 元／小時
   - 原住民：`350` 元／小時
   - 非市民：`320` 元／小時（非市民補助內費率／時數／金額為 `0`，全額自費薪資沿用用盡後／自費費率 `320`，零補助時數之 tiered snapshot 基本時薪採用盡後費率，不得將整筆月嫂薪資清零）
   - 雙胞胎案件：`450` 元／小時（優先於身分費率，並由 Case Import 正式胎數事實決定）
3. **補助內與用盡後兩段時薪**：綁定政策或個案人工設定之案件，依 [Client Finance](04_Client_Finance_Domain.md#2-核心不變量與計價規則) 兩段計價契約設定補助內與用盡後月嫂時薪；有補助時數時，補助內月嫂時薪必須等於客戶時薪且為正整數，用盡後可獨立調整。
4. **雙胞胎快照更正與保護**：
   - 既有雙胞胎案件的不可變 Case／assignment 費率快照不得原地覆寫；資料修復僅能由已確認為 `twins / 450` 的 Case 快照補齊缺少的 assignment 快照，來源不符或歧義時阻擋。
   - 服務尚未開始時，管理員以正式 BeClass effective 胎數更正將單胞胎改為雙胞胎時，同一 outer UoW 以 `450` 重算未核銷 Payroll obligation；原已付款事件及快照保持不可變，差額沿既有 adjustment／replacement 表達。服務開始後保留原鎖；[歷史服務完成後更正](27_歷史訂單生命週期與服務天數帳務正式規格.md#historical-completed-fact-correction)按各人歷史服務量處理薪資差額，不改原付款、核銷及費率快照。
   - 歷史服務完成後，正式胎數更正為雙胞胎時，未綁個案新政策且無明確人工計價的案件同樣適用本節雙胞胎標準 `450` 元／小時。不因歷史案沒有政策 ID 而沿用一般身分 `300` 等原費率。Payroll 依可證實的各人服務量重算有效應付及可追溯差額；原費率快照、原出款與核銷不覆寫。已有明確人工計價或另有已綁定的政策，依既有兩段計價契約辨認其來源，不以舊數值推定為人工計價。缺原帳或可證實服務量時，列出該筆差額的待核對原因，不把基準試算當成正式應付。
5. **資金來源分期與到期日**：
   - 客戶自費負擔部分預計付款日為「服務結束月 `+ 1` 個月之 15 日」；直接補助轉交部分為「服務結束月 `+ 2` 個月之 15 日」。已形成的 `staff_payment_due_date` 與分期不因方案、取消或政府入款時間而覆寫。正式班表更正導致服務結束月變更時，尚未入帳收付的預計付款日可沿同一規則重算；已有正式付款或核銷關聯的原義務及期日不覆寫，必要差額另循原更正處理。分段案件整案根付款日依實際各段補助覆蓋及自費負擔判斷；自費段不消耗補助額度，正式服務量沿原財務日期與調整回執 owner，尚未正式排班且可核明尚無有效指派時依合法約定量。日期同步、未結帳務及應付匯出預檢共用此規則；來源不明不猜日期，已付或人工覆寫不動。
   - **付款日對照**：若兩筆同口徑案件分別在 2027-01-01、2027-01-31 結束，自費負擔部分都預計 2027-02-15 付款；適用直接轉交的補助部分都預計 2027-03-15 付款。這是按服務結束的月份取十五日，不是從結束日往後加固定天數。已有正式付款日的案件，補助提早或延後入款均不改原日期；日期本身不證明款已收到或已出款。
   - 方案一共同確認時（詳 [Staff Payables 與 Client Refund](16_Staff_Payables與Client_Refund正式規格.md#staff-payout-scheme1-and-differences)），Payroll 僅將既有單筆應付 `T` 按正式補助額 `S` 承接缺席的 `T - S`（沿原應付日）與 `S`（服務結束月 `+ 2` 個月之 15 日）來源分期。案件通過服務完成條件後，人工方案確認與銀行明細預檢均優先採 [Orders 的正式服務結束日](01_Orders_Domain.md#32-autocompleteorderservice-與完工後日期更正)，缺值時採訂單結束日，兩者均缺時阻擋新建分期。既有分期、已付款、總額及服務歸屬沿原正式資料。 已確認方案一本身不代表實付或人工改額。未出款且未人工覆寫時，正式重算保留已確認的補助分期金額，將新應付扣除該補助的餘額寫入自備分期；新應付不足以涵蓋既有補助時，拒絕寫入，不留下總額與分期不守恆的狀態。

   - 新建多月嫂方案一部分補助分期時，補助全額由已確認有效服務時數最多的月嫂承接；時數相同先比有效服務日數，再以月嫂識別碼固定決定。同人的自備分期只領其應付扣除補助的餘額，其餘月嫂仍全數列自備分期。已核銷的補助分期及收付紀錄不移轉；既有已確認方案的未核銷金額更正依 §3.2，並非建立新方案。缺合法服務量或主要月嫂應付不足以承接時保留待核對，不補出負數分期。全額免自備案維持各月嫂應付由補助支付，不創造自備款。

<a id="payroll-service-pricing"></a>

### 2.2 薪資計算公式與整數守恆 ^payroll-service-pricing

```text
base_payroll_hours = financial_work_day_count × terms_service_hours_per_day
base_service_salary = 按受款人的計薪基礎工時與其適用費率計算
holiday_salary_addition = 按配回該受款人的有效雙倍假日時數與其適用費率另加一份薪資
service_salary = base_service_salary + holiday_salary_addition
case_service_payable_baseline = service_salary + floor_fee_allocated
```

- 本案薪資基準只含 `service_salary`（已含基礎工時薪資與適用假日加成，不重複加計）及分得樓層費。既有正式人工更正、adjustment／reversal、實付及追償依各自事件與核銷身分保留，反映在有效應付及結算，不帶入基準重算或再次套用。
- `financial_work_day_count` 是本次計薪採用的服務日數，不是調整後班表的可見列數。例：原兩天各 4 小時，純日期合併成一天 8 小時，計薪基礎仍為 8 小時，不是 4 小時；若合併日適用國定假日加成，另按實際有效 8 小時與原受款歸屬算加成。歷史訂單的服務量另見下列兩種來源。
- 一般訂單的國定假日服務費加成日期與有效時數取 [PRICE-04](04_Client_Finance_Domain.md#holiday-service-pricing) 同一來源，月嫂各自使用不可變快照中的適用時薪，跨原財務指派的合併按 Scheduling 保存的來源／結果配對承接各人的完整時數及原受款歸屬，不按目前當日排班人員或資料列順序轉移應付；配對不唯一時不改帳並留下原因。單一時薪可直接乘工時；分段費率沿原補助級距及每段起點計價，假日只加計已配回原受款人的時段。歷史案各計算入口均不套用，含依規格27 §8 精準重啟後狀態已回到「訂單成立」的案件；沿既有 `orders_historical_precision_restart` 來源紀錄判斷，不只檢查狀態字首。樓層費及原月嫂帳務歸屬維持既有規則；合法代班或正式交班轉移原財務日的一部分時，只依原服務日及實際承接工時比例分配該筆原整元樓層費，不重算全案工時權重；未受影響的其他月嫂保留原金額，整元分配守恆，已付款及手動金額依原守門處理。本案基準不混入其他津貼，付款日依 §2.1。兩邊重算或保留原帳依 [22A](22A_案件帳務三方案與補助流向正式規格.md#holiday-recalculation-protection)，不因一般重建路徑可追加調整就為已有正式收付的假日異動自動調帳。未收付全額免自備的重算金額、已入帳金額及待對帳差額依22A §2.3分開表達，不以差額負擔未定跳過重算。
- 非零假日區段偏移量目前無正式來源，不是本規格支援的計薪輸入；仍以正式有效服務日與可核對的當日時數判定。僅有客戶訂金且月嫂未出款時，假日差額不因訂金而省略，依 [雙邊保護及待確認流程](22A_案件帳務三方案與補助流向正式規格.md#holiday-recalculation-protection)。
- **跨月嫂反例**：兩位原受款人各 4 小時、時薪各 320 元，合併後同一位月嫂在該日排班 8 小時。未啟用雙倍時，兩人各計 1,280 元服務薪資；符合雙倍重算條件時，兩人各計 2,560 元服務薪資（未含樓層費與調整）。不能把 8 小時的薪資都付給當日排班者。
- 中途取消案件的樓層費先以 `ROUND_HALF_UP` 計算全案整數，再以最大餘數法按有效 assignment 服務日數分配（同餘數時依 `assignment_id` 升冪決定）。完整履約後取消一律拒絕，不得縮減薪資。
- 正式服務日數、`service_hours_per_day`、hourly rate、樓層費與 adjustment 皆須為整數 NTD。非整數異常輸入須進 [Anomalies Domain](06_Anomalies_Domain.md)，不得在每日或 assignment 層私自四捨五入。

計薪前先確認服務量來源：一般訂單、尚未採用服務量更正的歷史已完成訂單，以及已有正式採用版本的歷史多人案件，分別依下列規則取數。

- **一般訂單服務量**：按月嫂歸屬加總正式排班的有效服務工時。[純日期合併、分裂及復原](02_Assignments_Scheduling_Domain.md#service-date-merge-split) 只改實際服務安排，除上述國定假日加成使用調整後實際有效日期及當日時數外，Payroll 仍使用 Scheduling 保存的原財務服務日期及原受款歸屬，按原每日時數、指派費率與樓層費規則計算。完整未覆寫工作日原列包含已退出生效的來源日；純 Actual Start 重排若只承接調整後班次，沿同月嫂的 `orders_actual_start_rebuild` lineage 讀取最近完整原基準並映射至 current assignment，不把零實際班次的原受款人排除。完整 current generation 原基準優先，真正條款或服務歸屬財務更正不跨代凍結舊基準，保留其 current effective 口徑。純 Actual Start 重排承接原財務指派身分處理樓層費同餘數排序，結果映回目前指派，避免換指派 ID 改變各人的整數分配。本例外亦適用於完工同步及付款日計算使用的服務量，不新增帳務 writer 或修改實際班次。
- **歷史已完成訂單基準服務量**。尚無採用的服務量更正時，基準總工時取 HCM 匯入的 `orders.service_days × orders.service_hours_per_day`，以已採納的唯一歷史指派確認月嫂。月嫂時薪先取 `assignment_payroll_rate_snapshots.hourly_rate_ntd`，缺指派快照時取 `case_payroll_rate_policy_snapshots.hourly_rate_ntd`。基準計算直接使用登記服務量。
- **已採用的歷史多人服務量**。有 [歷史服務歸屬更正](27_歷史訂單生命週期與服務天數帳務正式規格.md#historical-service-attribution-correction) 時，以該版本的各人服務量為計薪依據，按各人的可證實費率及本節樓層費規則計算。原登記總量只供基準比較。

## 3. 公開契約與流程

### 3.1 候選月嫂唯讀預估

- 訂單候選預覽顯示月嫂薪資單價、預估總薪資與預計付款日，不共用客戶繳款內容。
- 計算僅唯讀參考 Payroll 政策與 Orders 約定服務量、已知樓層費及預計結束日；明確標示為預估（未含未來調整，來源缺值標待確認），不建立假 assignment、不保存義務、不遞增 Payroll aggregate version。

### 3.2 未核銷重建與已核銷追加（`RebuildPayrollForCase`）

- 一般訂單首份正式班表生效前，月嫂薪資粗估僅供預覽，不建應付。訂金達到[既有自動首排條件](04_Client_Finance_Domain.md#automatic-first-schedule-deposit)可觸發首排；正式班表成功保存時，才依同案同人的有效指派與班次切換細估，並由同一交易同步建應付。不等到實際開工；班表未成功保存不建應付。已有正式班表時，僅更正案件總天數只更新粗估預覽所用條件，不改原班表細估或預計付款日；新正式班表成功保存後再重算。正式薪資費率或本案樓層費更正時，共用同步流程將新金額條件用於粗估預覽及細估；細估仍按當前有效指派與服務班次計算，不必重存班表。已收付與更正規則照舊。完工無變更不重立。
- 依正式指派與服務資料異動自動同步應付；`staff_obligations` 未核銷時依最新根事實重算，已有正式付款歷史時禁止覆寫原 obligation，改追加 immutable adjustment／reversal obligation event。
- 三條正式排班入口（`OrderTermsWorkflow`、確認／更正實際開始日與 `AssignmentPlanWorkflow`）及正式服務歸屬更正共用同一已介入凍結判斷（含核銷、實付／部分收付即使沖正後餘額為 0、人工拆帳、人工改額與既有假日凍結）：未介入標準案於既有外層交易重算並保留同日替換原客戶到期日（僅有未出款方案一分期不算介入）；已介入案件只保存正式班表並完整保留原應收、原應付、原分期、已核銷／已實付、原到期日、雙邊假日凍結與 §3.3 人工改額保護，不追加自動調整，並回傳標準提醒「`此案已有核銷／手動調整紀錄，帳務未自動重算，請至應收／應付頁面手動確認差額`」。
- **`PAYROLL-DETAIL-FREEZE-01` 明細保護。**「更正排班與薪資」、「預覽帳務更正」與「重新整理未結清帳務」共用明細判斷。義務或分段已有正式核銷、實付、手續費分攤、人工金額控管或 Root 結案標記即不得覆寫。正式出款或核銷即使全額沖正令淨額為零，仍保留原義務與該資金分段；來源無法辨識時保留該義務的既有分段，不牽連其他月嫂；單有未付款義務、已存補助方案或未核銷的自備／補助分期不算凍結。未付款的其他月嫂主檔與分段可重算，缺主檔可按有效指派及正式計價補建。該筆已核銷或人工控制仍有新舊差額，就在該明細列待核對，不改原本金、核銷、版本或到期日，不擋其他能安全重算的明細。
- 歷史案已有生效班表時，沿正式班表及原計價來源逐人計薪，同交易修正無核銷本金及合法分期。已確認方案一的未付款分期，得依已確認補助與本次有效服務歸屬更正；已核銷的來源與金額不移轉，剩餘金額仍須守恆、不得超配或產生負數。這是更正既存方案，不擴充新方案、自動銀行分帳或缺證據的分攤。來源有歸屬衝突且不能安全拆分時列待核對。
- 歷史服務完成案件優先承接可證實的原月嫂應付。缺原應付時，依已採納指派逐筆核對可歸屬的服務量、費率與其他會影響金額的正式資料。可獨立證實金額、月嫂及歸屬，且無原付款／原義務衝突的指派可建立基準應付；其他指派各自列待核對，不分攤無證據的整案金額。
- **歷史案件樓層費的月嫂應付。** 歷史服務中或已完工且已有未付原應付，樓層費更正按可證實的服務量更新薪資及未付分期。此月嫂側更正不受客戶收款或客戶人工改額阻擋；月嫂有出款歷史、人工改額、既有假日凍結或案件已 Root 結案時，保留原帳。
- **歷史基準應付首次建立的費率。** 已綁定且可讀回有效個案計價政策或人工覆寫時，依正式採納的各人服務量，使用與案件計價試算相同的 Payroll 階梯費率及補助時數順序，並依原有契約計入可證實的樓層費與調整。付款安排使用同一筆有效應付金額。純舊制且未有有效新計價條件時，沿用原指派／案件費率快照；本規則不覆寫已建義務、凍結金額、原費率快照或收付紀錄，正式更正仍走原流程。
- **建應付不等於確認資金來源或出款。** 補助流向、尚未成形的付款日及分期各自待查，不阻止已證實的應付成立。不猜填到期日、銀行、補助份額或實付。形成預計付款日須有適用之服務結束日及資金來源，按 §2.1 計算；原已形成付款或核銷的日期、分期、收付關聯與義務身分不變；僅預計付款日按 §2.1 隨有效班表應有變更而更新。重同步或重匯防止重複建帳；歷史先前結清或款項歸屬有衝突時不自動重建。未來出款與已發生出款之核銷依 [Staff Payables §3.3](05_Staff_Payables_Export_Domain.md#33-historical-payout-evidencesettlement) 分開判斷。正式服務歸屬更正遇人工拆帳或已核銷案件已改由前述共用凍結與差額提醒接管，不再新增 `review_staff` 或出款暫停（`staff_obligation_funding_not_held`）中間狀態；既有 `funding-review` 查詢與結清相容路由保留至確認正式資料無未結清待核對案件且獲授權移除前，供既有未結案資料安全結清。
- `RebuildPayrollForCase` 接受 caller 外層 Unit of Work（鎖定 Terms／assignments／服務日 → 讀取費率與既有付款／更正關聯 → 計算本案基準及必要更正 Preview → 驗證整數與 ownership → 鎖定 `staff_payments` → 更新投影／追加事件 → 寫 outbox → caller 提交）。
- 涉及大量跨月重算時支援回傳 `202 Accepted` 與 Durable Job，於單一交易內原子完成。
- 案件／月嫂薪資唯讀查詢保留已取消或已結清的 `0` 元紀錄（非負整數）；既有 open 義務 invariant 仍須大於 `0`，且 Query 零寫入。

<a id="payroll-lifecycle-readback"></a>

#### 3.2.1 按案件狀態驗計薪、建帳與讀回

Payroll 擁有逐人計薪與正式應付；Orders 提供案件狀態及完工事件，Scheduling 提供有效班次與服務歸屬，Staff Payables 判定核銷及未來出款資格。四個結果分開回讀：**可證實的計算金額、正式應付、付款日／資金分期、實付與核銷**。未建帳時，已可證實且具可追溯來源的計算結果標「薪資試算，尚未建帳」，不可進待付、核銷或出款清單；計算來源不足才就該人標待確認，不填零、不用案件總額冒充月嫂薪資。

| 案件狀態或轉換 | 計算來源、正式寫入與驗收 |
| --- | --- |
| 尚未正式排班（含只有媒合或待訂金鎖） | 有約定服務量與可用費率才顯示唯讀預估；查詢不建指派、應付或付款日。 |
| 一般已正式排班、待服務或服務中 | 按有效服務日、歸屬及 Payroll 費率計算。正式排班與相關來源更正沿既有 Payroll 同步，確認金額可讀回；沒有實際結束日只影響付款安排。 |
| 一般完工或提前結束 | 沿正式完成事件使用最後有效服務量同步應付；查核完工回執與 Payroll 結果，不以案件狀態已變推論應付成功。只覆蓋受影響人員；已付款部分依既有契約留原帳、走差額。 |
| 歷史服務中 → 歷史服務完成 | 服務中不靠預定日先認成完工應付。推進、採納完工或同檔重匯時，依既有同步入口讀入已採納服務量和費率；回執分開標記建立、已存在、待補證。 |
| 歷史完工，已有單人或多人資料 | 單人用可追溯的登記工時與費率；多人用各人有證據的服務量，已採用歸屬更正則以該版本為準，不退回舊總量重建。同案一人缺資料不得蓋掉另一人可核實的應付；樓層費不可無證據分攤。 |
| 零服務取消／成立後未服務；取消前已有部分服務 | 零服務不得新建正額服務薪資；有實際服務的取消按正式服務量與原差額契約承接，不以取消狀態抹掉原應付和實付。 |
| 已帳務完成或存在正式付款衝突 | 讀回可追溯原帳；缺原帳或付款有爭議交原責任方核對，不由同步補造付款或覆寫。 |

既有歷史完工案若「有計薪來源但無應付」，查核仍零寫入，須明示是否可同步及該人的缺項。從同案處理入口明確執行既有 Payroll 同步、回讀結果；補助流向不明在可獨立建帳時只標「付款安排待確認」。查到缺正式應付而不能同步時須回報實際原因，不以統一「付款安排待確認」替代。相同命令重送不得重複建帳；不得藉打開頁面批次補舊帳。

一般案件正式自動完工時，客戶實收本身不阻止補齊 Payroll 缺項。沿完工外層交易與既有首次建帳規則，對有可證實服務量、受款歸屬及費率且無原義務衝突的缺帳指派建立正額應付。已有未付原應付只缺付款日時，按同案已確立的付款日或已確認款源與正式服務結束日補空值，不覆寫已有日期、分期金額、原應付身分或核銷。款源未明可建立已證實的應付，但不猜付款日、不選補助方案、不自行拆分期。有正式月嫂出款（含全額沖銷）、已有結算或人工改額／拆帳時，保留受保護明細，不改原帳，也不阻擋同案其他可證實且無原帳衝突的缺帳指派。客戶人工改額或其他客戶帳本更正不阻擋月嫂缺帳補建，也不由此入口修改客戶帳務。Root 結案與該指派原帳歸屬衝突仍阻擋對應寫入。

既有完工漏帳沿原補帳入口處理，不因開頁或唯讀查詢補寫。未接管的擴充目標留在 [03A Payroll 完工自動建帳候選契約](03A_Payroll完工自動建帳候選契約.md)。

**歷史應付讀回正反驗收**

| S 情境 | T 任務 | A 操作 | R 驗收結果 |
| --- | --- | --- | --- |
| 合成歷史完工案有已採納工時及費率，無正式應付、無付款衝突，補助流向未明 | 建立並查回月嫂應付 | 開同案抽屜查核、執行正式同步、重開並同鍵重送 | 查核不寫入；同步後只有一筆對應應付且讀回金額，付款日／分期待確認，不冒充已付或自動出款。少一項服務證據的對照不建該筆，回報具體缺項。 |

### 3.3 應付結果人工金額更正模式（`DIFF-RECALC-01`）

- 核查確認系統月嫂應付結果有誤時，可透過 Payroll formal writer 執行人工金額更正（保留原計算、更正前後與操作紀錄；禁止藉此修改 actual hours、服務日、樓層費來源或原費率快照）。
- 款項目前處於 **自動計算** 模式時，來源變動後直接更新金額；處於 **人工更正** 模式時，保留人工值並另列最新系統計算供人員確認。人員選取「採用新計算結果」後，更新為最新系統計算並恢復自動模式（保留原更正審計紀錄），詳細狀態規則見 [帳務差額處置與工作台 UI](22B_帳務差額處置與工作台UI正式規格.md#22-人工金額更正與來源重新計算diff-recalc-01)。
- 同人員一對一未付款來源換代時，沿 successor 承接模式。拆成數筆款項或由多位月嫂接手時，不把原本單一人工總額複製到拆分後的款項。

### 3.4 Assignment Replacement 費率承接

- Scheduling 因 Actual Start 變更日期執行 cancel-old／create-new 時，successor assignment 必須一對一承接 source assignment 不可變 rate snapshot（`policy_version`、`policy_kind`、`hourly_rate_ntd` 與 source identity），位於同一 outer UoW，不修改 case payroll policy 或遞增 Payroll version，亦不得 fallback 回現行 case policy。source snapshot 缺失或歧義時固定回傳 typed blocker 並零寫入。
- 歷史 Precision Restart 首次建立正式安排且原本無 source snapshot 時，於真正建立安排時採用案件已存在之 case payroll policy（不在保存確認日期時提前建立 snapshot）。

### 3.5 服務中換人付款承接（`staff-handover:`）

- 服務中換人於 Scheduling outer UoW 與 sorted staff-account locks 下完成 Preview／Apply：
  - 未付款 projection 可關閉並依新服務事實重建；已付款原 obligation／event／links 保持不可變，以原 obligation 為根追加 `staff-handover:` immutable 差額（等於「新合法 entitlement − (原根＋既有換人差額之 entitlement)」）。
  - 付款家族 ancestry 僅延續同一月嫂；經其他月嫂轉手後再回任視同新付款家族。原 adjustment allocation 只承接給同一來源家族之原受款月嫂一次。
  - 若實際已付超過更新後合法 entitlement，Payroll 先完成 obligation correction，再以唯一 `payroll_correction_identity` 透過 Staff Payables typed port 建立追償義務；若未支援通用路徑或存在跨來源已付衝突，回傳 `payroll_handover_settlement_required` 交人工核對。

<a id="service-attribution-payroll-correction"></a>

#### 3.5.1 服務歸屬更正的應付拆分

- [服務歸屬更正](02_Assignments_Scheduling_Domain.md#multi-caregiver-service-correction) 依正式班次或已採用的各人歷史服務量重算受影響月嫂的有效應付，沿 §2.1、§2.2 採用可證實的費率與服務量，按既有樓層費及付款來源規則分配。原費率快照與付款家族保留來源關聯。歷史同步讀取已採用的多人版本，沿該版本的應付身分重播。
- 無付款歷史的受影響待付列依 §3.2 退出並由新應付承接。有付款歷史時保留原 obligation 與付款關聯，依 §3.5 追加更正差額，按原受款人及付款來源交由 [Staff Payables](16_Staff_Payables與Client_Refund正式規格.md#service-attribution-settlement) 承接。接任或實際服務月嫂的款項獨立建列。
- 一般案件從「多月嫂排班」調整正式班表時，依本次受影響的月嫂與款項來源核對付款與核銷。其他來源或月嫂已有核銷時，仍可重算本次受影響的未付款、未核銷應付，原核銷連結保留。人工分期缺少調整後的來源分配時，沿用案件事件保存待核對。以原受影響分期的補助總額為上限與守恆依據，確認每一區段的補助款，自備款為該區段應付扣除補助。其他受款人的既有分期維持。已核銷來源的超付與其他來源的待付各自計算，超付獨立立追償。
- 原應付曾人工更正時，依 §3.3 顯示原人工值及新試算，採用新金額前須經辦確認。單筆人工總額不得複製到拆分後各款。一般單依 [服務歸屬更正交易契約](02_Assignments_Scheduling_Domain.md#multi-caregiver-service-correction) 核對後提交。歷史服務歸屬以指派費率、案件費率、§2.1 身分預設費率依序決定計算依據。

### 3.6 `PAYOUT-002` 晚到義務處置

- 每筆晚到服務／調整來源只能由 Payroll 追加唯一 immutable disposition：`delta > 0` 追加 adjustment obligation，`delta < 0` 追加 reduction／reversal obligation，`delta = 0` 保存 reviewed disposition event。
- `delta < 0` 導致已實付超額時，Payroll 先立合法 correction，再通知 Staff Payables 建立 overpayment recovery；回收本身未實際完成前不阻擋 `PAYOUT-002` disposition 完成。Anomalies 不得越權計算 delta 或寫入 Payroll root。

### 3.7 Typed Ports、Commands、Errors 與 Live Writer 邊界

- **輸入 Ports**：`OfficialServiceFactsPort`、`OrdersTermsPort`、`PayrollTermsPort`、`AdjustmentLedgerPort`。
- **輸出 Ports**：`StaffObligationRepository`、`PayrollImpactPreviewPort`、`PayrollRootFactsOutboxPort`。
- **Commands**：`PreviewPayrollImpactForCase`、`RebuildPayrollForCase`、`QueryCasePayroll`、`QueryStaffPayrollObligations`、`PreviewStaffPayrollAdjustment`、`ApplyStaffPayrollAdjustment`。
- **Stable Errors**：`invalid_payroll_facts`、`official_service_ownership_conflict`、`payroll_rate_policy_not_found`、`non_integer_payroll_input`、`floor_fee_allocation_violation`、`staff_obligation_frozen`、`payroll_candidate_stale`、`payroll_handover_settlement_required`、`idempotency_conflict`、`transaction_failed`。
- **Writer Exit**：`staff_obligations`／`staff_obligation_events`、rate snapshot、floor-fee allocation 與 payroll adjustment 僅限 Payroll persistence adapter 寫入；`services/assignment_payroll_reconciliation_service.py`、`services/multi_caregiver_schedule_*.py`、`services/order_assignment_synchronization.py`、`services/actual_hours_adjustment_confirmation_service.py`、`services/payment_service.py` 與 `services/staff_monthly_settlements.py` 均不得寫入新 Payroll SSOT。

## 4. 驗收標準

- 多月嫂服務歸屬更正按各人服務量、費率、樓層費及付款來源產生應付。人工值經確認處置，拆分後只留下各人合法待付餘額。歷史多人版本重跑薪資同步不重建基準應付或遺失原付款連結。

1. `cancelled`、休假與 buffer 日不計薪；actual-hours 快取與正式日數不符時拒絕使用。
2. 核對同案多位月嫂的應付時，各自依服務歸屬與凍結費率計算，整案應付合計等於 `T`。原樓層費 `3,000` 元、服務規劃 `20` 天而中途取消、已服務 `5` 天時，讀回全案應分配樓層費 `750` 元；兩位月嫂分別服務 `3 / 2` 天，按最大餘數法讀回 `450 / 300` 元，兩筆樓層費合計仍為 `750` 元。
3. 完整履約後取消申請被拒絕且薪資不變；未核銷義務重算更新、已付款義務僅追加差額事件，全部新義務為整數 NTD。
4. 雙胞胎更正、`staff-handover:` 換人差額、兩段時薪與方案一 `T - S`／`S` 分期拆分於同一 UoW 原子成立；0～100 元轉帳手續費由 Staff Payables 核銷結清，不竄改 Payroll 原始義務總額。
5. 歷史服務完成案件未採用服務量更正、缺可證實的原應付且具備 §3.2 資料時，匯入後應讀回依 HCM 登記工時與 Payroll 費率建立的可核銷應付，依自費及直接補助來源形成各自付款日；再次匯入不會重複入帳。已有可證實原應付則依 §3.2 承接。無正式班表或人工服務天數紀錄仍可計薪。

| ID | S：情境與前提 | T：任務 | A：操作 | R：結果 |
|---|---|---|---|---|
| HOLIDAY-PAYROLL-01 | 非市民客戶時薪350、月嫂320，雙倍日有效8小時且未收付 | 核對獨立費率 | 開啟後查正式兩邊金額 | 客戶服務費5600、月嫂應付5120、工會收入480，非金額異常；關閉後回2800、2560、240，服務量仍8小時 |
