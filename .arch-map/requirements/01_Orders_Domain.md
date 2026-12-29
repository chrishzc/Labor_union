# Orders Domain

## 1. 文件邊界與所有權

- 狀態：`current-spec`
- Owner：Orders Domain（`domains/orders/`、`subsystems/orders/`）
- 單一負責範圍：訂單識別（`case_no`）、Order Terms（`start_date`、`service_days`、`service_hours_per_day`、`requires_cooking`、`floor_fee` 與每日服務時段三欄 `service_start_time`/`service_end_time`/`service_end_day_offset`）、`actual_start_date` 確認與更正、具跨 Domain 影響之不可變 Terms 事件、Cancellation 與 Controlled Reopen 事件、Lifecycle 狀態機與 `order_service_data_locks`、完工時刻（`AutoCompleteOrderService`）與完工後日期更正（`official-service-dates`）、Contract Completion 交易協調，以及訂單終結切換（`case_terminal_closure`）outbox 發布。
- 關聯引用：見 [Global 共同契約](00_Global_共同契約.md)、[訂單看板、事前日期與歷史採納](01A_訂單看板與事前日期及歷史採納規格.md)、[Assignments / Scheduling Domain](02_Assignments_Scheduling_Domain.md)、[Payroll Domain](03_Payroll_Domain.md)、[Client Finance Domain](04_Client_Finance_Domain.md)、[External Integration / Access Control](17_External_Integration_LINE_Access正式規格.md)、[LINE Gateway 與通知投遞](17A_LINE_Gateway_Inbox與通知投遞正式規格.md)、[Case Import 與非市民待審](17B_Case_Import與非市民Redis待審正式規格.md)、[LINE 客服與月嫂自助服務](20_LINE客服與月嫂自助服務正式規格.md)、[Contract Signing 正式規格](21_Contract_Signing_Commitment與正常驗收資料鏈正式規格.md)、[LINE 身分管理與解除](23_LINE身分管理與解除正式規格.md)、[歷史訂單生命週期與服務天數帳務](27_歷史訂單生命週期與服務天數帳務正式規格.md)。

## 2. 核心不變量與資料模型（SSOT）

