# 請假／代班：凍結帳務與排班收據

基線：`e4afe4ab21b51fee8996aa3000e7e4839b83a25c`（含 #534）。本草稿先保存源碼查核與回歸設計，未修產品、未變更 DB，尚未以真實 MySQL 重現。

## 入口和根因

- 在有效正式班表上辦理請假、代班或交接，案件已有正式收付或人工控制。入口應按適用正式帳務規格，分清哪些資料可寫、哪些已凍結。
- `leave_substitution_repository.py:361` 走共用 facts 建構，但沒有正式指派額外載入凍結的步驟。`leave_substitution_workflow.py:424–428` 仍呼叫兩側寫入；`leave_substitution_impact_ports.py:49–90` 未處理凍結 finance payload 或缺少 payroll payload。
- 正式交接不是一般代班：`leave_substitution_workflow.py:389–393` 另組交接帳務；須先查已付權益／追回契約。只打開凍結旗標，可能在交接預覽解讀空 payroll payload 就失敗。不能把所有交接款直接跳過。
- `leave_substitution_repository.py:839–847` 以結果減一推算 expected；`scheduling_leave_substitution_receipts.chk_scheduling_leave_receipt_versions` 強制四個版本都加一。舊序列化在正版本可能錯記 expected 並仍通過 CHECK，零版本可能算出負數；改成寫真實 expected 後，舊 CHECK 會拒絕合法的不變版本。沒有生產帳務已變更的證據。

## 驗收門檻

隔離 MySQL：同一正式案件走實際 preview／apply，排班與訂單前進；已凍結客戶與月嫂帳務、實收實付與原憑證不變。收據記真實前後版本，同鍵精確重播不重複寫入；另有零版本、未凍結既有行為及正式交接分支。要求不一致時整筆回滾。若需要更正 DB 約束，沿原收據表與保資料 release 方案單獨審查；不得偽造 expected／改成雙軌收據。#534 的指派收據 migration 不涵蓋此表。

CI 已有一般請假後舊完工失效並重新計算的案例；#534 的真實 HTTP 回放未涵蓋這個入口。補「凍結案實際套用＋同案讀回」的舊紅新綠驗收。靜態證據與實跑分開回報；禁止使用正式資料。

### 指定驗收補充

保留 `scheduling_leave_substitution_receipts` 為唯一收據來源，不改用其他表或 JSON 雙軌。沿 #534 的做法，保資料 migration 候選只改本表 CHECK：訂單及排班均須 +1；客戶與薪資版本分別允許不變或 +1。同步 schema parts、fresh schema、preserve-data release；既有正常收據可讀且可重播，不搬資料。實際 expected 從經驗證的命令／交易快照帶入，不從結果倒推。不要直接複製 guard：正式指派的 finance 分支測 `FrozenClientFinanceAssignmentPayload`，payroll 分支只測 `None`，請假也應依各自的 payload 合約判斷。

凍結的合法已收付案例須以隔離 MySQL 執行預覽、套用、同 Idempotency-Key 重播；讀回新班表、客戶及薪資版本與金額、帳本、收據筆數與實際前後版本。另驗未凍結行為、各側不變組合，以及無效版本增量拒絕。若新增凍結提醒，真實 exchange 餵生產 decoder 與實際面板；OpenAPI/Zod 守住字段，不能只驗解碼通過。

`MySqlServiceStartArrangement.apply` 的末段客戶應收同步納入同一張 PR；凍結時不得覆寫 `client_obligations`／`payment_terms`，但須保留正式交接自身的已付權益／追回規則。隔離測試分別核對合法交接與實際走到該同步分支的延後；已有正式指派、不走交接／請假時會委派 ActualStart 並提前 return，不能用該分支冒充末段 guard 的覆蓋。另驗未凍結合法同步仍執行。尚未跑 MySQL 或修改 schema。
