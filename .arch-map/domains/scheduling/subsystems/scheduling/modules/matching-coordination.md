# Module: matching-coordination

## Parent
- domain: `scheduling`
- subsystem: `scheduling`

## Responsibility
維護 Scheduling-owned matching coordination 的 candidate/decision/plan/package lineage 與 typed Query／Preview／Apply contract，向 API 暴露可驗證的 current coordination state；React workbench 目前僅保留 isolated-tested、尚未接入 App route 的 transport/presentation。

## Implementation
- manual commute: `subsystems/scheduling/commute_query.py` — 單次人工觸發、Google 計費月、metadata-only 用量與人工全帳戶核對；既有 `background_jobs` 承接 committed inline claim，零新 schema、零自動 provider retry。
- adapters: `infrastructure/http/google_routes.py`、`infrastructure/mysql/commute_query_repository.py` — 固定官方 TWO_WHEELER／TRAFFIC_AWARE_OPTIMAL transport（查詢當下路況）、Staff/Client 地址唯讀來源、用量 metadata；不保存地址或 Google 距離。
- entrypoint: `api/routes/commute.py` — admin-only single caregiver POST、usage GET、manual billing reconciliation POST、case-scoped `GET /orders/{case_no}/commute-history`（最新 50 筆 metadata-only 紀錄）；由 `api/main.py` 組裝。
- presentation: `ui_react/src/api/scheduling/commute_client.ts`、`ui_react/src/components/CaregiverCommute.tsx`、`ui_react/src/components/CaregiverCommute.css` — 既有新增候選／候選卡片／分段已選月嫂內的逐位按鈕，通勤時間與距離直接在指定月嫂卡片呈現；同一分頁以案件＋月嫂共用結果與 pending 狀態，關閉／切換案件不重查，重新整理或登入狀態變更清除。共享用量只在新增候選抽屜顯示，不掛載 50 筆歷史清單，無整批／自動查詢。
- `api/routes/candidate_contact_pool.py`
- `api/candidate_matching_errors.py` — 候選資格與日期、人選拒絕的 typed HTTP 轉換；共用錯誤信封沿既有 Global 契約，不承接業務判定。
- `api/schemas/candidate_contact_pool.py`
- primary:
  - `ui_react/src/components/CandidateInquiryDialog.tsx` — 候選新增與共用資訊的 native modal；保留焦點與操作期間保護。接案意願改在月嫂卡片內展開填寫。
  - `ui_react/src/components/OrderCandidateInformationPanel.tsx` — case-only 共用文件預覽與逐人整包寄送確認，三張資料圖及共用回覆卡；Orders 日期未保存時禁止整包寄送。
  - `ui_react/src/components/CandidatePlannedServiceDates.tsx` — 尋找月嫂工作區先設定共用每週服務說明，沿既有 Orders 日期 writer 保存後才可選收件人。試算零寫入。
  - `ui_react/src/components/OrderCandidateContactStatusPanel.tsx`、`ui_react/src/components/OrderCandidateInformationPanel.tsx` — 工作台先提供案件唯讀共用預覽，候選卡片（含工作台與客戶名冊接任流程）一律只保留單一「寄送通知」按鈕，直接以最新已儲存資料建立投遞任務與回讀，跨狀態皆可點擊。
  - `db/schema_parts/232_candidate_weekly_information.sql` — fresh supplemental `info_3_sent` 事件，不重新啟動資訊-1／2 的意願期限與全池完成 gate。
  - `db/schema_parts/1051_candidate_weekly_information.sql` — byte-equivalent preserve-only enum widening；保留歷史事件與 ordinal。
  - `domains/scheduling/matching_coordination.py`
  - `domains/scheduling/staff_matching_preferences.py` — 區域／週間服務的純提示比對，回傳 matched／not_matched／pending 與月嫂原登錄值；不讀或同步數字偏好副本。
  - `subsystems/scheduling/matching_coordination_contracts.py`
  - `subsystems/scheduling/matching_notification_contracts.py` — formal matching contact、customer confirmation preview 與 durable notification typed contracts。
  - `subsystems/scheduling/matching_notification_application.py` — 正式月嫂 LINE 意願在客戶尚未決定時允許雙向更正；接受後可通知不承接以產生換人待辦。月嫂互動在原期限內可重用（含舊 consumed），客戶協助不消耗接受資格，舊 consumed 且 current contact_requested 的卡片仍可接受；7 天僅作實際送達後的內部提醒。移除推薦群組通知；逐次鎖定 current plan、核對本人並追加原版本 writer 的事件。
  - `subsystems/scheduling/matching_plan_workflow.py`
    - 單一已願意初步候選的推薦建立借用 inquiry availability 檢查原詢問期間，預計說明日期不成為阻擋；多月嫂正式分段與後續真正排班仍沿既有正式日期檢查。
  - `subsystems/scheduling/matching_communication_workflow.py` — 正式媒合方案的 LINE 意願、暫停、恢復與取消溝通事件。
  - `subsystems/scheduling/segmented_availability_query.py`
  - `subsystems/scheduling/matching_recommendation_application.py` — 以有效班次及需求時段協調候選檔期判定。
  - `subsystems/scheduling/segmented_availability.py` — 純分段 availability；以需求班次對應的日期投影 actual conflict、待確認與 buffer，分時比較由 query 使用 Scheduling 的占用規則。
  - `subsystems/scheduling/candidate_contact_pool_workflow.py` — 初步候選加入及聯絡 fresh-read 預計期間 availability；整包寄送使用 current Orders 起訖日，期間變動時借用既有 contact period／fingerprint 更新及前後事件，保留歷史。UI 卡片的單一「寄送通知」按鈕一律從指定月嫂卡片直接以最新已儲存資料建立新任務，沿用既有日期或呈現缺值，不依賴預覽展開或上一筆投遞狀態。每週 Preview 核對約定天數並顯示 actual／buffer 提醒。
  - `subsystems/scheduling/matching_line_cards.py` — 候選資訊與正式媒合的 pure Flex renderer。
  - `subsystems/scheduling/proposed_weekly_service_projection.py` — 候選與 proposed formal plan 的 Monday–Sunday 工作日投影；current confirmed service dates 優先於偏好週休，不讀 effective schedule。
  - `ui_react/src/components/OrderInformationSheets.tsx` — 前段每週說明嵌入 Orders-owned 預計日期保存介面；週休選項即時試算但不保存，寄送讀 current 事前服務日期。
  - `ui_react/src/api/scheduling/candidate_contact_pool_client.ts` — weekly GET 讀保存日期；同一路徑 POST Preview 接受當次日期，經 Orders Preview 驗證後零寫入投影每週時數。
  - `api/routes/matches.py` — 正式推薦包納入各月嫂的授權個人網頁連結、三張獨立 LINE 圖片及確認卡，使用單次 Push。客戶履歷下載入口回 410。
  - `subsystems/line/candidate_contact_postback_application.py` — 將兩種候選意願交給 recipient-bound owner adapter，在原 UoW 提交意願與固定回覆紀錄後，由 Webhook 立即 Reply。按 webhook identity 冪等，失敗不補 Push。
  - `subsystems/scheduling/matching_notification_application.py`、`subsystems/line/matching_postback_application.py` — 客戶接受推薦依 `line-event:{event_id}` 先確認收件，背景從 Inbox 處理決策；舊卡片 `contact_requested` 只在 Webhook Reply 提供 LINE 官方帳號聯絡指引。新版寄送停用前包互動。
  - `subsystems/line/candidate_contact_coordination_worker.py` — 取消尚未送出的退役協調、群組與重新詢問工作，並提供 24 小時未回覆的唯讀提醒；R-04 資格沿用既有 case gate。
  - `subsystems/scheduling/historical_pending_deposit_matching.py` — Historical Adoption 可用的 typed proposed-plan writer port。
