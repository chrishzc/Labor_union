# Module: worker-runtime-monitoring

## Parent
- domain: `external-integration`
- subsystem: `line`

## Responsibility
協調 canonical LINE worker 的單次工作週期與等待迴圈，並將成功或失敗 heartbeat 投影為可辨識的 runtime health observation。週期失敗時先嘗試把錯誤類型寫入 heartbeat，再向呼叫方傳回原始錯誤；即使 heartbeat 無法寫入，也不以寫入錯誤取代原始錯誤。監控分開判斷 heartbeat 過期與最新週期失敗，不執行 provider effect 或改寫 delivery outcome。

## Implementation
- primary:
  - `subsystems/line/worker_runtime.py`
  - `subsystems/line/webhook_intake.py` — 驗簽、整批保存並保留當次即時回覆事件，按事件處理後交付其餘業務。
  - `infrastructure/mysql/line_webhook_inbox_repository.py` — Webhook 事件保存、租約、轉交背景與結果記錄。
  - `subsystems/line/webhook_event_consumer.py` — 逐事件業務提交與失敗隔離，原交易保留新 Reply 任務供 Webhook 提交後發送。
  - `subsystems/line/runtime_monitoring_application.py`
  - `subsystems/line/runtime_alert_application.py` — 將 heartbeat 與探測結果交由 API 程序內狀態保存，管理員告警退役後不產生 delivery intent／task。
  - `infrastructure/runtime/monitor_state.py` — 每個已知元件的最新觀測、兩次觀測防抖與最多 500 筆近期狀態變化。
- primary: `subsystems/line/runtime_status_query.py` — 給已驗證管理員 LIFF 的唯讀去敏摘要、既有 freshness 與未知狀態；不探測外部服務或寫入。
- persistence adapter: `infrastructure/mysql/runtime_monitor_repository.py` — 正式佇列與歷史恢復證據的唯讀查詢，告警對象維護沿用既有實作。
- Production media capacity observations read the configured shared NAS root; missing configuration is unknown, never a healthy local fallback. Development observations retain their existing MEDIA_STORAGE_ROOT.
- 狀態摘要讀 API 程序記憶體。佇列計數讀 MySQL 正式 delivery 資料並排除已退役管理員告警；不依賴個別偏好表，不吞掉必要資料表的權限／缺表錯誤。

## Contracts
- `subsystems/line/runtime_contracts.py::LineWorkerHeartbeat` — success／failure heartbeat typed fact。
- `.arch-map/requirements/20_LINE客服與月嫂自助服務正式規格.md` — canonical worker 與 committed delivery boundary。

## Verification
- test_root: `tests/domains/external-integration/subsystems/line/modules/worker-runtime-monitoring/`

## Change triggers
Reconcile when worker cycle／wait error handling、heartbeat freshness or failure meaning、runtime health threshold，或 focused test root 改變。
