# 線上既有異常資料唯讀清查與人工修補清單（2026-12-17）

> **重要原則**：本文件僅供維運人員逐案唯讀查驗後人工執行。**嚴禁將以下歷史資料修補寫入任何自動 Migration**；所有寫入操作皆須先執行「唯讀檢查 SQL」核對筆數與現況，並於單一交易內執行後再讀回確認。

---

## 一、案號 `115000215`：預計服務日期同步校對（Issue 1）

### 1. 唯讀檢查 SQL

```sql
-- 1) 檢查 orders 現況
SELECT case_no, status, start_date, end_date, actual_start_date, actual_end_date, lifecycle_version
FROM orders
WHERE case_no = '115000215';

-- 2) 檢查有效確認服務日期版本 (id=131) 與每日明細起訖日
SELECT v.id AS version_id, v.case_no, v.version, v.is_current,
       MIN(d.service_date) AS min_service_date,
       MAX(d.service_date) AS max_service_date,
       COUNT(*) AS day_count
FROM confirmed_service_date_versions v
JOIN confirmed_service_date_days d ON d.confirmed_version_id = v.id
WHERE v.case_no = '115000215' AND v.is_current = 1
GROUP BY v.id, v.case_no, v.version, v.is_current;

-- 3) 確認尚無有效正式排班
SELECT a.id, a.staff_id, a.status, a.assigned_start_date, a.assigned_end_date
FROM case_staff_assignments a
LEFT JOIN scheduling_aggregates g ON g.case_no = a.case_no
WHERE a.case_no = '115000215'
  AND a.status NOT IN ('cancelled', 'replaced')
  AND ((a.generation_id IS NULL AND g.effective_generation_id IS NULL)
       OR a.generation_id = g.effective_generation_id);
```

### 2. 人工確認後修補 SQL（僅在 `id=131` 起訖為 `2026-12-30 ~ 2027-01-09`、訂單仍為 `洽談中` 且無有效正式排班時執行）

```sql
START TRANSACTION;

UPDATE orders
SET start_date = '2026-12-30',
    end_date = '2027-01-09'
WHERE case_no = '115000215'
  AND status = '洽談中'
  AND actual_start_date IS NULL
  AND end_date = '2027-01-15';

-- 預期 ROW_COUNT() = 1；若為 0 請 ROLLBACK 並重新確認
SELECT case_no, status, start_date, end_date, lifecycle_version
FROM orders
WHERE case_no = '115000215';

COMMIT;
```

---

## 二、案號 `115000206`（及其他 `deposit_gate_overridden` 成立但無正式排班案件）（Issue 2）

### 1. 唯讀清查工具（CLI）

已於倉庫提供唯讀清查腳本（不寫入任何資料）：

```bash
python -m scripts.audit_established_orders_without_schedule
# 或輸出 JSON 供稽核留存：
python -m scripts.audit_established_orders_without_schedule --json
```

### 2. 唯讀清查 SQL

```sql
-- 列出所有訂單狀態為 訂單成立，但缺少有效 case_staff_assignments 的案件
SELECT o.case_no,
       o.status AS order_status,
       o.start_date,
       o.end_date,
       o.lifecycle_version,
       e.trigger_event,
       e.created_at AS lifecycle_event_at,
       l.id AS waiting_lock_id,
       p.id AS plan_id,
       l.status AS lock_status
FROM orders o
LEFT JOIN order_lifecycle_state_events e
       ON e.case_no = o.case_no
      AND e.after_status = '訂單成立'
LEFT JOIN caregiver_matching_plans p
       ON p.case_no = o.case_no
      AND p.is_active = 1
LEFT JOIN caregiver_availability_locks l
       ON l.plan_id = p.id
      AND l.status = 'active'
      AND l.is_active = 1
WHERE o.status = '訂單成立'
  AND NOT EXISTS (
      SELECT 1
      FROM case_staff_assignments a
      LEFT JOIN scheduling_aggregates g ON g.case_no = a.case_no
      WHERE a.case_no = o.case_no
        AND a.status NOT IN ('cancelled', 'replaced')
        AND ((a.generation_id IS NULL AND g.effective_generation_id IS NULL)
             OR a.generation_id = g.effective_generation_id)
  )
ORDER BY o.case_no;
```

### 3. 安全補建正式排班步驟（請勿手寫半套 `staff_schedule`）

1. 先以上述 SQL 確認 `115000206`（`E009`）及其他清查出案件的 `caregiver_availability_locks`、`confirmed_service_date_days` 與 `case_accounting_bootstrap_events`。
2. 優先透過上線後之 `AutomaticServiceArrangementWorkflow`（`scripts/run_automatic_service_arrangement.py` 或管理介面觸發首排建立），由排班與出納投影共同擁有之正式 workflow 將有效 `caregiver_availability_locks` 轉換為 `case_staff_assignments` + `staff_schedule` 並釋放鎖定，避免繞過 `scheduling_aggregates` 版本控管或會計條件檢查。
3. 補建完成後重跑唯讀清查確認該清單已清空。