- `subsystems/scheduling/matching_coordination_workflow.py` — 舊 Preview／ApplyZeroCandidateAlternative 回 typed retired error，不再產生固定協調通知；一般零候選確認／歷史查詢保留。
- `subsystems/scheduling/matching_notification_application.py` (zero-pool client decision response owner)
- `domains/scheduling/matching_communication.py` — 純媒合意願、客戶決策與送達規則；受信任人工通知允許追加意願更正，LINE 回覆維持原一致性 gate。
  - `subsystems/scheduling/matching_coordination_application.py` — P3 typed leave/date handoffs
  - `infrastructure/mysql/matching_coordination_repository.py`
  - `infrastructure/mysql/matching_coordination_facts_adapter.py`
  - `infrastructure/mysql/historical_pending_deposit_matching_repository.py` — 借用 caller transaction 寫入可由 active Matching Query 讀取的正式 plan／segment roots。
  - `infrastructure/mysql/segmented_availability_repository.py` — fresh-read Client-owned 地區／`clients.service_type`、Staff-owned `staff_regions`／`staff_weekly_rest`，供兩項提示；不再查詢料理、時數或數字偏好，保留原 facts 與正式檔期資格。
  - `infrastructure/mysql/candidate_contact_pool_line_reply_repository.py` — 以已送出資訊事件和 staff LINE identity 重新驗證回覆後，追加意願事件；24 小時只作內部提醒，本人仍可用新事件更正意願，current projection 採每位候選最新回覆，本人或其他候選已願意不阻擋回覆；仍由人員決定推薦人選。詢問期間變更後原卡失效。
  - `infrastructure/mysql/matching_notification_repository.py` — 客戶確認包的推薦月嫂、訂單資訊與每週服務說明投影。另提供客戶互動紀錄，以及由目前方案、最新決定、實際送達與雙方簽回衍生的客戶聯絡、簽約及 7 天提醒待辦。
    - 同案 active 候選的詢問期間涵蓋區段時，原 willing／unwilling 供無正式回覆區段唯讀使用；已有正式回覆優先，不新增同意或送達事件。
  - `infrastructure/mysql/matching_recommendation_repository.py` — 候選月嫂與占用日期的 read adapter；LINE 收件人只採 canonical bound staff identity。
