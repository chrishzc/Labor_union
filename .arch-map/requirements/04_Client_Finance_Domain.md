# Client Finance Domain

## 1. 文件邊界與所有權

- 狀態：`current-spec`
- Owner：Client Finance Domain（`domains/client_finance/`、`subsystems/client_finance/`）
- 單一負責範圍：帳務參數與個案分段計價、客戶身份計價邊界與非市民定金、客戶應收／分期／調整／一般退款與補助退還義務、不可變客戶帳本（`client_ledger_entries`）與 `M:N` 核銷分配、取消結算與違約金、專屬虛擬帳號與單案修改，以及歷史付款證據與未收訂金釋放確認。
- 關聯引用：見 [Global 共同契約](00_Global_共同契約.md)、[Payroll Domain](03_Payroll_Domain.md)、[Government Subsidy Domain](14_Government_Subsidy_Domain.md)、[Staff Payables 與 Client Refund](16_Staff_Payables與Client_Refund正式規格.md)、[Case Import 與非市民待審](17B_Case_Import與非市民Redis待審正式規格.md)、[LINE 客服與月嫂自助服務](20_LINE客服與月嫂自助服務正式規格.md)、[Contract Signing 正式規格](21_Contract_Signing_Commitment與正常驗收資料鏈正式規格.md)、[銀行流水對帳與手動補登](22_銀行流水匯入與帳務異常處理正式規格.md)、[案件帳務三方案與補助流向](22A_案件帳務三方案與補助流向正式規格.md)、[帳務差額處置與工作台 UI](22B_帳務差額處置與工作台UI正式規格.md)、[歷史訂單生命週期與服務天數帳務](27_歷史訂單生命週期與服務天數帳務正式規格.md)、[營運報表與統計口徑](34_營運報表與統計口徑正式規格.md)。

## 2. 核心不變量與計價規則

### 2.1 正式身分與資格保護（`IDENTITY-FIX`、`QUAL-FIN`）

