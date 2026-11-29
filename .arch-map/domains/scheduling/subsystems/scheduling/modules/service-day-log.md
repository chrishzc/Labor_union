# Module: service-day-log

> **Status: Retired / Historical Data (2026-11-10)**
> 月嫂在 LINE 案件群組相簿分享寶寶日誌與餐食照片。舊日誌 API 已從主要應用與 LINE 應用移除，原路徑回應 HTTP 404。資料庫保留歷史日誌與檔案關聯。

## Parent
- domain: `scheduling`
- subsystem: `scheduling`

## Responsibility
[RETIRED / HISTORICAL] 原日誌提交與受控照片登錄已退役。系統不以日誌或照片作為排班、完工、請款或付款前置條件。服務日 checkpoint 由既有 worker 處理。歷史日誌提醒的取消規則見 [日誌提醒模組](../../../../external-integration/subsystems/line/modules/service-day-reminder.md)。

## Implementation
- retained checkpoint processing:
  - `subsystems/scheduling/service_day_checkpoint_workflow.py`
  - `infrastructure/mysql/service_day_checkpoint_repository.py`
  - `infrastructure/mysql/service_day_checkpoint_worker.py`
- retained schema:
  - `db/schema_parts/204_scheduling_service_day_logs.sql`
  - `db/schema_parts/205_scheduling_service_day_checkpoints.sql`
  - `db/schema_parts/213_scheduling_service_day_attachment_kind.sql`
- removed entrypoint: `/api/v1/line/staff-self-service/service-day-logs`

## Verification
- test_root: `tests/domains/scheduling/subsystems/scheduling/modules/service-day-log/`
- historical attachment schema: `tests/domains/scheduling/subsystems/scheduling/integration/test_service_day_log_controlled_media.py`
- api test: `tests/domains/scheduling/subsystems/scheduling/modules/service-day-log/test_staff_service_day_log_api.py` (驗證舊入口未掛載)
- routing: `.arch-map/domains/scheduling/subsystems/scheduling/index.md`

## Provenance
- retirement decision (2026-11-10) — `architecture_declared` — [LINE 客服與月嫂自助服務 §4.3](../../../../../requirements/20_LINE客服與月嫂自助服務正式規格.md#43-寶寶日誌與餐食照片移除規則)。