- entrypoints:
  - `api/routes/caregiver_segment_availability.py` — 候選詢問 `/candidate-contact-pool/availability/search` 與正式分段查詢分離；詢問只接受單人查詢。
  - `api/routes/line_candidate_contact.py` — 退役表單的舊連結回 410 並提示直接聯絡工會。
  - `api/routes/line_mobile_admin.py`、`line/static/mobile_admin.html` — 工會媒合人工跟進清單、通知狀態及正式排班工具入口；初次搜尋零候選不列為通知待辦。
  - `ui_react/src/api/scheduling/matching_candidate_workflow_client.ts`、`ui_react/src/components/OrderCandidateQueryPanel.tsx` — 待辦工作台初步候選查詢走預計期間入口；多月嫂正式查詢仍走原入口。
  - `ui_react/src/components/CandidateAvailabilityNotice.tsx` — 新增候選與詢問意願卡共用預計期間的逐位檔期提醒。詢問卡透過既有候選查詢讀取原因及日期。
  - `ui_react/src/components/OrderCandidateContactStatusPanel.tsx`、`ui_react/src/components/OrderFormalRecommendationPanel.tsx` — 客戶名冊接任續辦重用既有操作；可回報草稿／pending command 給外層關閉保護。候選保存與意願異動後正式推薦刷新 current 候選，推薦不等於正式指派。
  - `ui_react/src/components/StaffWebProfilePreview.tsx` — 正式推薦透過 `caregiver_web_profiles.admin_preview_url` 查看已發布的姓名與圖片，沿用三份案件資訊；不再讀取履歷 PDF 圖片欄位。
  - `ui_react/src/components/OrderRecommendationReplacementPanel.tsx` — 推薦頁統一換人入口；無正式指派借用原 Release／Cancel／Create writer，每步原鍵與回條保留；已有指派重用 RPRE，已服務轉介代班。單一換人原因，不捏造 evidence。
  - `api/routes/matching_coordination.py`
  - `api/schemas/matching_coordination.py`
  - `ui_react/src/api/matching_coordination/matching_coordination_client.ts` — isolated-tested transport client; no current App route consumer.
  - `ui_react/src/components/MatchingCoordinationWorkbench.tsx` — isolated-tested workbench; no current App route consumer.
  - `api/routes/matches.py`、`api/schemas/matches.py` — 客戶確認資訊預覽回傳訂單資訊分組欄位、每週服務說明與個人網頁的推薦對象。正式媒合方案建立後可回查原收據。
  - `ui_react/src/api/scheduling/matching_plan_communication_client.ts`、`ui_react/src/api/scheduling/order_information_sections_schema.ts` — 正式媒合 transport 與兩種預覽共用欄位驗證。
  - `db/schema_parts/1032_matching_holiday_work_agreements.sql` — 已退休 agreement 的保留資料 schema；不再有 current writer 或精算 readback consumer。
  - `db/schema_parts/222_matching_plan_create_receipts.sql` — fresh-bootstrap immutable receipt root for formal matching-plan create commands; preserve upgrade uses byte-equivalent migration-only part `1039`.
  - `db/schema_parts/1039_matching_plan_create_receipts.sql` — preserve-only byte-equivalent bridge for the same receipt root; it is not a second writer or a fresh-bootstrap table.

