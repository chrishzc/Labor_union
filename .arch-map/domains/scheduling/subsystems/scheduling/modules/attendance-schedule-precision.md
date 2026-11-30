# Module: attendance-schedule-precision

## Parent
- domain: `scheduling`
- subsystem: `scheduling`

## Responsibility
依 Orders 提供的 canonical 服務方式、國定假日、個別排休與人工服務日，產生逐日出勤與完工日精算投影；固定單日週休必須保留休周六與休周日的差異。

## Implementation
- primary:
  - `subsystems/scheduling/attendance_schedule_query.py`
  - `infrastructure/mysql/mysql_adapter.py`
  - `subsystems/scheduling/eligibility_collision_query.py`
  - `infrastructure/mysql/scheduling_eligibility_collision_repository.py`
- entrypoints:
  - `api/routes/order_schedule_calculation.py`
  - `api/schemas/orders.py`
  - `api/routes/scheduling_eligibility_collision.py`
  - `api/schemas/scheduling_eligibility_collision.py`
  - `ui_react/src/api/scheduling/schedule_precision_client.ts`

## Dependencies
- inbound: `orders/orders` — 接收案件實際開始日、服務天數與 canonical 服務方式。
- outbound: Scheduling holiday facts — 讀取國定假日並套用明確的人工休假／服務日覆蓋。

## Contracts
- `POST /api/v1/orders/calculate-schedule` — bounded 出勤精算 request／response。
- `custom_rest_weekdays` 可由排班畫面人工選定，僅為當次零寫入試算；拒絕七日全休，未辨識原文不得推定排休規則。
- `.arch-map/requirements/02_Assignments_Scheduling_Domain.md` — Scheduling 服務日精算語意。

## Verification
- test_root: `tests/domains/scheduling/subsystems/scheduling/modules/attendance-schedule-precision/`
- test_root: `tests/test_scheduling_eligibility_collision.py` — 既有逐日 eligibility、撞班明細與 API 回應契約測試。
- layout_status: `custom_current`
- higher_boundary:
  - `tests/domains/scheduling/subsystems/scheduling/integration/test_service_end_date_calculation_correctness.py` — 既有案例核對明確指定休息星期時，優先於服務方式的預設休息星期。

## Provenance
- Scheduling owns attendance-date calculation — `architecture_declared` — current Scheduling formal spec。
- implementation、API schema、frontend client 與 cross-calculator oracle — `source_observed` — current repository。

## Change triggers
Reconcile when canonical 服務方式、固定週休、holiday／leave／manual-work precedence、precision API 或計算 adapter 改變。
