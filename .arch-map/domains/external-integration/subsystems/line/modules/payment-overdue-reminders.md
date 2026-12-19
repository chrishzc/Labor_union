# Module: payment-overdue-reminders

## Parent
- domain: `external-integration`
- subsystem: `line`

## Responsibility
各期繳款提醒排程、自動補寄一次，以及無系統 LINE Push 的入帳待辦標記。第一期首次提醒由開工問候 worker 併入同一則群組文字；其後逾期自動補寄均發客戶私聊。沿用原通知成功時間、正式到期、指定時段及同一期回覆停止條件。逾期卡含案號、期別、金額、期限及付款 Postback，Send 與 provider 前重讀帳務及收件對象。
訂金、第一期、第二期排程與寄送均須雙方簽約完成；Finance 唯讀查詢核對 Orders 目前契約識別及同案相符 `contract_completed` 事件，不符資格的舊待寄提醒取消，原金額與期限保持。

入帳通知僅讀原已提交核銷標記，訂金、第一期、第二期三期入帳確認均已移除系統 Push 程式與後台範本編輯，改由工會人員在 LINE 官方帳號聊天後台使用預設訊息手動發送；同一 owner 衍生通知中心 `payment_receipt` 待辦與同案確認入口，人員點擊「已於官方帳號發送／標記已通知」後寫入 `line_command_receipts` 憑證與稽核並從待辦清單消除，任何殘留入帳推播工作在 provider 前取消，不新增帳務狀態。

手動帳務 LINE Push 入口（單案各期「繳款通知」`FinanceCaseNotice`、跨案件「逾期提醒」`PaymentOverdueReminderWorkbench`、契約「取消結算通知」`CancellationSettlementNotices`，以及行動端手動訂金提醒 `/deposit-payments/remind`）已退役，對應 API 回傳 `410 Gone` 且不再建立手動 Push 工作。

## Implementation
- `subsystems/line/payment_receipt_notifications.py` — typed receipt todos, authenticated manual acknowledgment and retired push provider guard.
- `infrastructure/mysql/payment_receipt_notification_repository.py` — marked settlement Query via Finance-owned deposit／first／second payment ports and existing ack/delivery history.
- `api/routes/line_payment_receipt_notifications.py` — readonly receipt Query and explicit human Acknowledge (mark notified); retired `/cancellation-notices/{case_no}` and `/send` return `410 Gone`.
- `ui_react/src/api/line_order_groups/payment_receipt_notification_client.ts`
- `ui_react/src/components/PaymentReceiptNoticeWorkbench.tsx`、`ui_react/src/components/PaymentReceiptNoticeWorkbench.css` — manual-acknowledge prompt and durable todo presentation, composed in FinancePage.
- `subsystems/line/payment_reminder_schedule.py` — existing MESSAGE_SCHEDULES.payment_reminders definition／Taipei time calculations.
- `subsystems/line/payment_reminder_notifications.py` — initial/private follow-up worker and provider gate; existing UoW/queue only.
- `infrastructure/mysql/payment_reminder_notification_repository.py` — committed task success/history and verified private inbox replies; no Finance writes.
- `api/routes/line_payment_reminder_settings.py` — authenticated readonly Query／CAS Save composed in existing overdue router.
- `api/dependencies/line_worker_operation.py` — canonical additional worker wiring.
- `ui_react/src/api/line_order_groups/payment_reminder_schedule_client.ts`
- `ui_react/src/pages/PaymentReminderSettingsPage.tsx`、`ui_react/src/pages/PaymentReminderSettingsPage.css` — 帳務通知排程入口，舊範本深連結轉至 LINE。
- `ui_react/src/components/PaymentReminderSchedulePanel.tsx`、`ui_react/src/components/PaymentReminderSchedulePanel.css` — live schedule settings and public display-only sample.
- `ui_react/src/components/FinanceWarningWorkspace.tsx` — 待處理警示及排程；舊 `view=reminder-content` 轉至 LINE 範本。
- `api/routes/line_payment_reminder_settings.py`（`/schedule`）與 `api/routes/line_payment_receipt_notifications.py`（`/receipts*`）由 `api/main.py` 掛載；自動提醒設定與入帳人工確認仍有效。舊手動入口不建立寄送工作。
- `api/main.py`
- `infrastructure/mysql/line_unit_of_work.py`
- `subsystems/line/ports.py`
- `subsystems/line/delivery_worker.py`
- `infrastructure/mysql/client_payment_reminder_query_repository.py` — bounded per-case canonical period/balance/contract Query used by scheduled reminder worker.