## Dependencies
- outbound: `scheduling/staff-availability` — 初步候選與多月嫂可選資料訂閱暫停／取消／恢復成功通知；受保護的操作完成後重查，保留多月嫂分段日期草稿。
- outbound: `staff/staff-roster-profile` — 候選 availability、候選池與正式推薦 contact-state Query 借用 current `staff.union_no`，透過 nullable `staff_union_no` typed projection 呈現；既有推薦從原 contact-state 取得編號，不額外重查候選池。React 人選清單與推薦選單共用公會編號自然排序及「編號 姓名」標籤，不改 mutation、意願或外部寄送內容。
- 候選查詢可沿既有加入 writer 明示更新 active 人選的過期詢問期間；追加 pending 及前後日期事件，保留歷史並重新取得意願，不發送 LINE。

- outbound: `scheduling/waiting-deposit-lock` — 人工或 LINE 的正式客戶接受回覆，在原 UoW 借用 canonical 自動保留；先取得人員占用 mutex，current 日期齊備才保存唯一等待訂金鎖，衝突與配對回覆一同 rollback。
- outbound: `scheduling/service-before-replacement` — 已提交 R-04 收據綁定 current 零指派 generation 時，訂單成立案件可由原候選及客戶確認 writer 續辦；不回寫 Orders lifecycle，不復用舊推薦的客戶決定。
- outbound: `external-integration/line` — 候選整包以一筆 `line_delivery_tasks` 投遞，`info_1_sent` 的 `information_package` payload 標記用於整包回讀。事件鍵、任務 ID、回覆驗證與跟進沿既有來源，既有逐份紀錄保留。
- outbound: `orders/order-information` — 候選資訊使用命名投影；預覽與寄送共用相同內容，不建立虛構 assignment。
- outbound: `orders/orders` — case/lifecycle boundary.
- outbound: `orders/controlled-reopen` — 借用目前解除取消的重開收據及其取消、排班收據判定重新媒合資格；`infrastructure/mysql/replacement_matching_query.py` 統一候選查詢／寫入、推薦與客戶確認的開放條件及資料待核對原因，不改寫 Orders 狀態或歷史收據。
- inbound: `orders/controlled-reopen` — 重開 Apply 借 `MySqlMatchingNotificationRepository.retire_for_controlled_reopen` 在原 UoW 退役原有效推薦並追加取消事件；保留原接受歷史，不移植至新方案。
- outbound: `clients/client-profile` — `clients.service_type` 原文是案件服務方式唯一來源；此 Query 不取得 writer ownership。
- outbound: `staff/case-preference-manual` — 姓名旁的兩項提示使用同一份 `staff_regions`／`staff_weekly_rest` canonical facts；名冊保存後下次查詢直接反映，原值與明確未知狀態經 typed `matching_conditions` 投影，偏好不排除候選或禁止加入。
- outbound: `orders/service-date-confirmation` — 初步候選週說明的當次日期先經 Orders Preview 驗證，保存沿用既有 Q/P/A；客戶寄送內容以 current 日期組成既有不可變快照。
- outbound: `orders/historical-precision-restart` — restarted `訂單成立` 案件可進入正常媒合；已失效且沒有 generation ownership 的歷史 assignment 不再占用候選檔期。
- inbound: API transport invokes typed coordination commands, not direct DB writes. The React client/workbench remain isolated-tested without a current App route consumer；候選共用回覆卡使用 recipient-bound postback，經 application／adapter 追加 candidate-contact events。
- inbound: `orders/historical-adoption` — 只有 discussion、開始日空白且月嫂唯一可辨識的來源列，才在同一 outer UoW 建立 proposed plan。
- P3 handoff: committed M3 intents carry immutable `LU96-M3-*` source identity and recipient selector; P5 owns delivery task/provider consumption.

## Contracts
- `.arch-map/requirements/02A_媒合候選池與客戶決定及通勤規格.md` — 候選詢問與客戶推薦確認。
- `.arch-map/requirements/02_Assignments_Scheduling_Domain.md` — Scheduling ownership.
- `.arch-map/requirements/24_Staff_Matching_Preferences與不可服務期間正式規格.md` — matching preference/unavailability facts.

