# Module: notification-baseline-bootstrap

## Parent
- subsystem: `external-integration/line`

## Responsibility
歷史紀錄：Task96 M1–M4 baseline 曾在 development-only `lu_test_*` 產生合成來源事件，並投影到既有 LINE 通知 repository。該產生器已退役，不是現行執行入口。本頁只保存歷史來源與驗收，不承接現行通知 Query／Preview／Apply，也不擁有業務決策、指派、個人資料、應付或 provider 呼叫。

## 現行權責
- 原 Task96 合成來源產生器已移除；不恢復舊來源、不重播，也不發送。
- 通知規則與文案的 Query／Preview／Apply 由 [通知規則維護](notification-rules-presentation.md) 擁有。正式通知投影、投遞與保留規則依 [LINE Gateway 與通知投遞正式規格](../../../../../requirements/17A_LINE_Gateway_Inbox與通知投遞正式規格.md)，營運畫面的工作查詢及控制另見 [投遞工作呈現](delivery-task-presentation.md)。

## Verification
- 歷史驗收證據（非現行測試入口）：原 Task96 合成來源涵蓋 target／actor 限制、來源摘要、冪等來源識別及不呼叫 provider。
- 現行驗收：有效通知目錄仍排除已退役或異常範本；沿既有 LINE 通知目錄與投遞規則驗證，不重啟舊產生器。

2026-10-22：零候選固定通知從有效 rules／templates 與 fixture 移除，new candidate validation 拒絕恢復；historical grammar readback 仍可解析舊定義，專用刪除 writer 可取消其 intent／task，歷史不重寫。

退役整理時，有效 message templates 與 fresh bootstrap 移除三日排程與 14 個已確認殘留模板。原合成來源只保留不可變更的來源證據，不恢復現行通知。

2026-10-30：runtime.alert.review_required／complaint.ingress.hold_high_ticket 永遠 suppressed（line_admin_push_retired）；歷史規則補送拒絕，已建任務由既有 provider 前驗證回退役原因並取消。不重寫歷史來源或設定。