## Dependencies
- Finance: `client-finance/receipt-reconciliation` 的 typed `OverdueClientPayment`；LINE 不重算或改寫帳務。
- Delivery: 既有 committed task、audit、receipt／lease 與取消流程；來源快照放既有 correlation。取消通知 Preview fingerprint 涵蓋獨立更新的帳務、綁定、繳款資訊與文案，避免人工確認後寄出不同內容。
- Identity: 所有期別沿既有唯一客戶綁定查詢。Reply source 為已驗證 `line_inbox_events`，僅讀本人 user message／postback existence，不帶出 raw payload。
- Finance: `ClientPaymentReminderFacts` 由 receipt-reconciliation owner 提供目前款項／契約與正式開始日期投影；LINE 不重算期款或日期。
- Configuration: existing versioned MESSAGE_SCHEDULES／MESSAGE_TEMPLATES; no new table or kind.

## Contracts
- [LINE §6.2 繳款提醒與人工收據](../../../../../requirements/20_LINE客服與月嫂自助服務正式規格.md#62-繳款提醒與人工收據規範) — 繳款提醒排程（`LINE-PAY-05～07`）與自動補寄一次（`LINE-PAY-04`）使用 LINE 寄送工作；人工入帳通知的標記（`LINE-PAY-08`）不觸發推播。
- [Global Entry Point Governance §3.2](../../../../../requirements/19_Global_Entry_Point_Governance.md#32-已停用移除之端點與替代邊界) — 舊桌面手動逾期提醒 `POST /api/v1/line/payment-overdue-reminders/send` 及 `POST /api/v1/line/payment-overdue-reminders/cases/send` 已自路由與 OpenAPI 移除，回原生 `404 Not Found`，不建立寄送工作。行動端手動催繳（`POST /api/v1/line/mobile-admin/payment-overdue-reminders`、`POST .../send`、`POST /api/v1/line/mobile-admin/deposit-payments/remind`）與手動取消結算通知（`GET /api/v1/line/payment-overdue-reminders/cancellation-notices/{case_no}`、`POST .../{case_no}/send`）仍回傳 `410 Gone`。
- `.arch-map/requirements/04_Client_Finance_Domain.md` — 款項期別、正式到期日及餘額。

## Verification
- **排程與入帳待辦對照**：透過 `/api/v1/line/payment-overdue-reminders/schedule` 維護排程，並以 `/api/v1/line/payment-overdue-reminders/receipts` 查詢及標記結案；桌面手動逾期提醒不再掛載；保留的行動手動催繳與手動取消結算通知相容入口回 typed `410 Gone`（`manual_payment_notification_retired`），不建立 `line_delivery_tasks`。
- layout_status: `custom_current`
- test_root: `tests/domains/external-integration/subsystems/line/modules/payment-overdue-reminders/`
- `test_payment_overdue_reminders.py::test_case_batch_isolates_read_failures_and_never_queues_or_commits` — 合成案號的列級失敗隔離與無寄送／稽核／提交副作用。
- integration_root: `tests/domains/external-integration/subsystems/line/infrastructure/test_payment_overdue_reminders_mysql.py`
- integration_root: `tests/domains/external-integration/subsystems/line/infrastructure/test_payment_reminder_notifications_mysql.py` — opt-in isolated localhost schema clone, native locks/queue/receipt/private inbox and configuration CAS; synthetic provider only.
- ui_test_root: `ui_react/src/tests/domains/external-integration/subsystems/line/modules/payment-overdue-reminders/`
- layout_basis: 沿用 LINE 現有 module unit／React mirror 與 native MySQL cross-owner infrastructure 驗證邊界。

- integration_root: `tests/domains/external-integration/subsystems/line/infrastructure/test_payment_receipt_notifications_mysql.py` — isolated native manual-only receipt queue, concurrency, reversal／binding guards and no automatic send. — 既有案例核對指定案件與期別精確命中；期別不符或案件不存在時回傳空結果，不替用其他案件或期別。