## Verification
- contract: `tests/domains/scheduling/subsystems/scheduling/modules/matching-coordination/unit/test_shared_weekly_information.py` — 共用週內容、recipient fingerprint、未保存阻擋及三份紀錄互不覆蓋。
- test_root: `tests/domains/scheduling/subsystems/scheduling/modules/matching-coordination/`
- integration_root: `tests/domains/scheduling/subsystems/scheduling/integration/test_matching_canonical_service_capabilities.py` — canonical relation 保存→提示刷新、四項匯入 facts 保留、原值與未知投影、偏好不排除及不讀退役偏好來源。
- test_root: `tests/domains/scheduling/subsystems/scheduling/modules/matching-coordination/unit/test_matching_plan_create_receipts.py` — immutable command fingerprint, replay, receipt metadata and read-only receipt Query tests.
- test_root: `tests/domains/scheduling/subsystems/scheduling/modules/matching-coordination/unit/test_recommendation_cancellation_guards.py` — 取消推薦前的 fresh assignment／有效檔期／communication version gate 與零寫入。
- test_root: `tests/domains/external-integration/subsystems/line/subsystems/test_line_matching_notification_application_stage7.py` — existing direct test double for `matching_notification_application` manual response protocol.
- test_root: `tests/test_task97_typed_matching_receipts.py` — 既有正式媒合 API response schema、人工回覆 identity 與拒絕未知欄位測試。
- integration_root: `tests/test_caregiver_matching_plan_service.py` — flat legacy public workflow tests remain at this path because their schema lookup is relocation-sensitive; the autouse caller fixture supplies the currently required create-command event key without restoring a production bypass.
- layout_status: `custom_current`
- test_root: `ui_react/src/tests/domains/scheduling/subsystems/scheduling/modules/matching-coordination/`
- test_root: `ui_react/src/tests/candidate_contact_pool_client.test.ts`
- test_root: `ui_react/src/tests/matching_plan_communication_client.test.ts` — 既有正式媒合人工回覆與收據識別 transport 測試。
- test_root: `ui_react/src/tests/order_workbench_v2_candidate_query.test.tsx` — 既有詢問查詢元件與完整候選回讀測試。
- test_root: `ui_react/src/tests/order_workbench_v2_candidate_contact_status.test.tsx` — 既有意願確認／回讀元件測試。
- higher_boundary:
  - tests/integration/ (shared legacy higher-boundary root)
- repository_test: `tests/domains/scheduling/subsystems/scheduling/modules/matching-coordination/test_matching_coordination_repository.py` — active matching-coordination repository coverage.
- routing: `.arch-map/tests/domains/scheduling/subsystems/scheduling/index.md`.

## Provenance
- Domain ownership — `architecture_declared` — Scheduling specs.
- Source/API/UI paths — `source_observed` — current repository search.
- Module-owned contract/domain/workflow/facts/API-route tests — `source_observed` — architecture-aligned test root.
- Historical pending-deposit typed port、borrowed-connection adapter 與 owner-local tests — `source_observed` — current source and canonical module test root.
- Segmented availability query/repository 的 lifecycle gate 與 assignment occupancy filtering — `source_observed` — current Scheduling query and MySQL facts adapter.
- Scheduling React entry contract — `source_observed` — same architecture-aligned module test root.
- 候選共用回覆卡、24 小時未回覆提醒、工會人工跟進 LIFF、recipient-bound reply adapter 與 canonical module tests — `source_observed` — current source and architecture-aligned test root.
- Repository test exception — `source_observed` — current flat path with relocation-sensitive schema lookup.

## Change triggers
Reconcile when coordination owner, case lifecycle eligibility, assignment occupancy semantics, package/event contract, presentation hierarchy, API route/schema, persistence adapter or focused test root moves.

- test_root: `ui_react/src/tests/matching_coordination_workbench.test.tsx` — 既有獨立 typed 工作台的 17 種操作、內部核對與原鍵重試。
- test_root: `ui_react/src/tests/matching_manual_communication_actions.test.tsx` — 既有人工資訊／履歷送達證據的 Preview／Apply 與 provider 狀態區分。

### 工作台新增候選月嫂排序

[需求 §3.1](../../../../../requirements/02A_媒合候選池與客戶決定及通勤規格.md#31-寄送案件資訊候選詢問與更新詢問期間)。`OrderCandidateQueryPanel` 使用既有候選查詢的 `candidate_options`、`conflicts` 和 `planned_start_date`／`planned_end_date`，只為工作台新增候選入口呈現單人段落 `segment_index=0`。日期分類與 `CandidateAvailabilityNotice` 共用 `candidate_date_status.ts` 的既有提醒語意及 `full_case_coverage`；依日期分組後，兩個 `matching_conditions` 只以 `matched` 計入優先順序，最後保留工會編號自然排序。此處不改 API、保存、正式推薦及分段排班。
