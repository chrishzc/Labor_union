# Module: staff-service-day-media

> **Status: Retired (2026-11-10)**
> 月嫂在 LINE 案件群組相簿分享寶寶日誌與餐食照片。舊 LIFF 上傳頁面與照片 API 已移除。主要應用與 LINE 應用對原照片 API 回應 HTTP 404。

## Parent
- domain: `external-integration`
- subsystem: `line`

## Responsibility
[RETIRED] 原由已驗證月嫂在 LIFF 選定班次與服務日後，上傳寶寶或餐食照片至受控檔案儲存。歷史照片檔案與日誌關聯保留，檔案關聯的資料庫契約見 [日誌模組](../../../../scheduling/subsystems/scheduling/modules/service-day-log.md)。

## Implementation
- removed entrypoints:
  - `/api/v1/line/staff-self-service/service-day-media` 與原日誌照片下載路徑。
  - 原 LIFF 頁面 `staff_baby_log.html`。
- removed transport: 原月嫂上傳使用的 LINE 媒體代理模組已移除。

## Verification
- test_root: `tests/domains/external-integration/subsystems/line/modules/staff-service-day-media/`
- integration: `tests/domains/external-integration/subsystems/line/integration/test_staff_service_day_media_api.py` (驗證舊入口未掛載)
- static: `tests/domains/external-integration/subsystems/line/modules/staff-service-day-media/contract/test_line_staff_calendar_contract.py`
- routing: `.arch-map/domains/external-integration/subsystems/line/index.md`

## Provenance
- retirement decision (2026-11-10) — `architecture_declared` — [LINE 客服與月嫂自助服務 §4.3](../../../../../requirements/20_LINE客服與月嫂自助服務正式規格.md#43-寶寶日誌與餐食照片移除規則)。
