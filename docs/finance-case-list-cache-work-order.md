# 案件帳務切頁快取與首次載入加速

本工單只調整案件帳務清單，不改金額、可見權限、清冊資格、游標語意或資料庫結構。#495 是測試精簡與 CI 修復，另在原 PR 處理。

## 1. 沿用後台快取

在 `ui_react/src/pages/admin_operations_view_cache.tsx` 新增案件帳務的 ViewCache 與篩選狀態。在 `FinanceCaseList.tsx` 透過 `useOperationsQuery` 查詢。查詢鍵包含子頁、關鍵字、待辦階段、到期篩選和游標。往返同一頁保留游標歷史；網址明確指定 `subtab=all` 時優先採用網址。

快照有效期 30 秒。過期或失效先保留舊畫面並標示更新中，背景重抓；搜尋、重新整理強制重抓。沿用 `subscribeCaseAccountingChanges` 失效及共用 401/403 清除規則；覆核核銷、批次匯入 Apply、抽屜帳務異動的成功事件均有觸發，失敗不得假報成功。本輪不順帶改每月帳務、補助清單。

## 2. 減少進行中案件首次載入的重算

在 `subsystems/finance_import/case_list_query.py` 與其既有 repository 先測量每頁呼叫帳務計算的次數。只略過由既有新鮮正式投影證實可排除、不含未決方案或未清項目的案件。投影缺漏、版本無法核對、重新開帳的案件仍走原查詢。保留精確 `total_count`、`next_cursor`、排序、搜尋與每頁筆數；若無法安全判斷，不為了早停而改產品行為。不得新增表、索引或另一套帳務計算。

## 驗收

| 情境 | 操作 | 必須觀察到 |
| --- | --- | --- |
| 30 秒內沒有異動 | 在案件帳務設篩選並移至第 2 頁，切到銀行對帳再切回 | 子頁、篩選、分頁保留，無重複清單 API |
| 有正式帳務異動 | 從銀行對帳成功核銷、批次匯入成功或抽屜成功改帳後切回 | 舊清單未冒充最新結果；自動重抓並顯示新餘額 |
| 快照失效或被拒絕 | 模擬逾時／失效、主動搜尋與重新整理、服務返回 401/403 | 該重抓時重抓；無權立即清除對應快照 |
| 歷年已結案資料混有未清或重開 | 同一批資料在改前改後做交錯比較，翻頁及搜尋 | 結果、順序、筆數與游標一致；計算呼叫減少，未清及重開沒有漏列 |

執行 `.github/workflows/finance-case-list-performance.yml` 中指定的 progressive、backend、performance、finance_workspaces 測試；交回固定 SHA、CI、前後呼叫數和未跑項。若最新 main 已有失敗，記錄同條件基線，不用刪測試或放寬期望換綠燈。

## 驗證摘要（PR #497）

本 PR 定位為前端切頁快取與既有 prefilter 驗證，未另改 `case_list_query.py` 商業邏輯。固定版本：基底 main `09a6007f91a834d9b4f32664bba680f4792f9ea0`，對齊後 main `0c58f63eaa6b0d3e6716e6f43cfa743572f8a9d4`（含 PR #496 合併）。

- 切頁快取：30 秒內切回保留子頁／篩選／第 2 頁游標且清單 API 不重打（呼叫計數 5→5）；`finance.caseList` 容量 20，第 21 頁才淘汰最舊頁。
- 403 策略與 main 統一：沿用 main 的 `deniedRef` 與 `resetViews()` 處理（401/403 皆清除授權失效視圖並保留拒絕提示至合法刷新）；保留同步啟動查詢，讓被捨棄的 StrictMode 世代即時取消。
- Prefilter 驗證（33 案交錯：6 案歷史已結清、2 案重開、1 案 timeline 缺漏、1 案帳務讀取失敗、1 案 ongoing_completed）：ongoing 精確 `total_count` 25、游標邊界不變；accounting 涵蓋由無預過濾的 32 案降為 26 案，重開與未清案件無漏列。
