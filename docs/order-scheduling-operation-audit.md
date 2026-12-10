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

## 掃描一．五個真實入口（固定版 `e4afe4ab21b51fee8996aa3000e7e4839b83a25c`）

| 入口 | 固定版結果 |
| --- | --- |
| 排班月曆 → 重試月曆查詢 | `SchedulingPage.tsx:2141–2150,2473–2483` 只標記目前範圍的失敗列再查；月檔期生產 client 使用 GET。未見寫入風險；斷線逐列復原待隔離瀏覽器重驗。 |
| 服務中換人 → 儲存交接日並更新排班與帳務 | 已追到可達入口：`ServiceStartSubstituteWorkbench.tsx:125–151,218–219` → `service_start.py:74–76` → `service_start_workflow.py:233–253` → `service_start_arrangement.py:105–152`。接任月嫂加入後，合法交接沿同交易呼叫共用請假工作流，接著仍無條件呼叫 `synchronize_client_charges`，它可走政府補助與客戶應收同步。既有 blocker/no-op 不是凍結判定；目前未實跑證明金額被覆寫。正式交接受既有已付權益/追回規則約束，後續不能只加總開關跳過合法調整。先確認 owner 邊界、同表收據以及各真實分支。 |
| 一般取消案 → 重開訂單 | `OrderControlledReopenPanel.tsx:38–86,106–126` 先預覽，套用後比對同案、指紋與正式狀態。已收據的觀察失敗走 GET，結果未明走原重試。未發現可確認新缺口；尚待操作相容及版本態實跑。 |
| 一般案件 → 預覽取消帳務 | 生產前端用嚴格解碼，後端以 dataclass 序列化 `scheduling`／`payroll`，Pydantic 層部分嵌套仍是 dict，契約確實只綁 apply 收據。四項候選欄位以合法可達性為門檻：一般實際服務非空會被 `cancellation_workflow.py:395–408` 導往改條款，普通零服務取消的排班依確認日重新產生（可能是空陣列），不能用硬塞半小時或已取消歷史案當作本輪實證。各欄位需從合法案件確認實際 wire 是否包含，未證明前不列確診。 |
| 一般案件 → 確認取消 | `OrderCancellationPanel.tsx:229–304,535–546` 使用原指紋及各版本、未明先讀原收據、已收到收據只讀，不見同指令生成新 key。現有契約只驗 apply 收據結構；凍結、部分款、同鍵及 reopening 隔離情境須分開驗。 |

範圍排除：前 UI 仍有 `StorageManagementPage` 源碼，但 `d02557d9` 已正式退役頁面、導航及荷載，舊 hash 回到待辦看板。其 409 大小寫問題不列待修；備份頁是另一入口。

## 追加驗收：取消預覽與正式指派提醒

取消預覽的四個候選漂移分開記：`covered_holiday_salary`、`double_pay_hours` 的 0.5 倍數、`service_hours_overrides`、`tiered.daily_subsidy_hours`。若正式狀態機不允許單一正常案例同時帶齊四個值，拆成各自合法的 API 回應案例；若某一值從所有合法入口均不可達，記證據並排除，不改資料庫偽造案例。確認合法序列化後，用具名 Pydantic 模型取代對應寬鬆欄位但保持 wire 語意，加入預覽契約、維持既有套用契約，測真回應進生產 strict decoder；不能只靠自動樣本證明業務可達。

`OrderAssignmentPlanPanel` 掛載的 `MatchingScheduleAndAssignmentActions` 在固定版本也只顯示排班結果文字，未提交指派。先追真正使用 mutation client 的操作入口；沒有可達入口就不向唯讀面板補假提醒。正式日期更正則已證實有可達寫入入口，驗預覽／完成顯示非空提醒與帳務不變。
