# 帳務與正式排班一致性：#492 後續工單

來源：[PR #492](https://github.com/chrishzc/Labor_union/pull/492)，稽核固定版 `dfba1ea5fba9391481804fb62bb2a2515639ae97`。已交付的跨月付款日、月薪分期及方案一修正保留，相關提交 `d69b724`、`2e04f63`、`df0586c`。本工單起點 `eaa716e`，不以稽核草稿為基底，也不要求合併 #492。

各階段按順序驗證，前一階段未通過不進下一階段。Client Finance 與 Payroll 保留各自公式；共用的是正式班表事實、觸發與交易協調。不複製計價，不改已核銷、已實付、已鎖定或人工更正的帳。只用隔離測資或已獲授權的去識別證據，不查寫正式 DB、不新增 schema/index。正式規格遵守 15 §1，由 owner 維護，不在多處抄寫。

## Phase 1：修現有漂移與回歸

1. **替換服務日**：追 `official_service_date_correction_workflow.py` 的 `effective_flags`、`scheduling_replacement_writer.py` 的寫入，以及 `terms_impact.py` 的 `enabled_dates`。用同一權威事實判定變更後適用假日，不把舊日期旗標平移。以平日→啟用假日、啟用假日→平日、未啟用假日作正反例，確認正式班表、客戶應收與月嫂應付一致；歷史雙倍規則及雙邊付款凍結不回歸。
2. **我的薪資 LIFF**：在 `staff_payout_self_service_query_repository.py` 對齊彙總與交易明細的 `staff-handover:` 排除。驗有效交易按人員、付款月份與分期歸屬，明細加總與彙總一致；同時保留歷史實付、沖正及正常交易。不把 `staff_obligation_funding_not_held` 的清冊出款限制變成實付歷史的可見限制。
3. **兩支回歸**：`test_date_without_formal_assignment_is_not_projected_as_service_started` 修正 `_service_started` 呼叫缺少 status，仍斷言只有日期不等於服務開始。對 `test_formal_assignment_preserves_only_current_unpaid_override` 查明撤銷未付 override 後出現 `waiting_lock_conversion.deposit_required` 的候選狀態來源；維持 AssignmentPlanWorkflow 阻擋寫入，補驗有正式指派的正向情境。不得只改測試預期值。

## Phase 2：三入口共用正式班表入帳重算

接合 `assignment_plan_workflow.py`、`terms_workflow.py`、`order_actual_start_repository.py::synchronize_accounting_after_actual_start`。使用同一契約讀取正式生效事實、安排既有 Client Finance/Payroll 重算順序並回傳結果。保留不同命令必要的 source/command family、失敗與重試語意。用相同已生效班表、費率、假日與部分核銷對照三正式入口的可觀察結果；驗已收付凍結、人工更正、草稿/失敗零異動及同一交易回滾。

## Phase 3：接管舊 funding-review

1. 先核對事件、資料讀寫和 UI/API 調用。從測試資料／可授權證據確認現有未結案情境與安全收尾策略。不能證明無未結案資料或已提供可行接續時，不下線。
2. 讓已確認的分期與金額和正式班表在同一 Apply 交易中提交，讓預覽維持唯讀。不得新增 `review_staff` 或 `staff_obligation_funding_not_held` 過渡狀態、不得留下半筆帳。接管成功、舊待核案件可結案且呼叫完成遷移後，再清理原 routes、掛載和前端死碼。
3. 同步更新 03 §3.2、27 §6.3.1 以及 historical-service-accounting 架構頁，依證據更新其他 owner 連結。03 §3.5.1 人工應付金額保護不刪不弱化。

## 交付

每一階段附固定 SHA、受影響檔、共用契約、實跑正反例、CI 和未跑項。終驗逐項核對班表/應收/應付一致、LIFF 彙總/明細一致且保留實付、雙邊凍結和人工改額保護、舊待核案件可結案、實作與正式規格同步。PR 不合併、不部署。
