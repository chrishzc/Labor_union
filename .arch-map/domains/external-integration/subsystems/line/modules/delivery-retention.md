# Module: delivery-retention

## Parent
- domain: `external-integration`
- subsystem: `line`

## Responsibility
LINE 確認成功時移除 task 與 linked intent 的寄送正文及網址，保留精簡工作、防重送憑證及必要圖片來源。既有存量內容和嘗試明細依六個台灣日曆月到期整理。未完成、結果不明及租約中的工作不得清理。每筆 fresh lock、清理憑證、attempt 刪除與 linked intent/task 去內容化共用單一 outer UoW，零 LINE 發送。

## Implementation
- primary: `subsystems/line/delivery_retention.py`
- `infrastructure/mysql/line_delivery_task_repository.py` — bounded candidate、fresh task/attempt/intent facts、精確清理及列表排除到期標記；原 enqueue 仍按 payload fingerprint 防重送。
- `infrastructure/mysql/line_notification_repository.py`、`api/routes/line_notification_rules.py` — 已到期原來源或精確 replay 不再提供舊來源補送，保留新業務事件入口。
- `subsystems/line/ports.py` — typed retention repository boundary。
- `api/dependencies/line_worker_operation.py` — canonical additional worker 接線。
- `api/routes/line_tasks.py` — 到期 detail typed 410，不回傳已清除內容。

## Contracts
- `.arch-map/requirements/17A_LINE_Gateway_Inbox與通知投遞正式規格.md` §4.4、LINE-RET-01～05。
- attempt DELETE guard 的 fresh／preserve migration 歸 Global migration；保留原 registry-delete 邊界，新增精確 retention receipt 例外。

## Verification
- test_root: `tests/domains/external-integration/subsystems/line/modules/delivery-retention/contract/`
- Public detail 到期驗收沿 `delivery-task-presentation` 已宣告的公開 route 測試。

## Change triggers
Reconcile when cutoff semantics、retention receipt、fresh facts、payload marker、transaction or worker entry changes。
