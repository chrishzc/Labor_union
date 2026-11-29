# Subsystem: scheduling

## Parent
- domain: `scheduling`

## Responsibility
將 Scheduling、matching、leave/substitution facts 組成 typed Query／Preview／Apply，維持 fresh owner facts、lock order、idempotency 與 cross-domain coordination。

## Modules
- `service-start` — 月嫂協調結果、自動正式安排及工會例外代班；path: `modules/service-start.md`
- `staff-matching-preferences` — typed Staff 偏好定義／profile 維護與篩選；path: `modules/staff-matching-preferences.md`
- `attendance-schedule-precision` — 依服務方式、假日與人工調整精算逐日服務日期；path: `modules/attendance-schedule-precision.md`
- `matching-coordination` — 候選／決策／plan/package coordination; path: `modules/matching-coordination.md`
- `schedule-generation` — 版本化 assignment／buffer generation candidate 與未指派條款影響；path: `modules/schedule-generation.md`
- `staff-monthly-calendar` — 月嫂月份正式排班、占用與唯讀歷史指派投影；path: `modules/staff-monthly-calendar.md`
- `matching-schedule-confirmation` — current 日期版本的 recipient snapshot／LINE delivery intent／postback readback／正式排班 gate; path: `modules/matching-schedule-confirmation.md`
- `leave-substitution` — 請假／代班 Query／Preview／Apply 與 committed Staff Payables readback; path: `modules/leave-substitution.md`
- `service-before-replacement` — 正式服務前 successor/replacement workflow; path: `modules/service-before-replacement.md`
- `current-anomaly-facts` — retired anomaly validation／migration readback only；path: `modules/current-anomaly-facts.md`
- `current-service-projection` — effective assignment service-period status projection；path: `modules/current-service-projection.md`
- `assignment-schedule-query` — 正式指派排班與案件衝突快照；path: `modules/assignment-schedule-query.md`
- `waiting-deposit-lock` — waiting-deposit 檔期鎖的取得、釋放與訂單取消收斂；path: `modules/waiting-deposit-lock.md`
- `service-day-log` — [RETIRED] 月嫂在 LINE 案件群組相簿分享寶寶日誌與餐食照片。舊日誌 API 已移除，原路徑回應 HTTP 404。資料庫保留歷史紀錄。path: `modules/service-day-log.md`
- `staff-availability` — 月嫂長假、暫停接案與不可服務期間 Query／Preview／Apply；path: `modules/staff-availability.md`
- holiday-maintenance — 官方國定假日 CSV parser 與逐筆 Query／Preview／Apply；path: modules/holiday-maintenance.md

## Dependencies
- outbound: `orders` — order/case lifecycle boundary。
- outbound: `anomalies` — 只輸出 owner evidence/projection，不讓 anomaly status 取代 owner facts。

## Contracts
- `domains/scheduling/` — Scheduling domain rules
- `subsystems/scheduling/` — Scheduling workflows
- `.arch-map/requirements/00_Global_共同契約.md` — outer UoW／typed errors

## Verification routing
- default_boundary: Subsystem
- layout_status: `custom_current`
- layout_basis: SchedulingPage composes multiple Scheduling modules, so entry-cutover coverage uses the mirrored frontend subsystem integration root.
- test_root: `tests/domains/scheduling/subsystems/scheduling/`
- integration_root: `ui_react/src/tests/domains/scheduling/subsystems/scheduling/integration/`
- routing: `.arch-map/tests/domains/scheduling/subsystems/scheduling/index.md`.
