# Module: delivery-task-presentation

## Parent
- domain: `external-integration`
- subsystem: `line`

## Responsibility
在原業務畫面及桌面通知事項呈現 LINE 寄送異常，依確切來源、原案件或單筆工作讀取目前狀態。一般畫面不得顯示 raw provider detail。投遞、收據、重送與可補送資格沿既有 LINE owner。

## Implementation
- primary: `ui_react/src/components/LineDeliveryTaskActions.tsx`、`ui_react/src/components/LineNotificationFailureActions.tsx` — 單筆核對、適用的重送或補送、原權限單筆停送與工作階段的同鍵接續。
- `ui_react/src/pages/NotificationTasksPreviewPage.tsx` — 桌面待處理異常與舊寄送連結的承接入口。批次結清與獨立寄送清單退役。
- `api/routes/notification_tasks.py` — 桌面目錄及原作業的有界異常查詢。可確定的原作業由後端投影；不可定位者沿單筆原目標核對。
- transport: `api/routes/line_tasks.py` — 現行訂金、各期逾期、日誌、資訊問答與服務日期／代班來源映射到既有公開分類；list／detail 不回傳 raw recipient、payload 或 provider error。未知來源仍 fail closed。
- public detail schema: `api/schemas/line_tasks.py`、`ui_react/src/api/line_delivery/line_delivery_query_schemas.ts`。既有簽署提醒、契約下載及已退役入帳確認推播（`manual_client_payment_receipt`、`client_deposit_settled`、`client_second_payment_settled`）沿原類別讀取投遞歷史，detail 回傳 `retry_allowed=false`，畫面不提供重試。
- control dependency: `subsystems/line/delivery_admin_application.py` — 驗權後執行任務控制，拒絕已退役的簽署提醒、契約下載與入帳確認通知重試與立即執行。

- client: `ui_react/src/api/line_delivery/line_delivery_query_client.ts` — category 審核／款項／客服篩選在伺服器分頁前套用，總數同一集合。
- 開工文字問候 `order_service_start_greeting` 歸 order 分類。舊開工、完工問卷及第二期群組寄送紀錄沿用 order 或 finance 分類供查閱。

## Contracts
- 已到期整理的 task 不列清單或總數；舊 detail typed 410，六個月及例外依 `delivery-retention` owner。
- `.arch-map/requirements/20_LINE客服與月嫂自助服務正式規格.md` — LINE delivery與provider邊界。
- `.arch-map/requirements/12_Global_效能與UX體感架構.md` — 一般畫面資訊層級與closed error boundary。

## Verification
- layout_status: `custom_current`
- integration_root: `ui_react/src/tests/domains/external-integration/subsystems/line/integration/line_delivery_operations_workbench.test.tsx` — 舊連結、單筆重送、同鍵接續及等待／未知狀態。
- routing: `.arch-map/tests/domains/external-integration/subsystems/line/modules/delivery-task-presentation.md`
- integration_root: `tests/test_line_delivery_public_query_route.py`

## Change triggers
Reconcile when delivery-task presentation、pagination/filter/stale suppression、closed error或focused test location changes。
