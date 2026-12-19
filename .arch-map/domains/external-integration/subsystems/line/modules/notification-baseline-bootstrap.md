# Module: notification-baseline-bootstrap

## Parent
- subsystem: `external-integration/line`

## Responsibility
歷史紀錄：Task96 M1–M4 baseline 曾在 development-only `lu_test_*` 產生合成來源事件，並投影到既有 LINE 通知 repository。該產生器已退役，不是現行執行入口。現行通知目錄、規則與正式通知投影仍由下列 LINE owner 元件維護；本歷史紀錄不擁有業務決策、指派、個人資料、應付或 provider 呼叫。

## Implementation
- 原 Task96 synthetic fixture producer 已移除；不恢復舊來源或發送。下列現行通知規則與版型仍由各自 owner 維護。
- `subsystems/line/notification_policy.py` — 純規則評估與已退役管理員通知事件白名單；不執行 provider effect。
- `domains/line/notification_rules.py`
- `infrastructure/mysql/line_notification_repository.py`
- `subsystems/line/configuration_application.py`
- `api/schemas/line_notification_rules.py`
- `api/schemas/line_config.py` — shared management template projection preserves current formal template IDs and bounded notification categories／usages; does not rename owner identities.
- `config/notification_rules.json`
- `config/message_templates.json`

## Consumers
- existing LINE notification Query / Preview / Apply routes and typed views

## Verification
- 歷史驗收證據（非現行測試入口）：原 Task96 合成來源涵蓋 target／actor 限制、來源摘要、冪等來源識別及不呼叫 provider。
- 現行驗收：有效通知目錄仍排除已退役或異常範本；沿既有 LINE 通知目錄與投遞規則驗證，不重啟舊產生器。

2026-10-22：零候選固定通知從有效 rules／templates 與 fixture 移除，new candidate validation 拒絕恢復；historical grammar readback 仍可解析舊定義，專用刪除 writer 可取消其 intent／task，歷史不重寫。

目前 message templates 與 fresh bootstrap 僅保留有效內容；三日排程與 14 個已確認殘留模板移除。歷史 synthetic source producer 只保留 immutable provenance，不恢復現行通知。

2026-10-30：runtime.alert.review_required／complaint.ingress.hold_high_ticket 永遠 suppressed（line_admin_push_retired）；歷史規則補送拒絕，已建任務由既有 provider 前驗證回退役原因並取消。不重寫歷史來源或設定。
