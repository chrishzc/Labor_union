# 訂單與排班核心操作：掃描證據

基線：`e4afe4ab21b51fee8996aa3000e7e4839b83a25c`。本輪監看及存證中，不在掃描階段實作；下列不是全專案掃描完畢。

## 已確認：完工排班更正未顯示帳務凍結提醒

- 可達入口：待辦看板 → 完工案 → 設定服務日期 → 儲存更正。 `OrderServiceDatesPanel.tsx:107–108` 掛載正式日期更正。後端預覽／收據已有 `accounting_freeze_reminder`，生產 decoder 亦接收；`OrderOfficialDateCorrectionPanel.tsx:127–172` 自動套用、讀回新班表後只顯示通用成功文案。
- 漏測：#534 真實 HTTP exchange 只驗此入口的 client 解碼與回讀，沒有渲染真實面板，官方服務日期 fixture 未驗證非空提醒。另一個服務歸屬面板的提示測試不能算本入口覆蓋。
- 修復候選保存於 [#535 固定提交](https://github.com/chrishzc/Labor_union/commit/265170d46761fec049fb8c63dea7c411256486f0)，掃描階段不整合；正式修復時補真實凍結案，確認成功讀回後提醒可見、帳務不動，未凍結不顯示、讀回失敗不誤報且只重讀。

## 待定位：正式指派提醒的實際操作入口

`OrderAssignmentPlanPanel` 是唯讀 GET，不應硬塞 mutation 提示。直接 preview API 有提醒，apply 是 202，不能當收到正式收據；須先證明哪個可達寫入入口需要提示，再沿真實 job 及讀回驗。現在不宣稱為已證實 UI bug。

## 已確認：請假／代班凍結與收據契約不一致

詳見 [請假代班凍結與收據回歸](./leave-substitution-accounting-freeze-regression.md)。