| 資料 | 類型 | 唯一權威 |
|---|---|---|
| Order Terms | root_fact | Orders aggregate；具跨域／lifecycle 影響異動另存有效 Terms event |
| 下廚需求（`requires_cooking`） | root_fact | Case Import 正規化結果或 Orders Terms event（未綁定 Client BeClass 時存 `NULL`，禁預設否） |
| 每日服務時間 | root_fact | `service_start_time`、`service_end_time`、`service_end_day_offset`（`0 \| 1`，禁止由時刻大小猜測跨日） |
| actual start | root_fact | 無正式 Scheduling 時存於 Orders aggregate；已有正式安排或延遲訂金重認存為 Actual Start event |
| planned end | derived_projection | 凍結 `planned start`、目前 Terms 與規劃服務日 |
| actual end | derived_projection | 有效 assignment-owned 正式服務日最大日期 |
| lifecycle status | derived_projection | Lifecycle evaluator（嚴禁 caller 傳入 `target_status`） |
| cancellation／controlled reopen | immutable_event | Cancellation／Reopen event（重開不刪取消歷史） |
| 曾成立與零服務終止 | owner fact／derived_projection | 曾成立依 Orders 已提交成立歷程或正式採納的歷史成立證據判定；[歷史零服務更正](27_歷史訂單生命週期與服務天數帳務正式規格.md#historical-unserved-correction)例外依本次人員明確確認曾成立及未服務。零服務終止保存人員確認與來源，投影為「成立後未服務」，不得只靠目前狀態字串或登記天數推定 |
| service-data lock | 不可逆 derived fact | `order_service_data_locks`（`completed` 或完工確認成立，永不回退或因退款解鎖） |
| lifecycle version | concurrency projection | 每個成功非重播命令遞增 1 |
| `orders.staff_id`／`orders.deposit_date` | compatibility_projection | 嚴禁作為排班／薪資／訂金到期日 fallback（正式訂金日由 Client Finance 擁有） |

- Orders 不擁有：`client_name`、訂金／收退款明細、assignments／正式服務日／檔期鎖／`actual_hours`、月嫂薪資或 Alert workflow。
- **政策與費率版本保護**：案件於系統建立當下綁定費率政策及個案調整；補件、日期更正與重排維持原適用政策版本。

## 3. 公開契約與流程

### 3.1 Lifecycle 狀態機與 `case_terminal_closure`

輸入僅接受：有效取消事件、契約完成事實、訂金有效核銷、[Client Finance 有效未付訂金人工放行](04_Client_Finance_Domain.md#unpaid-deposit-override)、actual start 確認、最後正式服務時刻、Domain blockers、客戶義務結清與不可逆服務資料鎖。評估優先序：

1. 存在有效零服務取消結果 → 曾成立者為 **成立後未服務**，未成立者為 **訂單取消**；成立證據與實際服務量由 Orders 核對，不接受 caller 指定結果狀態
2. 全部約定服務已完成 → **訂單完成**（此後一律拒絕取消，回 `order_cancellation_after_full_service`）
3. （目前狀態為 **訂單成立** ∨ 滿足 **訂單成立** 條件）∧ execution schedule 有效 ∧ actual start 已到 → **服務中**。首份班表若因訂金門檻未通過而阻擋儲存，不得當成有效班表預覽為服務中；按當前有效訂金事實推導候選狀態，不寫入案件。
4. 訂金有效核銷 ∨ 有效訂金未付人工放行 → **訂單成立**（不代表已簽回，亦不單獨授權 execution conversion）
5. 其餘 → **洽談中**（缺進件欄位則維持 `待補件`）

- **`case_terminal_closure` 交接**：上列判定的是訂單狀態，不是 LINE 選單是否恢復。案件進入終局閉環時，Orders 在同一 outer UoW 寫入 `case_terminal_closure` event（含 `case_no`、`terminal_kind`、resulting version、nullable `source_subject` 與 idempotency identity）並發布 outbox。由 [LINE 身分管理 §7.2](23_LINE身分管理與解除正式規格.md#72-orders-terminal-closure-auto-restore) 核對來源身分、版本與能力。只有該 LINE 帳號的 staff 綁定仍有效、該帳號所有有效客戶角色案件均經各自負責方回讀確認已終局，且事件未處理、版本一致，才建立一次預設選單恢復工作與收據；這不等於選單已恢復。核對來源後，一般客戶沒有 staff 綁定時依該節保存 `noop_not_staff` 收據，例如來源身分為空且案件客戶未綁 LINE。案件客戶已綁 LINE 卻缺少來源身分時，屬身分不符，不寫入。
  - **正例**：同一 LINE 帳號的 staff 綁定有效，有兩件有效客戶角色案件。兩件回讀皆已終局，且其餘交接條件符合時，才建立一次該事件的恢復工作與收據。
  - **反例**：同一帳號的其中一件有效客戶角色案件已終局，但另一件尚未終局，其餘交接條件皆符合。這次交接不建立恢復工作，記下 `blocked_active_client_case`。

### 3.2 `AutoCompleteOrderService` 與完工後日期更正

- **完工時刻與鎖定**：以最後正式服務日（`actual_end_date`）為基準，依訂單記錄的跨日偏移和服務結束時間，算出台北時間的完工時刻。分段服務以同一生效逐日工時／調整回執 owner 核對整案分段總服務量；最後正常服務日以該段名目時數自原訂開始時刻推導當日或跨日完工時刻。背景派工分頁以相同精確條件核對後才入列，不使用首段時數提前或延後完成。
  - 最後正式服務日若為 [合併、分裂後的協調時段](02_Assignments_Scheduling_Domain.md#service-date-merge-split)，以該日臺北日終 `23:59:59.999999` 為完工時刻，日終前不得自動完工；畫面顯示該日日終。不能套用原訂時間或由時數猜測實際上下班時間。只有較早日期採協調時段、最後日為正常班次時，仍依最後日的原訂時段與跨日設定。
  - 完工服務量依 Scheduling 逐日有效時數核對合約總時數；合法合併、分裂不要求實際日期筆數等於原訂天數。日期唯一、有效人員歸屬、Orders 結束日與最後正式服務日一致及既有控制仍須成立，查詢與背景到期發現採相同條件。
  ```text
  completion_instant = actual_end_date + service_end_day_offset + service_end_time  # Asia/Taipei
  ```
  - **未達時刻**：一筆服務中的訂單已符合其他自動完工條件，最後正式服務日的班次為 21:00 至次日 05:00。系統在次日 04:59 評估時，該次評估不會將訂單轉為「訂單完成」，也不會建立完工服務資料鎖。
  - **達到時刻**：同一案件在次日 05:00 或之後接受系統評估，且無完工阻擋時，訂單轉為「訂單完成」，服務日期、時數、服務單價與樓層費同時鎖定。承辦人不需在工作台另行確認完工。
- **唯一正式持久化入口**：`AutoCompleteOrderService` 於單一 outer UoW 鎖定 lifecycle aggregate、effective Scheduling generation、assignment-owned 正式服務日、`actual_end_date`、完整時段 tuple 與 active controls，當 `evaluation_at >= completion_instant` 且無 `auto_complete` blocker（與 Scheduling 請假代班原子序列化 CAS Orders version），轉為 `訂單完成` 並立即建立 `order_service_data_locks` 凍結服務日期、時數、服務單價與樓層費（非財務聯絡個資仍可獨立更正）。完工 outbox 保留 `line_service_completion_notification=true` 標記。LINE 投遞依 [Gateway 正式規格](17A_LINE_Gateway_Inbox與通知投遞正式規格.md#2-line-webhook-inbox-與-delivery-task-骨架)。
- **自動派工範圍**：只發現一般「服務中」案件。尚未重啟的「歷史訂單－服務中」不排入自動完工；重啟後進入一般服務流程才依生效班表及完工時刻派工。
- **完工帳務交接**：同一交易先同步正式月嫂應付，再由原帳務規則檢查已確認的補助方案。轉付月嫂承接有效補助分期，先墊後退須有客戶實際墊款才建立正式退款，政府直付或方案未確認時不建立客戶補助退款。
- **唯讀狀態查詢**：`GET /api/v1/orders/{case_no}/service-completion` 回報權威完成時刻與目前進度。已成立且尚未首排的正常案件回 `200`、`awaiting_schedule`，完成時刻留空並指出缺少正式排班。權威事實不一致時按共同錯誤契約回傳錯誤代碼及阻擋原因。一般工作台無人工「辦理完工確認」，由背景工作委派正式完工處理。
- **同步完工日期（服務中例外）**：在「確認服務日期與排班」的自動完工狀態旁提供小型文字按鈕「同步完工日期」。僅對有案件編輯權限、案件仍為「服務中」、且訂單既有實際結束日與目前生效正式班表最後一個有效工作日不一致時顯示。預覽顯示訂單舊日期與正式班表最後一日，不提供手填日期。其他狀態、無可信正式班表、日期一致時不提供操作。
- **確認保存**：服務端校驗既有權限及狀態，鎖定並重新讀取訂單版本與有效班表；版本或來源改變須重新預覽。只以最新有效正式班表的最後工作日同步 Orders 實際結束日，不改班表、合約天數、服務時數、應收應付、補助、核銷或付款日。不新增資料庫欄位、不直接改完工狀態、不通知 LINE。已同步後重送不得重複寫入。同步不解除任何既有完工條件；既有背景工作按 §3.2 評估，已過到期時間的案件依既有補抓規則處理。提早結束仍有有效班次的服務，走既有提前結束流程，不靠本入口截短班表。
- **驗收（STAR）**：S：服務中，合併／分裂後正式班表末日 11/26、總量仍 60 小時，訂單結束日 12/4。T：解除日期差異造成的完工阻擋。A：先只讀取頁面，再點「同步完工日期」，確認 12/4 → 11/26，讓原排程評估；對照取消預覽、未授權、過期版本、無正式班表、日期一致，以及末日仍未到。R：未確認及不可寫情況零寫入；有效確認只更新訂單日期，原班表與原帳不變。若末日已過且無其他阻擋，原完工流程只完成一次；未到時間或仍有有效 blocker 不完工。正式完工後，本案已綁定月嫂在原群組重開「小幫手」才看見滿意度調查；同步前不提前顯示。
- **胎數鎖定**：一般案件開始服務後維持既有胎數鎖；縮短服務、補助更正或帳務差額確認均不解鎖。既有 [歷史服務完成後更正](27_歷史訂單生命週期與服務天數帳務正式規格.md#historical-completed-fact-correction) 狹義例外不變。
- **完工後服務日更正（`official-service-dates`）**：已完成案件若只需更正服務日期，且服務天數不變、不涉及調整、補助退還等價格變動，可走正式服務日更正。Scheduling 以 replacement 更新各 assignment 的服務日並推進 `actual_end_date`，不解除原資料鎖、不改寫原完工事件，也不新增金融義務。 若依共用判定已有核銷或調整而凍結帳務，Apply 回執及同鍵重播皆附上凍結提醒；一般不重算的日期更正不冒稱已凍結。
- **服務人員或區段更正**。見 [Scheduling 多月嫂調整](02_Assignments_Scheduling_Domain.md#multi-caregiver-service-correction)。歷史結清狀態依 [歷史帳務完成投影](27_歷史訂單生命週期與服務天數帳務正式規格.md#7-帳務完成投影) 處理。

<a id="order-completion-catchup"></a>

#### 過期完工的補抓 ^order-completion-catchup

背景發現流程須涵蓋所有 `completion_instant <= evaluation_at` 且符合完工條件的案件，不限當日到期。人員今日縮短服務天數、將最後有效服務日改為昨日後，Terms Apply 同步保存服務天數、有效班表及 `actual_end_date`；之後由同一 `AutoCompleteOrderService` fresh-read 並辦理完工。不得要求人員把結束日改到今天、再修改一次資料或改走取消才能推進。完工前仍保留既有時段、排班一致性、版本與 blocker 檢查；背景未執行或有阻擋時，查詢須能分辨等待評估與阻擋原因。工作階段與結算依 [看板 §2.2](01A_訂單看板與事前日期及歷史採納規格.md#22-未完成清單與-beta-看板wb-state-0105)。

### 3.3 訂金 Reversal 與開工重認

- **訂金沖正與開工後補繳**：訂金是否有效，以 Client Finance 為準。當訂金由未結清變為已結清、或由已結清變為未結清，才在同一工作單元（UoW）送出對應的 `deposit_reconciled` 或 `deposit_reversed`，並附 `deposit_settlement_identity`。系統管理員經專屬入口逐筆沖正純訂金收款；仍未結清時只更新帳務投影及待辦，不重覆送出生命週期事件。已結清訂金沖正後重開帳務義務並列為異常；若案件已為 **訂單成立** 且已有有效正式排班，開工日已到仍依 §3.1 進入 **服務中**，已開始服務或已完工的案件不倒退服務狀態，也不解鎖服務資料。
  - **開工前例**：某已成立但未開工的案件，有一筆 NT$2,000 訂金已核銷。經辦沖正後，該筆應收重開 NT$2,000，訂金列為未核銷並標記帳務異常；若案件仍為「訂單成立」且已有有效正式排班，開工日已到仍可依 §3.1 轉為「服務中」。
  - **開工後例**：另一筆已在服務中的案件也沖正訂金。案件列為帳務異常，但仍為「服務中」，不得因沖正退回未開工。

### 3.4 Order Terms Preview／Apply 與時段／下廚契約

- **Query vs Mutation 分離**：Query 僅組合唯讀 ViewModel（分開回傳 `domain_blockers` 與 `alerts`），不拒絕對「已存在客戶義務但尚無排班」之合法案號查詢。
- **Pre-assignment vs Formal Apply**：
  - Preview 輸出 before/after、排班重建形狀是否變動、`planned/actual end`、hours、樓層費、實際受影響未核銷帳務差額、`requires_formal_apply`、`fingerprint` 與版本（Terms 畫面計算每日時數時 `4h` 班不扣休息、`8.5h` 班如 `08:30～17:00` 扣 30 分鐘休息計 `service_hours_per_day = 8`）。
  - **普通保存（`requires_formal_apply=false`）**：不影響 Scheduling／confirmed dates／Finance／Payroll／lifecycle 時，僅更新 Orders Terms 與 version（無須 reason／idempotency key 或永久 receipt；結果未明由 Query 比對版本）。
  - **正式 Apply（`requires_formal_apply=true`）**：沿用正式變更的原因欄，且須附 idempotency key。開工後「解除鎖定並修改」仍走正式 Apply，但原因可留白，適用條件見下段。依實際影響委派 Client Finance／Payroll／Scheduling。僅金額／計薪時數／下廚等變更且排班形狀相同時，保留現行 generation 與 assignment identity，`scheduling_command_receipt_id = NULL`。已有確認日期或排班而改總天數時，同一 Apply 須附完整 `replacement_service_dates`，已有排班時亦須附逐段 `replacement_allocations.service_days`。
- **開工後的服務條件鎖定與單次解除**。一般「服務中」案件已有實際開始日與正式排班時，預設鎖定總服務天數、每日服務時數、每日時段及全案日期替換。Terms Query 以 `service_quantity_lock_reason` 回傳 `service_started`（一般服務中）、`service_started_replacement_blocked`（其他已開始分支維持原日期替換限制）或 null。一般服務中、無完工服務資料鎖且無有效取消的案件，具有既有 Terms 管理權限者可選「解除鎖定並修改」。Preview 與 Apply 均須帶 `allow_started_service_change=true`，變更原因選填，並以正式 Preview／確認／Apply 保存。此選擇限本次變更，存檔後恢復鎖定。約定開始日、下廚、樓層費及人員名單不納入此解鎖操作，完工資料鎖與其他權限及衝突檢查仍適用。
- **開工後全案影響**。畫面在解除與確認前顯示，新條件會套用到全案，包含已服務日期的有效排班及統計，並可能重算客戶應付與月嫂薪資。由承辦人先核對影響並選擇是否儲存。新班表須保留異動前的首個正式服務日，實際開始日依 [§3.5](#35-actual-start-previewapply) 保存。沿用 [Scheduling 世代](02_Assignments_Scheduling_Domain.md#2-核心不變量與資料模型ssot) 及既有 Finance／Payroll 差額規則，保留舊排班及收付紀錄。日期或時段改變時才依排班形狀重建。未提供解鎖、資料或檔期衝突、版本過期、帳務阻擋均不得留下部分寫入。
- **月曆分配**。解鎖後可開啟重新排班，改總天數時必須完成。直接在月曆選取新班表日期，保留原實際開工日。初始沿用現行正式日期，縮減天數時預先取原班表最早的對應天數，增加天數時由承辦人補選。畫面顯示首日、末日與已選天數，每個既有指派以一張月曆顯示負責日期，並預填仍在新班表中的現行分配。點選可將日期分配給該指派，包含把已分配的日期轉給另一既有指派。單一指派承接全部日期。解鎖替換須在每筆 `replacement_allocations` 帶入 `service_dates`，每個替代服務日恰分配一次、每段至少一日，筆數與該段服務天數一致。未啟用解鎖的既有按天數分配契約可繼續使用。解鎖後未選擇替換日期時，沿用各指派的現行正式服務日。
- **已結案漏填樓層費更正**：具完工服務資料鎖（`order_service_data_locks`）或符合 [規格 27 §6.3](27_歷史訂單生命週期與服務天數帳務正式規格.md#63-人工發起服務天數更正與已結案樓層費個案計價更正) 的已完成案件，可發起樓層費更正（`floor_fee_correction=true`；Query 回報 `floor_fee_correction_available`）。正式儲存後保留服務鎖、服務日期與原排班 generation。適用規格 27 的歷史案件，由 Orders 與 Client Finance 在同一交易把樓層費差額反映到客戶訂金應收；儲存後，承辦人可在客戶名冊查到更正後的正式訂金應收總額，原收款與核銷紀錄仍保留。一般訂單結案後的樓層費更正，由 Finance 與 Payroll 在同一交易承接各自差額。
- **歷史服務完成的原契約更正**。Terms Query 回報 `historical_terms_correction_available`。承辦人可直接編輯並儲存本案服務條件，沿用既有權限與 Preview／Apply。更正與帳務結果依[歷史服務完成後更正案件資料](27_歷史訂單生命週期與服務天數帳務正式規格.md#historical-completed-fact-correction)保存。
- **每日服務時間與下廚需求**：每日服務時段由開始時間、結束時間與是否跨日三欄共同表示。三欄可全空或全有；修改時段須一次填齊。新案進入等待鎖定（waiting lock）或訂金核銷前，三欄必須完整。每日服務時數可直接輸入，以 0.5 小時為單位且不得超過 24 小時。調整起訖時段只更新畫面的建議時數，承辦人可採用建議或保留輸入值，畫面同時顯示兩者。選取常用班次時明確填入時段與時數。HCM 與 BeClass 唯一配對後可經 typed command 補寫 `requires_cooking`（即使已有 `actual_start_date` 但無正式排班時亦同）；問卷模糊維持 `case_import_cooking_requirement_ambiguous` review 而不回滾 HCM 匯入。
  - 下廚料理需求可在服務資料鎖定或歷史服務完成後獨立補填與更正，沿用 Orders version 與正式 Terms Query／Preview／Apply；僅更新下廚欄位，不改服務日期、時數、費用、排班或帳務。Case Import 的未知值補正亦不受服務資料鎖阻擋，已知值異動仍走 Terms。
  - **正例**：承辦人設定當晚 21:00 到隔天 05:00 的班次，填 21:00、05:00 並明示跨日。訂單條件接受這組時段，班次於次日 05:00 結束。
  - **反例**：只填 21:00 和 05:00，未填是否跨日。系統拒絕這次時段變更，不自行推定為跨日。
- **已簽 PDF 歸檔與完約**。依 [簽約正式規格 §3.4](21_Contract_Signing_Commitment與正常驗收資料鏈正式規格.md#34-分開文件回收手工證明與本機測試跳過)，Orders 在歸檔交易登記 `contract_completed`，並依訂金核銷事實投影成立狀態。服務時段、承諾服務日與期款資格由各自 owner 判定。

<a id="order-early-finish"></a>

#### 服務中提前結束的處理路徑 ^order-early-finish

已有實際服務、其餘服務不再執行時，人員沿用本節「解除鎖定並修改」，一次確認實際保留的正整數服務天數及完整替代班表，保留異動前的首個正式服務日。實際開始日依 [§3.5](#35-actual-start-previewapply) 保存，由 Scheduling、Client Finance 與 Payroll 各自承接影響。不得只刪未來排班而保留不一致的訂單天數。儲存不建立取消事件，也不接受直接指定完成狀態；依 [過期完工補抓](#order-completion-catchup) 交由唯一完工入口評估，最終顯示「訂單完成」，不設「服務提前結束」狀態。完全沒有服務者依 [零服務取消](#order-zero-service-termination) 辦理。

### 3.5 Actual Start Preview／Apply

- 首次確認與更正皆須 Preview／Apply。正常案件開工與代班流程依 [Scheduling §3.3 SSTART-01～08](02_Assignments_Scheduling_Domain.md#service-start-and-substitution) 自動同步並保存群組結果日曆，不以 `planned_start` 或預設日替代缺漏的合意結果。同節的訂金條件自動首排明確採原案服務條件建立正式班表，由首個正式服務日保存 `actual_start_date`，不建立群組合意或人工確認事實。未到開工生命週期時，已有該日期及班次仍屬待服務，不提前啟用服務條件鎖定。
- **尚無有效正式 assignment（日期-only 路徑）**：一般情況僅更新 `actual_start_date` 與 `lifecycle_version`（Finance／Payroll／Scheduling 不存在時傳 `NULL`，不建空事件或假排班；此狀態不代表已開始服務）。已有合併／分裂結果而變更開始日，依 [Scheduling §3.4.2](02_Assignments_Scheduling_Domain.md#service-date-merge-split) 的取消結果及正常日期重排契約處理。 多段每日時數不同時，依原分段服務日序與總時數核對 reset；preview、apply 固定收據可選 nominal_daily_hours，總量與服務日期逐日吻合，不用今日政策重解舊收據。單一時數沿用舊欄位。若 Preview 後已有有效排班則回 typed conflict 關閉重取。
  - **正例**：案件尚無有效正式排班，其他檢查皆通過。承辦人輸入實際開始日，預覽後確認儲存；再查案件時可看到新日期，但不新增正式排班，也不因此把案件標為「服務中」。
  - **反例**：承辦人預覽日期後、確認儲存前，另一筆操作已建立有效正式排班。舊預覽不能套用，這次確認不會改寫實際開始日。承辦人須關閉舊預覽，重新讀取案件並預覽逐段排班。
- **已有有效正式 assignment**：須顯示逐段重建預覽，單一 Apply 同交易重建 assignments、正式服務日、`actual_end_date` 與 lifecycle，並由 Payroll adapter 一對一原值搬移 source assignment rate snapshot（source 缺漏回 integrity blocker）；過期日期與新確認日間不補造服務日；歷史重啟案依 [規格 27 §8](27_歷史訂單生命週期與服務天數帳務正式規格.md#8-重啟正常流程) 免除訂金／簽約前置直接進入服務中。
  - **正例**：案件已有 8 月 1 至 3 日的舊排班，尚未確認實際開始日。承辦人首次確認 8 月 8 日。若重算後逐段預覽列出 8 月 8、11、12 日，其他檢查通過並確認儲存後，正式服務日依預覽重建，實際結束日為 8 月 12 日。
  - **反例**：同一案件不能僅憑舊排班，把 8 月 1 至 7 日補成已服務。這些日期不列入本次預覽或重建的正式服務日。
- **正式服務首日**。案件的正式排班首次建立或異動成功時，Orders 在同一交易保存 `actual_start_date`，取全案目前生效的正式工作班次中最早的服務日期。等待訂金保留、緩衝、排休及已失效班次均排除。尚無有效正式工作班次時，沿用日期確認流程。
- **服務前換人後的開工安排**。依 [R-04](02A_媒合候選池與客戶決定及通勤規格.md#32-客戶推薦確認手動更正與服務前整案換人r-04) 同交易移除綁定原班表的現行正式日期及開工確認，保留案件原約定服務條件與已保存的履約證據。新一輪依正常流程確認日期與開工。
- **重排輸入與確認結果**。送交的新日期是排班試算起點。假日或排休使候選的首個正式服務日延後時，Preview 顯示實際將保存的首日。Preview 與 Apply 的檔期檢查及 Orders 生命週期使用該首日。Apply 核對同一候選後，保存正式班表與實際開始日，讀回與預覽一致。
- **調整重排預覽**。一般正式重排先顯示依原班表規則試算的各段日期。承辦人可在日曆選取或取消服務日，包含原預計排休日、國定假日及原候選結束日之後的日期。每段須維持原服務日數及人員順序，各日不得重複，最早日期不得早於試算起點。修改後重新 Preview 所選日期，Apply 須帶回同一組日期並核對預覽。照服員檔期、已核准請假／代班、資料鎖及版本檢查仍適用。
  - **正例**：逐段預覽已排滿，承辦人把最後一班移到下一個月的週六。重新預覽列出新結束日，確認後正式班表及結束日依預覽更新。
  - **反例**：承辦人少排一天、選了重複日期，或確認前新選日期出現撞班。系統拒絕確認，正式班表與日期均不變。

<a id="order-zero-service-termination"></a>

### 3.6 Cancellation 與 Controlled Reopen ^order-zero-service-termination

- **Cancellation（零服務終止）**：一般訂單沿用「取消訂單」入口與是否收取違約金的操作。未成立即取消與曾成立後未服務，由 §3.1 依正式事實區分；已有實際服務須引導至 [服務中提前結束](#order-early-finish)，不得以取消結果結束服務或產生額外狀態。
  - 取消預覽固定以臺北業務日為取消日。已開始服務的案件，先列出截至該日的排定服務日期及各日的月嫂，供承辦人依實際履約增減。若確認完全未履約，可將實際服務日確認為 `0` 天；取消日之後的日期不得列為已服務日。具權限的工會人員逐案輸入取消違約金（不收為 `0`，收取輸入正整數 NTD＋必填原因；一般取消原因選填）。
    - **正例**：案件已記錄開工但實際尚未服務，也未完成或鎖定。承辦人在取消預覽移除所有預填服務日，可取得 `0` 日的取消預覽，原排班不計入實際服務日。
    - **反例**：相同案件的取消預覽若填入臺北業務日的次日作為已服務日，系統拒絕該次預覽，不會產生可確認的取消結果。
    - **違約金正例**：具權限的工會人員開啟一筆可取消且有客戶帳務的案件，勾選「收取違約金」，輸入 500 元及收取原因。其他檢查通過時，預覽列出違約金 500 元，一般取消原因可留白。
    - **違約金反例**：同一案件已勾選收取並輸入 500 元，但只填一般取消原因，收取原因留白。系統提示填寫正整數金額及收取原因，不產生取消預覽。
  - Preview 只顯示試算，不保存取消事件，也不建立正式退款或補收義務。列示服務應付 `S`、違約金 `F`、淨實收 `R`及應退／應補收。最後應付依 Client Finance 以 `S + F` 計算。有 Client Finance 帳務影響時，每筆必填 `direction`（`refund_due | additional_charge_due | no_finance_change`）與 `direction_amount_ntd`，畫面不靠金額正負推定方向。結算依 [Client Finance §3.2](04_Client_Finance_Domain.md#client-cancellation-settlement)。
  - Apply 在單一 outer transaction 保存零服務取消結果與成立證據、解除等待鎖、更新有效服務與雙邊義務，最後由 §3.1 投影狀態。原已記錄開工但經確認完全未服務者，不能因原班表或開始日產生服務費、月嫂薪資或服務工時。退款與補收依 [Client Finance §3.2](04_Client_Finance_Domain.md#client-cancellation-settlement) 建立待處理義務，不表示已退款或已收款。通知沿既有 [LINE 訂單異動契約](20_LINE客服與月嫂自助服務正式規格.md#45-月嫂薪資明細查詢與訂單異動通知)。
- **Controlled Reopen**：管理端入口位於客戶名冊的「訂單取消」案件詳情上方。重開檢查只受理已取消、且尚未因該次取消發生正式退款、沖正或結算的案件。一旦已有這類正式帳務紀錄，舊案不得重開；若仍需安排服務，另建新案。備註選填（空白則系統稽核補記「系統記錄受控重開訂單」）；追加 reopen event、不刪取消歷史、不恢復舊排班／等待鎖／分期。重開後的候選詢問、重新推薦與資格核對遵循 [媒合開放資格](02A_媒合候選池與客戶決定及通勤規格.md#31-寄送案件資訊候選詢問與更新詢問期間)。
  - **可觀察結果**：具權限的工會人員預覽並確認已取消案件；該次取消未留下正式退款、沖正或結算，且其他重開檢查通過時，可重開，取消歷史仍可查，舊排班與等待鎖不恢復。若該次取消已正式退還客戶款項，重開預覽即拒絕，案件不會因這次操作重開。

### 3.7 Typed Endpoints、Errors、純函式 Modules 與 Writer Exit

- **API Endpoints**：`GET /orders/{case_no}`、`POST /orders/{case_no}/terms/{preview,apply}`、`POST .../actual-start/{preview,apply}`、`POST .../cancellation/{preview,apply}`、`POST .../reopen/{preview,apply}`。Apply 禁止接收前端傳入之 `status`、`actual_end`、`actual_hours` 或金額結果。
- **Stable Errors**：`order_not_found`、`invalid_order_terms`、`service_time_terms_incomplete`、`service_time_terms_invalid`、`service_data_locked`、`actual_start_reconfirmation_required`、`order_cancellation_after_full_service`、`order_reopen_financial_history_exists`、`order_version_conflict`、`stale_preview`、`idempotency_conflict`、`cross_domain_candidate_rejected`、`transaction_failed`。
- **純函式 Modules**：`TermsValidator`、`ServiceTimeTermsValidator`、`PlannedEndCalculator`、`ActualEndCalculator`、`CompletionInstant`、`LifecycleEvaluator`、`ServiceDataLockPredicate`、`TermsDiff`、`PreviewFingerprint`、`CancellationServiceDayValidator`、`FloorFeeProration`（`ROUND_HALF_UP`）、`LargestRemainderAllocator`、`ReopenEligibility`、`DepositSettlementIdentity`（無 DB／時間／UI 相依）。
- **Writer Exit**：僅 Orders Lifecycle Application／persistence 可寫 `orders.status`、`actual_start_date`、`actual_end_date`、服務時間三欄與 lifecycle version；`services/order_lifecycle_persistence.py` 僅受 Orders 呼叫，`client_payment_writer.py`、`caregiver_availability_lock_*`、`order_assignment_synchronization.py`、`db_service.py`、`import_client_hcm.py` 與 `line_review_service.py` 均不得直接推進或改寫 lifecycle。

## 4. 驗收標準

1. 涵蓋全生命週期狀態轉移、`service_time_terms` 三欄缺漏 fail closed、跨日 offset 拒絕猜測、訂金於開工前後沖正之差異行為、已鎖定案退款不解鎖，以及完工後 `floor_fee_correction` 與 `official-service-dates` 守恆。
   服務中以每日 4 小時、30 天的測試案件驗證預設鎖定、逐次解除、直接改為每日 8 小時、調整總天數與替代班表、確認保存與回讀。核對有效日期、工時、客戶應付、月嫂薪資及既有收付紀錄，並涵蓋未解鎖、無權限、已完工、檔期或版本衝突的拒絕。
   對照條款：生命週期見 §3.1；時段三欄、跨日偏移、服務中條件與樓層費更正見 §3.4；訂金沖正見 §3.3；完工鎖及正式服務日更正見 §2 與 §3.2。
2. 驗證 `AutoCompleteOrderService` 與 `leave-substitution` 搶鎖 CAS 衝突零部分寫入、取消與違約金全案結算及 `direction` enum 一致、代班不重開簽約與不影響原月嫂合法薪資。
   對照條款：完工與代班競爭見 §3.2；取消、違約金及帳務方向見 §3.6；代班的簽約與原月嫂薪資邊界見 [Scheduling §3.4](02_Assignments_Scheduling_Domain.md#leave-substitution) 與其下 §3.4.1。

| 驗收 ID | S：情境與前提 | T：使用者任務 | A：可重現操作 | R：可觀察結果 |
|---|---|---|---|---|
| ORDER-UNSERVED-01 | 一般訂單曾成立，實際服務為零，具取消處理權限。 | 終止服務並保留成立成果。 | 由既有取消入口確認零服務、選擇是否收違約金，Preview 後 Apply 並讀回。 | 顯示「成立後未服務」、有效服務量為零，成立證據可追溯；不建立服務費、月嫂服務薪資或工時。 |
| ORDER-UNSERVED-02 | 案件尚未成立，且實際未服務。 | 取消本案。 | 從取消入口完成 Preview／Apply。 | 顯示「訂單取消」，不產生曾成立事實。 |
| ORDER-EARLY-END-01 | 一般訂單服務中且已有實際服務，無完工鎖。 | 將未執行的後續服務終止。 | 解鎖服務條件，縮短天數並提供一致的完整班表，核對帳務後 Apply。 | Orders、有效班表與雙邊帳務原子更新；不建立取消事件或「服務提前結束」狀態，依正式完工入口轉為「訂單完成」。 |
| ORDER-EARLY-END-ORDERED-01 | 已開工解鎖的分段案，原合約服務日曾有合併／分裂。 | 提前結束並保留合法尚需服務的原財務日。 | 預覽只保留原完整來源日的合法前綴，任何被保留的來源日須承接全部片段，套用原定價段不變的縮短後天數。 | 前後端區分合約天數與實際班次數，重讀正式原收據，交易內保存實際各日月嫂/工時與新合約天數及可追溯來源。薪資/客戶/政府補助沿原日逐段、既有凍結或差額規則核對；切開原合併班次/缺來源/未開鎖不放行。 |
| ORDER-EARLY-END-02 | 已有實際服務，卻從取消入口嘗試結束案件。 | 選擇正確處理入口。 | 送出非零實際服務量的取消請求。 | 回傳可判讀的拒絕與 Terms 修改引導，不保存取消狀態或部分帳務。 |
| ORDER-CATCHUP-01 | 原班表尚有未來服務；昨日其實已是最後服務日，背景完工工作正常運行且無 blocker。 | 今日補登提前結束，接續完工及結算。 | 今日由 Terms 同步縮短天數與班表至昨日，執行一輪既有到期發現及完工處理，再讀回看板。 | 依昨日實際班次結束時刻辦理「訂單完成」與第 11 步，接續未完成的第 12／13 步；無須改成今日、重存或取消，未收付項目不假稱結清。 |
| ORDER-CATCHUP-02 | 回填後班次尚未結束、服務量不一致，或存在有效完工 blocker。 | 檢查能否完工。 | 查詢完工狀態並執行相同完工評估。 | 不提前完工；明示未到時間或阻擋原因，不建立完工事件或服務資料鎖。 |
| ORDER-COMPLETION-WAIT-SCHEDULE-01 | 案件已成立且待服務，尚無正式排班。 | 查閱自動完工狀態。 | 從案件頁查詢自動完工狀態。 | 查詢回 `200`，案件頁顯示等待正式排班，無完成時刻、不建立完工事件或服務資料鎖。 |
| ACTUAL-START-REPLAN-01 | 已有正式排班、人員有效，輸入 12/1 且當天排休。重算的正式首日為 12/2，無檔期衝突。 | 更正實際開始日並核對逐段排班。 | 預覽 12/1 的重排結果，確認後重新讀取本案日期與正式班表。 | Preview 顯示實際開始日為 12/2 且零寫入。Apply 同交易保存正式班表與 12/2，讀回一致，人員順序、服務日數及原費率快照沿既有契約。 |
| ACTUAL-START-SCHEDULE-01 | 案件符合正式首排或正式日期異動的條件，候選有生效工作班次。 | 保存班表並核對全案實際服務開始日。 | 分別提交首次排班、移動首個服務日的合法異動，以及服務日期相同的換人，再讀回訂單與全案班次。 | 每次成功後，實際開始日等於全案最早生效的正式工作班次日期。版本或檔期衝突時兩者均無部分寫入。 |
| ACTUAL-START-REPLAN-02 | 更正後的月嫂日期與其他案件的有效占用衝突。 | 確認更正是否可辦理。 | 送出 Preview，另驗證 Apply 提交前新增衝突的情境。 | 回傳可辨識的檔期衝突，無日期、排班或帳務部分寫入；畫面顯示拒絕原因。 |
| ACTUAL-START-REPLAN-03 | Preview 完成後 Orders 或 Scheduling owner version 已變更。 | 提交先前核對的更正。 | 使用原 Preview 與版本 Apply，再重新查詢。 | 回傳 typed version／stale conflict，保留最新 owner 事實並要求重新核對；不得以重試或 generic 500 掩蓋衝突。 |