- **IDENTITY-FIX-01／02／04**：正式補助身分為「一般市民」（預設總上限 40 小時、每日最高補助上限 4 小時，`citizen`）、「補助市民」（社福／低收入戶／中低收入戶別名來源，預設總上限 120 小時、每日最高補助上限 8 小時，`social`）、「原住民」（`原民`／`原住民市民`別名來源，帳務參數管理，預設總上限 80 小時、每日最高補助上限 8 小時／350 元）與「非市民」（總上限 0 小時、每日上限固定 0 小時唯讀）。HCM 匯入與保留資料升級必須保持一般市民、補助市民與原住民獨立存在，禁止將一般市民併入或重算為補助市民；新進件須綁定具正確正式命名之政策（缺命名時回 typed error），既有綁定案件按原快照讀取（舊政策 JSON 缺 `daily_subsidy_hours` 時依上述預設值 4 / 8 / 8 / 0 套用）。
- **QUAL-FIN-01～04**：
  - 補助資格與自費服務受理分開：社福資格不符但符合一般市民資格者歸一般市民；非市民補助為 `0`，仍可依 [Case Import 與非市民待審](17B_Case_Import與非市民Redis待審正式規格.md) 另案核准建立 `A＋民國年度＋3碼流水號` 自費案，原 HCM 報名作廢。
  - 補助資格與工會經手方案分開：除 [全額補助免自備例外](22A_案件帳務三方案與補助流向正式規格.md#full-subsidy-no-advance) 外，身分與固定時數門檻不決定三方案或是否先墊。
- **Reporting 案件總額唯讀投影**：`case_total_amount`（`calculate_case_total_amount`）由完整有效 `CasePricingFacts` 組合服務費及一次樓層費（含補助內與超額），報表不得以扣補助後應繳或實收替代整案金額。

### 2.2 帳務參數與個案分段計價（`PRICE-01～09`）

- **PRICE-01**：帳務作業左側設獨立「帳務參數設定」，維護版本、生效日、各身分補助上限（含總上限與每日最高補助時數上限 `daily_subsidy_hours`，允許 `>= 0`、`0.5` 遞增、非市民固定 `0` 唯讀）、客戶及月嫂「補助內／用盡後」時薪、各身分訂金天數、胎數費率與選填說明。 既有案件沒有正式胎數時依單胞胎費率解讀；舊更正資料的空白胎數不覆蓋原問卷，只有原問卷也無有效胎數才用預設。預設不是正式胎數，明確雙胞胎、失效來源驗證、已鎖案件及人工計價的權威均不變。
- **PRICE-02**：案件首次建立時（臺灣時間當日 `00:00` 已生效之最新政策）立即綁定版本（待補件亦同）；後續補件或新政策發布不換版。
- **PRICE-03**：客戶名冊右側抽屜「個案計價調整」可直接設定本案補助上限、每日最高補助時數上限（非市民固定 `0`）與四段時薪；原因選填（留白存空字串），一次點擊直接儲存（不提供影響預覽或額外確認，亦不覆寫已形成期款或到期日）。
<a id="holiday-service-pricing"></a>

**PRICE-04**：補助內時數於整案服務日期逐日累計，當日可補助時數 `= min(當日有效時數, 本案每日最高補助時數上限, 剩餘補助總上限)`，超過部分（含單日超過每日上限及累計超過總上限）均按用盡後時薪計算。一般市民、補助市民、原住民及非市民的一般訂單，僅在 [Scheduling 年度設定](02_Assignments_Scheduling_Domain.md#holiday-annual-settings) 開啟雙倍的實際有效服務日，將當日適用客戶服務時薪乘二；其餘日期乘一。服務費為各日有效時數乘當日適用時薪與乘數的合計，案件總額及應收分期使用同一服務費來源。跨原財務指派的有效時數對應依 Scheduling §3.4.2 的可追溯配對，前後台消費相同後端結果。時數不倍增，樓層費及其他費用不乘二。歷史案一律不套用，即使有確切班表。依 [規格27 §8](27_歷史訂單生命週期與服務天數帳務正式規格.md#8-重啟正常流程) 精準重啟後亦排除；以既有 `orders_historical_precision_restart` 來源紀錄判斷，不因狀態改為「訂單成立」就視為一般案。補助資格、額度、計算費率及已核銷政府款不因乘數增加。原財務日期繼續供既有非假日用途。重算保護與全額免自備差額見 [22A](22A_案件帳務三方案與補助流向正式規格.md#holiday-recalculation-protection)。 ^holiday-service-pricing

**同案依序服務方案（PRICE-04）**：同一正式案號、客戶、LINE 群組及虛擬帳號不拆分。每個方案只約定總服務天數、每日服務時數與既有綁定計價政策／可調時薪；不另存起訖日期。Scheduling 仍是有效服務日唯一權威，按服務日順序消耗方案天數（休假不計），前段用完後自動銜接下一段。一般單方案案件沿原政策／既有流程，歷史及原已確定帳務不回填或覆寫。多段案非市民全額自費段不消耗任何補助額度；補助段必須有既有正式資格及費率來源，使用同案核定總上限與每日上限逐日累計，不因切換、重排或拆段產生新資格／上限。不得用本設定自行變更正式身分或核定資格。補助範圍內的雙方時薪同值；用盡後各自依原政策及合法個案調整。政府補助清單／申報與匯出只計具有補助資格的服務日、補助時數與金額，不納入全額自費段；原申報、核銷及既有三方案保護守門不變。客戶應收、應付、報表、合約及 LINE 投影共用同一逐日分配與來源，不各自重算或猜填單一時薪。舊財務快照、已核銷及人工金額維持原保護，依法定量及正式排班更正流程承接未結差額。 ^ordered-service-pricing-plans

- 只有訂金已收而後續期款未收時，不因訂金默默略過假日差額；保留訂金收付與到期日，依 [雙邊保護及待確認流程](22A_案件帳務三方案與補助流向正式規格.md#holiday-recalculation-protection)。
- **PRICE-05／06／07／08／09**：月嫂客戶負擔於服務結束月 `+ 1` 月 15 日、直接補助部分於 `+ 2` 月 15 日給付；設定 application 於單一 outer UoW 同步未結清義務，已核銷交易、已簽文件及已核銷政府期間快照保持不可變，差額沿 adjustment／refund／追償承接；涉已核銷政府期間快照異動而無入口時回 typed blocker 且零寫入。
- **補助內時薪防護與退款欄位放寬**：
  - 一般／補助市民與原住民之補助內預設：一般市民 `300` 元／時、補助市民與原住民 `350` 元／時；補助範圍內客戶時薪必須等於月嫂時薪且為正整數（Domain Preview／Apply 違反回 typed `422` 零寫入）。非市民補助時數與補助內費率皆為 `0`，全額自費採自費／用盡後費率。
  - `amount_correction` 衍生之客戶退款允許暫無退款帳號（`require_complete=False`），AP 出款清冊依既有規則檢核受款帳戶。永豐銀行對帳以原始備註或正式人工配對驗證案件，詳見銀行流水匯入正式規格 §4.2。

### 2.3 非市民付款與案件類別篩選（`NC-FIN-01～06`）

- 正式核准之非市民案件依 `PRICE-02` 綁定政策全額自費（不另造固定費率），定金收取 `5` 天服務費（加一次樓層費），第一／二期與零金額日期規則沿本 Domain 公式，退款帳戶保留 BeClass 原必填檢核。
- 帳務統計提供「案件類別」篩選：**補助案件（預設）**、**非市民案件**、**全部案件**（兩類聯集不重複計數），按正式身分區分。明細、件數及合計用同一批案件；「全部案件」不把非市民併為市民身分，也不覆蓋 Reporting 的獨立統計。

- **篩選與金額口徑分開**：案件類別由後端依正式身分與計價規則提供，不用案號字首推定；它只決定本次查詢納入哪些案件，不把案件總額、扣除補助後的客戶應繳、銀行實收視為同一欄位。營運週報的分類和計數另依 [週報規格 §5](34_營運報表與統計口徑正式規格.md)，不因帳務篩選而改變。
- **同條件查核**：同一期間有兩筆符合條件的合成案件，一筆在補助類、一筆在非市民類。分別切換兩個單類，再選「全部案件」，明細及件數應各列一次；若單一實收流水同時歸屬兩類，切到單類時不得猜分攤金額或當成實收零，查詢標示該現金口徑不可判定。此案例不裁決個別完成狀態是否應納入期間統計。

### 2.4 SSOT 資料表與寫入邊界

| 概念 | 唯一權威 |
|---|---|
| 付款條款與到期日 | `PaymentTerms` root facts（`client_payment_terms`） |
| 專屬虛擬帳號 | Client Finance（[§3.5 定義](#35-專屬虛擬帳號與單案修改99781699va-0106)；Finance Import 消費同一 typed 結果） |
| 應收／退款／補助退還義務 | append-only obligation events（`client_obligations` projection） |
| 收款／退款／adjustment／reversal | immutable `client_ledger_entries` |
| 核銷分配 | append-only `M:N` allocations |
| 餘額與結清時間 | obligation 與 ledger reducer（`client_payments` 僅相容投影） |

- 不擁有 Orders lifecycle、assignment、正式服務日、銀行原始流水或 Alert workflow。
- 一般期款正式核銷須完整分配所選銀行流水，且所選義務在同一次 Apply 後精確歸零；明示部分收款、取消補收／退款與 0～100 元手續費依各自契約。

## 3. 公開契約與流程

### 3.1 分期規劃、實際開始日同步與通知資格（`CF-DEPOSIT-01～02`）

- **訂金天數與分期規則（`CF-DEPOSIT-01／02`）**：
  - 帳務參數於「補助身分與分段時薪」逐身分設定訂金天數（留空沿用身分規則；`0` 免收訂金服務費；正整數取前 `N` 個有應繳服務費日期計訂金，接著最多 `15` 日列第一期，其餘列第二期）；樓層費計入訂金且整案僅一次。`CF-SCHEME-FULL` 成立時三期應繳皆為 `0`。
  - 服務本金固定為 `有效正式服務時數 × 有效服務單價`（雙胞胎 `450`）；服務前合法胎數更正同交易同步 open 義務，完工確認即凍結原本金；[歷史服務完成後更正](27_歷史訂單生命週期與服務天數帳務正式規格.md#historical-completed-fact-correction)只追加可追溯差額，不重造原期款。
- **第一／二期到期日**：
  - 第一期到期日採 Orders 正式 `actual_start_date`（未確定時暫採預計開始日）；月嫂接受／工會代班保存實際開始日時同交易委派 Client Finance 同步第一、二期到期日（局部代班不重設第一期日）。
  - 第二期有應付正額時，`client_payment_terms.second_payment_due_date` 預設為 `first_payment_due_date + 15 個曆日`（第二期金額為零時存 `NULL`）。
  - **未收期款人工到期日更正**：正式非歷史案件的第一／二期有唯一、全額尚未核銷之 open 應收，且沒有該筆收款（含已沖正）、人工金額覆寫、非現金差額或其他既有帳務保護，且無結案標記時，system administrator 可經 `GET/POST /api/v1/client-payments/{case_no}/due-date-adjustments` 選擇該期到期日，填理由並以帳務版本與冪等鍵確認。只更新該期日期與相符 PaymentTerms，同交易追加事件、遞增帳務版本、寫入 outbox 並取消該期未曾嘗試寄出的舊日期提醒；不改其他期款、金額或已入帳事實。其他場合保留原到期日並拒絕寫入。
- **雙方簽約完成與 LINE 通知資格**：
  - 訂金繳費提醒與各期逾期待辦須同時滿足「客戶及所有月嫂簽約完成」（同案 `order_contract_flow_events.event_type = contract_completed` 且 `contract_identity` 等於現行 Orders 契約識別），逾期於臺灣到期日隔天起且餘額為正成立。
  - 正式訂金核銷於 `orders_deposit_reconciled` outbox payload 保存 `line_deposit_notification=true`；第一期正式核銷於 `projection_refresh` 保存 `line_first_payment_notification=true`（供 LINE 衍生內部通知待辦）；第二期正式核銷保存 `line_second_payment_notification=true`。所有 Query 與歷史無標記資料均不觸發通知。
<a id="unpaid-deposit-override"></a>

- **未付訂金人工放行（`GET /api/v1/orders/{case_no}/client-finance/deposit-skip`、`POST /api/v1/orders/{case_no}/client-finance/deposit-skip/preview`、`POST /api/v1/orders/{case_no}/client-finance/deposit-skip/apply`）**：遇突發狀況時，admin 可經專用 Preview／Apply 放行一般市民、補助市民、原住民及非市民案件。身分別名依 `IDENTITY-FIX-01／02／04` 對照，案件須有尚未付清的訂金應收。放行透過 outbox 交 Orders 推至 `訂單成立`，Operational Stage 標示「定金未付，已人工放行」。Payment terms 異動使放行失效。LINE 案件群組綁定仍要求 `settlement_state = settled`。

<a id="automatic-first-schedule-deposit"></a>

- **自動首排的訂金義務已滿足**。Client Finance 提供正式唯讀判定，訂金已正式核銷至 `settled`，或依完整現行付款條件及正式身分／補助方案確認本案訂金應付為零，皆符合。補助市民及原住民須依本案 [全額免自備資格](22A_案件帳務三方案與補助流向正式規格.md#full-subsidy-no-advance) 判定，不能只按身分類別一律免收。正式免訂金不要求建立零元付款義務、核銷或虛構收款。付款條件缺漏、查無義務、未付款及未付訂金人工放行均不得當成已滿足。Scheduling 自動首排在寫入交易內重讀此判定，不能用舊 Query 結果授權寫入。

<a id="client-cancellation-settlement"></a>

### 3.2 取消結算、違約金與 `direction` 契約

- **取消 Preview／Apply 公開 `direction`（Server-owned Enum）**：每筆 impact 必帶必填 `direction`、非負整數 `direction_amount_ntd` 與比較基準欄位（`before_amount_ntd`／`after_amount_ntd` 為調整前後 obligation target，`current_settled_amount_ntd` 為由不可變 ledger／allocation reducer 重建之目前已結算金額；UI 依回傳的 `direction` 呈現，不由金額正負號或 `action_kind` 推定；例如 `replace_open` 可能回傳 `additional_charge_due` 或 `no_finance_change`）：

| `direction` / `action_kind` | 條件 | `direction_amount_ntd` | `obligation_amount_ntd` |
|---|---|---:|---:|
| `refund_due`（`create_refund`） | `after - current_settled < 0` | `current_settled - after` | `current_settled - after` |
| `additional_charge_due`（`create_stage` / `create_adjustment`） | 新增或 `after - current_settled > 0` | `after - current_settled` | `after - current_settled` |
| `additional_charge_due`（`replace_open`） | `after > before` | `after - before` | `abs(after - before)` |
| `no_finance_change`（`replace_open` / `cancel_open` / `unchanged`） | 未收減額／取消／無異動 | `0` | 視 `before` 變動 |

- **全案取消結算與違約金**：
  - `最終應付 = 服務應付 S + 取消違約金 F`（`F` 不計入月嫂薪資或政府補助）。`淨實收 R` 計入同案有效已入帳收款減去有效退款與沖正。
  - `應退款 = max(0, R - S - F)` 建立一般待退款單；`應補收 = max(0, S + F - R)` 建立待補收（分列服務費與違約金待收）；皆為 `0` 即結清。
  - **成立後未服務**：依 [Orders 零服務終止](01_Orders_Domain.md#order-zero-service-termination) 的正式結果取 `S = 0`；`R` 包含本案訂金、第一期、第二期及其他有效已入帳客戶款項，不限原入款分期或匯款筆數。應退為 `max(0, R - F)`，不足抵扣違約金時為 `max(0, F - R)` 待補收。未履行服務的原待收服務期款由本 owner 正式更正退出待收，不得產生服務應收或沿用登記天數計費；原收款、退款與核銷關係保留可追溯，已退或沖正金額不得重退。歷史更正同步調整帳務；未配對或舊標記不阻擋更正，後續明細由人員確認配對，不補造收款或核銷。可辨識的既有退款／補收由原 owner 調整差額；來源未明的舊差額保留，將目標與待核對情形記入預覽及收據，不另建可能重複的款項，並同步其餘可確認的零服務帳務。更正入口見 [歷史零服務更正](27_歷史訂單生命週期與服務天數帳務正式規格.md#historical-unserved-correction)。

  - **抵扣順序與營收認列**：實收先抵 `S`，餘額再抵 `F`；`已收違約金 = min(F, max(0, R - S))` 列公會營收，以**正式提交／核銷當月（臺灣時間）**歸月（與銀行交易日獨立並存於月報）。
  - 退款核銷支持 `0～100` 元手續費結清與超過 `100` 元人工部分退款；補收分次入款按「服務費優先」分配並即時增加違約金營收；全額結清後提供通知來源予 [LINE 客服與月嫂自助服務 §4.5](20_LINE客服與月嫂自助服務正式規格.md)。
  - **服務費優先抵扣例**。經辦查核或更正一筆既存歷史取消結算，其中服務應付 NT$1,000、違約金 NT$500。淨實收若為 NT$1,200，先抵完服務費，已收違約金 NT$200 列公會營收，另待補收違約金 NT$300。淨實收若只有 NT$800，則全數抵服務費，不認列違約金營收，另分列待補收服務費 NT$200、違約金 NT$500。現行已提供服務的案件依 [Orders 服務中提前結束](01_Orders_Domain.md#order-early-finish) 辦理。

| ID | S 情境與前提 | T 使用者任務 | A 可重現操作 | R 可判定結果 |
|---|---|---|---|---|
| CF-UNSERVED-01 | 已成立但未服務，同案已入帳訂金 5,000 元與第一期款 30,000 元，尚無退款或沖正。 | 按全案已收款辦理退款。 | 選違約金 2,000 元，預覽後確認零服務終止。 | 最終應付 2,000 元、待退款 33,000 元，沒有服務費；取消的未收服務期款不繼續待收，確認不代表已付款退款。 |
| CF-UNSERVED-02 | 零服務，同案累計已收 35,000 元且有效已退 5,000 元，違約金 2,000 元。 | 避免重複退還已退款項。 | 預覽並確認本次結算。 | 淨實收為 30,000 元，本次待退款為 28,000 元；原退款與收款均保留。 |
| CF-UNSERVED-03 | 零服務，淨實收 1,000 元，違約金 2,000 元。 | 核對收款不足時的方向。 | 預覽並確認結算。 | 待補收 1,000 元、無負數退款，不把待補收表示為已收。 |

#### 客戶案件金額與核銷的分工

- 客戶案件資訊讀 Client Finance 的客戶應付；案件總額 T、客戶應付、實收及補助是不同欄位。無生效班表使用約定服務量粗估；正式班表成功保存即讀有效服務日期及適用假日細估，不等開工。已有生效正式班表，只更正約定總服務天數而未更改班表時，可保存案件條件並提示核對班表。共用同步流程按新的約定天數更新粗估，不改原班表細估或其預計期日；新班表成功保存後再按新有效班表重算。正式費率、樓層費等金額條件的更正，同時適用於粗估和細估；細估仍按現行正式班表的服務日期與時數，不必重存班表。正式收付保護照舊。改期涉及雙倍薪時，沿 [22A 的原收付保護](22A_案件帳務三方案與補助流向正式規格.md#holiday-recalculation-protection)，不自動覆寫保護中的金額。簽約預覽維持第五步約定，不由此規則將預計雙倍薪納入契約。
- 細估及完工更正只提供有效應收與預計期日；既有核銷仍以同案正式應收、入款、已退款及沖正核對。明確使用同案層級核銷時可合計選定期款／入款，不要求逐期等額；有明確期別的流水仍遵守期別一致、唯一案件、分配與原銀行入口限制。不以 T 直接減實收決定退款；已核銷後仍按原有效紀錄和補助去向決定差額。

#### 已入帳事實保護與後續結算

- **凍結已入帳的事實，不凍結後續結算**。已確認的收款、出款、分配、沖正和原交易憑證保留，既有收付不因新事實而被覆寫、重拆或改歸屬。依同案最新正式業務事實計算尚未結清的差額，交由原 owner 的退款、差額更正或沖正流程處理；有收付紀錄不等於沒有可處理的差額。
- 確認時重讀正式來源、已核銷金額、既有待退／待收、款項歸屬與版本，只處理可證明的剩餘差額，不另開重複義務。來源不明、已人工保護的本金、來源互相衝突或既有結案等受限情況，保留原帳並顯示具體待核對原因。只查詢、重整、預覽，不得自行匯款或視作已核銷。
- 提前完工只是一種正式事實變更；補助特定保護依 [補助方案正式規格](22A_案件帳務三方案與補助流向正式規格.md#scheme-classification)，不得把一般退款與台新補助退還混算，假日、已付補助及跨歸屬保護規則不放寬。

#### 提前完工與完工補正時重新結算已核銷入款

- [Orders 服務中提前結束](01_Orders_Domain.md#order-early-finish) 正式儲存新天數及完整替代班表後，Client Finance 在同一交易依有效服務計價調整期款。一般訂單與歷史訂單於服務完成後，正式補正成功且確認客戶多付（已核銷有效實收扣除有效已退與沖正後超過重算後的同源應付）時，自動建立或調整一般待退款，不自動執行匯款。部分繳款也適用。非現金差額處置只用於結清原應收，保留原核銷與已退款紀錄，由原退款入口承接後續處理；沿用案件帳務抽屜的既有表格與操作。
- **一般與歷史完工後補正**：正式補正成功後，Client Finance 在既有改帳交易沿用合併計算差額。期款可分別核銷，無須逐期金額相等；自動建一般退款前，按同案、同客戶、同一收款用途合併各期，確認更正後確有現金超收。只計已核銷的客戶現金，納入有效退款及其沖正；不計未核銷流水、補助代付或其他收款用途。單期多收但合併後仍有差額待收，不自動建退款；原核銷不挪用，經辦仍可用既有合併核銷功能。
  - 一般訂單完工後，列表與單案以同一正式班次及同案有效期款／差額義務讀取期別。凍結期款與重算不一致時，須由正式差額義務本金對平（補收加、退款減）；只有重算為零且沒有有效正額義務的期別可顯示免繳。待退不代表已退款，取消及成立後未服務不套用此證明。
- 有超收時，沿既有一般退款義務建立或調整未退餘額，保留已核銷收款、已退本金、正式認列手續費及沖正。補正重送不重複建單，不為同一差額同時留下失效的待退及新待收。本流程不自動出款，不改第九步取消結算、補助退款或補助方案判斷。
- **預計退款日**為訂單正式服務結束後次月 15 日，非補正日或原期款到期日。沿用原銀行出款自動核銷規則；須有實際退款流水且符合既有唯一配對條件，到期日不是已退款。無法取得正式結束日或不能唯一配對時，不用推算日期或猜配對，不覆寫已退款紀錄。
- 已驗證的零服務終止案沒有開放期款時，案件帳務可由單筆同案永豐原入款開啟既有終止入款預覽，不補造應收。無應扣金額時，同交易建立等額一般待退款，預計日為原正式取消日的次月 15 日，不從入款日或本次核對日推算。原銀行存證、預覽及冪等保護仍適用。

| ID | S 情境與前提 | T 使用者任務 | A 可重現操作 | R 可判定結果 |
|---|---|---|---|---|
| CF-COMPLETED-REFUND-01 | 一般或歷史完工案，同用途有效現金實收 42,000 元，更正後應付 40,000 元。 | 確認實際超收。 | 從各自的正式入口儲存補正並重送、重新開啟案件帳務。 | 只建一次一般待退 2,000 元；未自行出款，失敗保存不建單。 |
| CF-COMPLETED-REFUND-02 | 同用途第一期多收 2,000 元、第二期少收 5,000 元；或服務收款 38,000 元另有不同用途收款 5,000 元，服務應付 40,000 元。 | 確認無超收不建退款。 | 正式儲存後查一般退款及原期款。 | 兩例皆不新增待退款，保留原核銷。 |
| CF-COMPLETED-REFUND-03 | 待退款原為 1,600 元，已正式核銷退款本金 400 元；再補正後總應退為 400 元。 | 只調整未退餘額。 | 從原出款入口核銷 400 元，再儲存第二次補正、重送。 | 已退 400 元、待退 0 元，已退紀錄不變，不因同一差額新增待收。 |
| CF-COMPLETED-REFUND-04 | 12 月完工，應退 2,000 元；次年 1 月有唯一符合原規則的出款，銀行款 1,985 元、正式手續費 15 元。 | 驗證預計日與自動核銷。 | 儲存補正，從原入口匯入及重送流水；另測跨月與多筆相符。 | 預計日為次年 1 月 15 日；唯一符合者結清 2,000 元，不再多補 15 元。跨月或無法唯一配對不自動核銷。 |
| CF-COMPLETED-REFUND-05 | 已核銷現金 36,000 元，另有補助代付 12,000 元，更正後客戶應付 40,000 元。 | 避免補助被當一般退款。 | 正式補正後查兩種退款明細與補助方案。 | 不生一般退款；既有補助金額、收款方與方案仍按獨立證據及原規則判定。 |

#### 結束服務後確認永豐入款 ^sinopac-late-receipt-refund

- 永豐入款可在零服務取消前或後匯入。兩種順序都要能在結束後核對原入款；已有實際服務而提前結束亦適用，不需建立取消事件。匯入或預覽不是入帳；仍須憑原銀行流水確認收款及唯一案件。無法確認歸屬時維持待核對，列出原因，不建退款。
- 確認後保留原入款方向及核銷關係，依本節原結算規則核算餘額。零服務只扣適用違約金；提前結束扣實際服務應付與任何已依既有規則確認適用的費用，不以原排定服務量計價。已退款與沖正按有效紀錄納入，重算只新增或調整尚未結清的待退款，不重寫既有正式收付。
- 撤掉未履行服務的原期款，不妨礙確認同案已發生的銀行入款；不得為了核對補造服務應收、重開訂單、修改排班或自動出款。相同流水重匯或重送確認不得重複認列入款或新增退款。
- **歷史訂金補核銷（CF-SINOPAC-END-04）**：依 [歷史零服務更正](27_歷史訂單生命週期與服務天數帳務正式規格.md#historical-unserved-correction) 已正式確認「成立後未服務」的案件，即使當時客戶已匯訂金、系統尚未核銷且沒有待收訂金列，仍從銀行對帳「核對交易」以原永豐入款證據確認同案。辨認本案使用正式歷史更正或仍有效的原取消結算，不以狀態文字或舊『已付』標記代替證據。正式成功後保留該入款及與案件的關聯，按本節結算建立或更新待退款。不要求重走取消／成立，也不改一般訂單的成立與訂金流程。

| ID | S 情境與前提 | T 使用者任務 | A 可重現操作 | R 可判定結果 |
|---|---|---|---|---|
| CF-SINOPAC-END-01 | 零服務、無違約金；同案永豐入款 5,000 元。 | 核對取消後發現的實收。 | 分兩個隔離案例：先匯入但未核銷再取消；先取消再匯入。最後各確認原入款。 | 確認前不因匯入建退款；兩例確認後各有一筆 5,000 元待退款。入款仍為入款，沒有退款出款。 |
| CF-SINOPAC-END-02 | 提前結束且正式服務應付 2,000 元、無其他費用；同案永豐入款 5,000 元。 | 核對收款後退還未使用的部分。 | 分別在提前結束前、後匯入，均在結束後確認原入款。 | 各得 3,000 元待退款；保留實際服務及訂單結果，不新增取消事件。 |
| CF-SINOPAC-END-03 | 同一流水已成功核對，或尚無法確認唯一案件。 | 防止重複或錯案退款。 | 對已核對流水重匯、重送；另以無唯一案件的流水嘗試確認。 | 已核對流水不增加入款或待退款；無唯一案件仍待核對、無入帳或退款。已退金額不重退。 |
| CF-SINOPAC-END-04 | 歷史案件已正式補正為成立後未服務。原永豐訂金入款 5,000 元未核銷、可唯一對案、沒有待收訂金或違約金、未退款。 | 核對歷史訂金並確認待退款。 | 從原銀行明細「核對交易」，先預覽再確認；重新開啟同一交易及案件，重匯入或以同鍵重送。 | 預覽不寫帳。正式成功後保留原入款及核銷回執，只出現一筆 5,000 元待退款；狀態不變，不新增待收期款、排班、薪資或退款出款。 |
| CF-SINOPAC-END-05 | 同一情境的反例：案件不唯一、無有效終止證據、或仍有無法解釋的餘額。 | 避免錯案、自動補帳或隱藏原因。 | 從原交易查閱可否核對並讀回案件。 | 保留待核對並說明具體缺項；不引導選取已撤掉的訂金，不建立收款或退款，不因缺資料回報結清。普通仍有待收期款的訂單仍用原入款核銷路徑。 |

### 3.3 差額處理與人工金額更正契約（`CF-DIFF-01～10`、`CF-SCHEME-*`）

- Client Finance 與 [案件帳務三方案](22A_案件帳務三方案與補助流向正式規格.md) 及 [帳務差額處置](22B_帳務差額處置與工作台UI正式規格.md) 共用規則，嚴禁另設第二套三方案或手續費公式：
  - **CF-DIFF-01／09**：支持系統應收／應退款人工結果更正並維持「自動計算／人工更正」模式切換（`DIFF-RECALC-01`）。
  - **CF-DIFF-02／03／04／10**：少收保留餘額追收／協調合繳；客戶多付時另立應退給客戶的退款；退給客戶的金額超過該退款義務的應退餘額時，另立向客戶追回的追償（詳細追償與手續費結清見 [Staff Payables 與 Client Refund](16_Staff_Payables與Client_Refund正式規格.md)）；歷史原因無法查明之案件人工核銷僅作案件標記並排除實際統計；同案多筆入款並列明細與合計直接核銷。
  - **CF-DIFF-05／06／07／08**：分別對應「同意減收服務費（不改月嫂薪資）」、「由工會負擔客戶入款手續費（月嫂薪資不變）」、「工會承擔客戶退款超付追償不再追回」、「確認不用再補付／退款（僅限客戶退款少退與多付款不用退回，不另存同意證明／操作紀錄）」。
  - **退匯例外**：銀行流水已分類為「客戶退匯」且已確認唯一案件時，經辦才可在抽屜人工選取同案有效的原退款。經 `refund-return` 預覽並確認套用後，核銷該筆退匯流水，並只重開該筆原退款，不重開客戶應收，也不計入補助退還。銀行退回金額與原退款不符時不得套用。
    - **正例**：銀行退回 NT$300，已確認唯一案件且同案有效的原退款為 NT$300。經辦選取該筆原退款、預覽並套用，該筆退匯流水核銷，原退款重開 NT$300；客戶應收和補助退還不變。
    - **反例**：其他條件相同，銀行實際退回 NT$299，而原退款為 NT$300。預覽不接受這筆退匯，原退款不重開。

### 3.4 不可變帳本、補助退還分離、調整單與釋放確認

<a id="client-subsidy-funded-settlement"></a>

- **`CF-SUBSIDY-COVERAGE-01` 補助代付**：Client Finance 接收 [三方案正式判定與觸發](22A_案件帳務三方案與補助流向正式規格.md#scheme-classification) 的有效代付來源。以原正式出款核銷分配為身分，記一筆可追溯的非現金結算。方案一以同案有效客戶淨自備款收齊、同案台新月嫂補助出款足額正式核銷為金流證據；政府整期入帳與成員不參與抵充或結清。新收據的政府回執欄留空；既有正整數回執照原來源讀取與投影。金額不超過該有效分配、本案有效補助與原應收內仍待清的補助負擔。沿原義務或其有效分配取得被補助涵蓋的期款；無法確定時留待核對，不按期別或日期猜配。原應收已按淨自備額立帳者不再抵扣。補助代付不改原應收金額、案件計價、客戶實收、已收款筆數或銀行流水，不屬折讓或損失。保留其他未清款。
- **`CF-SUBSIDY-COVERAGE-02` 防重與沖正**：同一正式出款分配只認列一次。正式沖正原出款時，按原配對追加反向結算，只重開該筆代付曾抵掉的應收，保留原因與正反紀錄。正式沖正客戶收款使代付失去依據時，也按原配對解除無效認列並列待核對，不反轉無關銀行交易。政府資金沖正僅依原政府回執解除明確綁定該來源的舊收據，不撤銷不帶政府回執的新收據。方案二沿既有補助退款義務及其沖正，不重開原服務費應收。

- **收款統計與禁止連環沖正**：收款工作區「已收款」依 `entry_type=receipt` 計 `receipt_entry_count`（不含調整、退款、沖正）。原交易永不 UPDATE；嚴禁 `reversal-of-reversal`，疑似錯誤沖正僅能於警示核查後由 Preview／Apply 建立新調整單。
  - **已收款筆數例**：在相同查詢條件下，帳本有 2 筆收款，另有 1 筆調整、1 筆退款及 1 筆沖正。查看收款工作區時，「已收款」的筆數為 2，不是 5。
- **一般退款與補助退還業務線嚴格分離**：

| 業務線 | payout entry | return／reversal entry | obligation projection |
|---|---|---|---|
| 一般客戶退款 | `refund` | `refund_reversal` | `pending → partially_refunded → refunded` |
| 客戶補助退還 | `subsidy_return` | `subsidy_return_reversal` | 獨立 `subsidy_return` 進度，不與一般退款互抵 |
| 客戶收款沖正 | — | `reversal` | 僅重開 `receivable` |

- `GET /api/v1/finance-reports/client-subsidy-returns` 維持 bounded cursor、缺值不填零、缺帳號不隱藏案件。
- **Adjustment Scope**：`client_only` 不檢查或遞增 Payroll 版本；`client_and_staff` 強制 client delta 等於 staff allocation 合計且同交易 CAS 兩端版本；沖正必須沿用原 scope。
- **Historical `paid | settled` 證據**：無法取得銀行事證時允許綁定 `historical_adoption`、方向、exact obligation、`actor`、`reason`、`evidence`、版本、fingerprint 與 receipt 之歷史處分（未知日期存 `null/unknown`）。
- **未收訂金釋放確認（`UnreceivedDepositConfirmation`）**：Scheduling 釋放已保留但尚未建立訂金應收之檔期時，借用外層交易鎖定 Finance account 並確認零義務／事件／ledger 歷史；存在異常或正式歷史時回 `deposit_receipt_unconfirmed`。

### 3.5 專屬虛擬帳號與單案修改（`99781699`、`VA-01～06`）

- **帳號來源**：以案件編號的民國年度判斷。一般案 115 年含以前只使用匯入對照，缺對照或對照不唯一時待確認。115 年含以前非市民案有唯一有效登錄時使用實際配號，無登錄時使用非市民公式，有歧義時待確認。登錄後本案退出公式反查。116 年起的一般案與非市民案沿各自公式，名冊單案設定唯讀。名冊設定及帳務匯出保留匯入及內建來源，後續契約與繳款資訊讀取有效帳號。
- **公式與撞號**：固定前綴 `99781699`；9 碼案件號取前三碼民國年＋後轉三碼序號；非市民取民國年＋`(流水號 + 500)` 三碼（如 `A115001` → `99781699115501`）。有效匯入對照優先，公式號碼若已被匯入對照占用，或命中多個公式案件，不提供該公式帳號。收款帳號須可唯一反查至本案。
- **永豐客戶存入 3 階段判定**：(1) 解析 14 碼銷帳編號定位唯一案件 → (2) 單一未清期款金額完全一致自動精確核銷 → (3) 無法以金額定位時比對交易日與到期日年月（同月唯一等額自動核銷；同月唯一不同額呈現差額；跨月／多候選／缺日期進待核對並於案件抽屜呈現）。
  - **先比金額，再比年月**：同一筆永豐存入由原檔的 14 碼銷帳編號唯一定位到本案。若本案只有一期未清、應收 NT$1,000，且實付 NT$1,000，即使交易日與該期到期日跨月，仍先依金額精確核銷。其他條件相同，若實付 NT$900，無法以金額定位，才比對交易日與到期日的年月；因跨月，該筆在案件抽屜列為待核對，不自動核銷。
- **單案虛擬帳號修改（`VA-01～06`）**：
  - Endpoint：`GET /api/v1/admin/client-finance/cases/{case_no}/virtual-account` 與 `POST /apply`。
  - 115 年含以前直接儲存，沿用 `expected_mapping_ids` 防止過期更新。同一交易取代本案全部匯入對照並保存 `admin_command_receipts`。一般案仍拒絕他案占用。
  - 歷史非市民更正檢查實際登錄的占用。若占用案皆為 Orders 目前正式取消，經資料庫受限專用程序只移除其指定帳號，同交易登錄本案並記錄轉出案號。若任一占用案有效、已重開或無法確認正式取消，拒絕寫入並回報衝突案號。提交時重驗歸屬及狀態。帳號更正保留已簽契約、既有帳本及分配。
- **Excel 帳號對照**：一般案保留既有批次新增、略過、同案多筆歷史對照及重送規則。一般案列欲新增的號碼若已有唯一生效的非市民匯入對照，略過該列並顯示占用案號，其餘有效列照常匯入。支援 115 年含以前的已建檔非市民案，預覽列出適用性、轉出或衝突案號。套用前重驗對照與取消狀態。涉及非市民列的同檔帳號跨案衝突，以及同一非市民案被指定多號時，拒絕衝突群組。非市民案已有不同對照時，透過單案確認取代。正式切換前唯讀確認現存且即將生效的非市民對照。

### 3.6 Typed Commands、Errors、Ports 與 Live Writer Exit

- **輸入 Ports**：`OrdersTermsFactsPort`、`OfficialServiceDaysPort`、`ClientEligibilityPolicyPort`、`FinanceImportCanonicalIncomingFactsPort`、`FinanceImportClientReceiptDispatchPort`、`FinancialAdjustmentFactsPort`、`GovernmentSubsidyReceiptAllocationFactsPort`。
- **輸出 Ports**：`ClientFinanceImpactPreviewPort`、`ClientSettlementFactsPort`、`ClientFinanceRootFactsOutboxPort`、`ClientFinanceQueryPort`。
- **Commands**：`QueryClientFinance`、`Query/Preview/ApplyClientDepositSkip`、`Preview/ApplyClientReceiptReconciliation`、`Preview/ApplyClientRefund`、`Preview/ApplyClientAdjustment`、`Preview/ApplyClientReversal`、`Preview/ApplyClientSubsidyReturn`、`Query/Preview/ApplyClientSubsidyAdvance`、`RebuildClientObligationsForCase`、`Query/Preview/ApplyHistoricalClientPaymentRepair`。
- **Stable Errors**：`client_finance_case_not_found`、`invalid_client_finance_intent`、`bank_fact_not_eligible`、`bank_transaction_date_missing`、`bank_currency_not_twd`、`client_subsidy_memo_recipient_unconfirmed`、`client_obligation_not_found`、`allocation_not_exact`、`client_receipt_underpaid`、`client_receipt_overpaid`、`client_finance_identity_ambiguous`、`reversal_target_invalid`、`reversal_amount_exceeded`、`adjustment_evidence_required`、`client_finance_candidate_stale`、`idempotency_conflict`、`transaction_failed`、`subsidy_advance_not_due`、`subsidy_advance_already_recovered`、`subsidy_advance_settlement_ambiguous`、`client_finance_direction_missing`、`client_finance_direction_amount_mismatch`、`deposit_receipt_unconfirmed`、`historical_client_payment_not_eligible`、`historical_client_payment_direction_ambiguous`、`historical_client_payment_obligation_binding_invalid`。
- **Writer Exit**：僅 Client Finance adapters 可寫 obligation event、client ledger、allocation、refund、adjustment、reversal 與 settled projection；`services/client_payment_writer.py`、`client_payment_transactions.py`、`client_receipt_reconciliation.py`、`client_subsidy_return_*.py`、`client_payment_snapshots.py` 與 `db_service.py` 不得寫入根事實。

## 4. 驗收標準

### 4.1 歷史非市民虛擬帳號

| S 情境 | T 任務 | A 操作 | R 通過條件 |
|---|---|---|---|
| 115 年含以前非市民案使用內建號 | 單案更正實際配號 | 在名冊儲存並回讀兩個來源欄位，再查完整帳號及六碼 | 唯一實際號生效，原公式號退出本案反查。116 年起維持唯讀。 |
| 同號已登錄給其他案件 | 判斷能否轉入 | 以正式取消案與仍有效或已重開的來源分別提交 | 只移轉取消案的指定對照，保留來源其餘對照。有效案占用時零寫入並顯示案號。 |
| 非市民案已取得實際號 | 避免後續 Excel 改變帳號歸屬 | 匯入含同號衝突列及另一筆有效一般案列的工作簿 | 衝突列略過且顯示占用案號，非市民帳號持續生效，有效列照常匯入。 |
| 115 年含以前一般案有唯一、缺少或歧義對照 | 保留銀行匯入辨識 | 用同一批原始永豐及台新流水執行升級前後匯入 | 逐筆比較是否入庫、分類、案件、對象及待核對原因，結果一致。 |
| 同批一般案流水具備入款或出款核銷條件 | 保留實際入帳結果 | 在升級前後執行重配與核銷，回讀帳本並重送 | 每筆案件、對象、款項、金額及分配一致，重送只入帳一次。 |

1. 補助內客戶與月嫂時薪一致驗證（違規 422）、非市民 5 天訂金與 `A` 字頭帳號 `115501` 映射、補助與非市民兩類互斥、全部案件為兩類不重複的聯集，各篩選的明細／件數／合計一致皆零寫入誤差。
2. 取消結算在違約金 `0／500／2,000／2,500` 及跨月補收／手續費 `0～100` 元情境下，`refund_due`／`additional_charge_due`／營收歸月與公會實付一致；`client_only`／`client_and_staff` 調整與 `refund`／`subsidy_return` 分離無混淆。
3. 永豐三階段配對、同案多筆合計核銷與 `VA-A1..A5` 單案帳號修改防跨案／stale 409／同命令重播全數成立；`UnreceivedDepositConfirmation` 在空財務歷史下放行、有正式歷史時回 `deposit_receipt_unconfirmed`。

| ID | S：情境與前提 | T：任務 | A：操作 | R：結果 |
|---|---|---|---|---|
| HOLIDAY-PRICE-01 | 未收付一般案含平日及一個雙倍假日，另有同日歷史案 | 核對客戶加成 | 開啟後讀案件總額與各期 | 一般案只加成該日有效服務費，總額與應收同源；歷史案不變，補助與樓層費不倍增 |
