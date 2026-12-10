# 帳務、補助與薪資：掃描存證

固定 main `e4afe4ab21b51fee8996aa3000e7e4839b83a25c`。第 1 輪第 2 批，唯讀源碼核對，未重新執行瀏覽器、MySQL 或 CI；本分支不修改產品。

## 確認缺口：合法未付訂金人工放行後，提示去看自動排班

- 可達入口：待辦看板進行中案件 → 服務安排區 → 未付款人工放行。未付有正式訂金應收且符合資格時，正常 Preview／Apply 回傳並讀回放行成功。
- `ServiceArrangementDepositGate.tsx:44–49` 成功提示承辦「查看自動排班進度」。正式 `04_Client_Finance_Domain.md:70–74` 的成立、應收及自動首排是三項不同事實，只有人工放行不滿足自動首排；`02_Assignments_Scheduling_Domain.md:196` 也要求不寫入部分班表或帳務並回原因。以合法未付案驗證顯示「已人工放行、訂金仍待收」，出現可接續動作必須依本案資格；不可暗示自動首排已排隊，正常繳清／正式免收另作對照。
- 原元件測試只驗放行及 0 元已收、onCommitted，沒驗相鄰排班讀回與引導文案。另見待重現界線：收到 apply 收據後 GET 失敗時現有按鈕會以同一鍵再發 Apply；後端冪等避免相同命令重寫，不能說已重複寫帳。本案需要確認可直接只讀恢復，以及正式規格是否將此項列為必修。

## 五個實際操作入口

| 入口 | 本輪固定碼核對 |
| --- | --- |
| 未付款人工放行 | 單鍵觸發 preview 和 apply；以新資格、案件識別與 blocker 阻擋 apply。成功回讀的提示缺口已確認，見上。 |
| 收款低於所選應收 → 核銷實收，餘額續收 | `ClientReceiptReconciliationPanel.tsx:173–181,420–437` 重新預覽 partial 並比版本；顯示金額與剩餘期款，使用精確數字解碼。已找到 finance CI 的部分入款檢查，本輪未跑完整正常入款讀回。 |
| 永豐付款不足 → 預覽月嫂實付 | `StaffPayoutRemediationWorkbench.tsx:241–263,532` 送選擇，`staff_payout_repository.py:550–573` 對未拆分期的補助案有顯式低於應付路線並保留其他凍結守門；既有 Historical accounting 另指定實 MySQL underpayment 案。未把早期 #525 前的障礙重記。 |
| 台新跨月 → 選客戶補助退款預覽 | `FinanceCaseAccounting.tsx:390,614` 使用更正入口；`client_refund_reversal_repository.py:680–727` 維持收款人及備註驗證，接受合法人工指定跨月案，不是單用日期月份硬擋。Historical accounting 遠端原有跨月候選與人工配對案例，本輪未再跑。 |
| 確認核銷本次收款 | `ClientReceiptReconciliationPanel.tsx:187–200,475–495` 固定指紋與原操作 key，成功收據後刷新同案。反覆點擊及讀回失敗未實跑，暫未確認別的缺口。 |