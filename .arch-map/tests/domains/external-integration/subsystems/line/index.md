subsystem: line
parent_domain: external-integration
architecture: ../../../../../domains/external-integration/subsystems/line/index.md
test_root: tests/domains/external-integration/subsystems/line/
integration_root: tests/domains/external-integration/subsystems/line/integration/
fixtures_root: tests/fixtures/
ui_integration_root: ui_react/src/tests/domains/external-integration/subsystems/line/integration/

# Routing notes
三張系統表格圖片、opaque link、immutable snapshot 與 provider metadata boundary 由 `modules/table-image-delivery.md` 定位。
訂金提醒與核銷通知的跨 Finance／LINE integration oracle 見 `modules/deposit-notifications.md`。
三方服務群組與管理端唯讀工作區由 `modules/order-group-coordination.md` 定位；舊綁定／邀請與 compatibility Query oracle 維持原位。
舊客服查詢的 410／零讀取、版本化切換結案及 React 舊分頁導流 由 `modules/customer-service-reminders.md` 對應的 source leaf 定位；backend test root 為 `tests/domains/external-integration/subsystems/line/modules/customer-service-reminders/`，UI 為本 integration root 的 `line_customer_service_reminders.test.tsx`。
The former `tests/line/` owner tree has moved under the canonical LINE subsystem root. Its existing `domain/`, `infrastructure/`, and `subsystems/` child names are retained as internal layout until later scoped semantic split; they no longer form a competing top-level test architecture. LINE/Scheduling boundary contracts for matching schedule confirmation and staff leave LIFF intake live under this subsystem integration root. Current additional owner-local integration coverage includes delivery-task action routes, safe configuration query/retirement guards, notification-rule mutation/query/replay routes, Rich Menu image-upload typed receipt contracts, and the typed LINE admin capabilities/health contract. The retired staff service-day photo upload, settings, and download routes are no longer mounted: `test_staff_service_day_media_api.py` verifies HTTP 404 in both the main and LINE apps.

Delivery-task query presentation is routed by `modules/delivery-task-presentation.md`. The canonical role-scoped identity Module tests are routed by `modules/line-identity-management.md`; mounted identity-maintenance and人工審核presentation oracles are routed separately by `modules/line-identity-maintenance-presentation.md` and `modules/line-identity-review-presentation.md`, notification-rule maintenance by `modules/notification-rules-presentation.md`, and LINE-006 owner readback／mutation recheck by `modules/notification-failure-current-fact.md`. The existing LINE Identity first-release path is a current Global schema/release baseline and now reflects the additive role-scoped successor; it is not a second Module test root. The Anomalies consumers are routed from `.arch-map/tests/domains/anomalies/subsystems/anomalies/index.md`.
Task96 合成來源產生器已退役；其歷史驗收證據見 [Task96 歷史 baseline](../../../../../domains/external-integration/subsystems/line/modules/notification-baseline-bootstrap.md)，非現行測試入口。有效通知目錄及投遞依既有 LINE 測試核對。
M2 feedback owner tests are routed by `modules/feedback.md`.
M3 committed matching-intent delivery projection tests are routed by `modules/matching-coordination-delivery.md`.
Rich Menu draft editing and publication preparation tests are routed by `modules/rich-menu-management.md`.
Canonical worker cycle、heartbeat 與 runtime health classification tests are routed by `modules/worker-runtime-monitoring.md`.
LINE 管理頁跨客服、選單、身分與通知的唯讀／零假 mutation 契約位於 UI integration root。

# Deferred / higher-boundary
- `tests/test_line_customer_service_first_release.py` remains at the release/relocation-sensitive boundary because it spans Customer Service, LINE, migration manifests, schema and static UI artifacts through repo-relative paths.
- Release/migration/schema, disposable-MySQL/E2E, Task97, legacy UI, and true cross-owner tests remain at their higher verification boundaries.

# Placement refresh — 2026-09-09
`tests/domains/external-integration/subsystems/line/test_line_postback_intent_registry.py` now lives in the canonical LINE subsystem root. It directly tests postback identity validation and command argument translation with the Scheduling writer replaced by a test double; it is not a cross-owner transaction oracle. The file was moved without content changes.

This bounded correction supersedes the earlier blanket flat-test audit claim; it does not assert that all remaining flat tests have been audited. Existing LINE/Scheduling, release and UI exceptions remain unchanged.

LIFF database configuration read/write/history/rollback tests are routed by `modules/liff-configuration.md`.