---

## 三、`beclass_records.id=183` 與孤兒 `clients.id=290` 對照 `clients.id=289`（案號 `115000216`）（Issue 4）

### 1. 唯讀核對 SQL

```sql
-- 1) 比對兩筆 clients 姓名、電話、身分狀態、LINE 綁定與訂單關聯
SELECT c.id, c.case_no, c.name, c.phone, c.identity_status, c.line_user_id, c.created_at,
       (SELECT GROUP_CONCAT(o.case_no) FROM orders o WHERE o.client_id = c.id) AS order_case_nos
FROM clients c
WHERE c.id IN (289, 290);

-- 2) 檢查 beclass_records.id=183 與 115000216 目前既有問卷
SELECT id, query_no, client_id, bound_case_no, name, phone, created_at, OCTET_LENGTH(survey_details) AS survey_bytes
FROM beclass_records
WHERE id = 183 OR bound_case_no = '115000216' OR client_id IN (289, 290);

-- 3) 檢查所有指向 clients.id=290 或 beclass_records.id=183 的關聯紀錄（刪除或封存前必查）
SELECT id, line_user_id, active_line_user_id, status, client_id, beclass_record_id, approved_by_actor, approved_at_utc
FROM provisional_client_registrations
WHERE client_id IN (289, 290) OR beclass_record_id = 183;

SELECT id, line_user_id, subject_type, subject_reference, binding_status
FROM line_identity_role_bindings
WHERE subject_type = 'customer' AND subject_reference IN ('289', '290');
```

### 2. 人工確認後補綁問卷 SQL（僅在步驟 1 確認雙方姓名／電話一致，且 `115000216` 尚無其他 `bound_case_no` 問卷時執行）

```sql
START TRANSACTION;

-- 1) 將無主問卷 id=183 補綁至正式客戶 289 與案號 115000216
UPDATE beclass_records
SET bound_case_no = '115000216',
    query_no = COALESCE(NULLIF(query_no, ''), '115000216'),
    client_id = 289
WHERE id = 183
  AND bound_case_no IS NULL;

-- 2) 若 provisional_client_registrations 原紀錄仍指向孤兒 client_id=290，一併更新為 289 解除 FK 相依
UPDATE provisional_client_registrations
SET client_id = 289
WHERE client_id = 290
  AND beclass_record_id = 183;

-- 讀回確認僅一筆補綁且 115000216 問卷唯一
SELECT id, query_no, client_id, bound_case_no
FROM beclass_records
WHERE id = 183 OR bound_case_no = '115000216';

COMMIT;
```

### 3. 安全處理孤兒 `clients.id=290` 指引

於**確認完成問卷補綁與 LINE 綁定指向 `clients.id=289` 後**，先執行下列檢查，確認 `id=290` 已無任何外部參照才可刪除；若有任一筆未清空請勿硬刪：

```sql
SELECT 'orders' AS tbl, COUNT(*) AS cnt FROM orders WHERE client_id = 290
UNION ALL
SELECT 'beclass_records', COUNT(*) FROM beclass_records WHERE client_id = 290
UNION ALL
SELECT 'provisional_client_registrations', COUNT(*) FROM provisional_client_registrations WHERE client_id = 290
UNION ALL
SELECT 'line_identity_role_bindings', COUNT(*) FROM line_identity_role_bindings WHERE subject_type = 'customer' AND subject_reference = '290'
UNION ALL
SELECT 'controlled_file_objects', COUNT(*) FROM controlled_file_objects WHERE owner_type = 'clients' AND subject_reference = '290';

-- 僅當以上五項 COUNT 皆為 0 且 c.case_no IS NULL 時才執行：
-- START TRANSACTION;
-- DELETE FROM clients WHERE id = 290 AND case_no IS NULL LIMIT 1;
-- COMMIT;
```

---

## 四、`line_domain_outbox.id=46`（案號 `115000216` 選單同步檢查）（Issue 5）

本修補上線後，管理服務啟動與每 60 秒例行維護會檢查到期 `pending` 的 `line.rich_menu.bind` 任務並喚醒處理：

- 若 `id=46` 建立已超過 10 分鐘截止窗（`RICH_MENU_BINDING_WINDOW`），系統會自動將其轉為 `dead`（`rich_menu_binding_deadline_exhausted`），後台「LINE 身分管理」立即解除按鈕鎖灰，承辦人員點選「重新同步選單」即可重新送出。
- 若需上線後唯讀追蹤處理結果，可執行：

```sql
SELECT id, aggregate_type, aggregate_identity, intent_type,
       processing_status, attempt_count, error_code, created_at_utc, completed_at_utc
FROM line_domain_outbox
WHERE id = 46;
```
