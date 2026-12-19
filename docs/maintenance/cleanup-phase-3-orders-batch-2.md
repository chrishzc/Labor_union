# Orders：第二批退役路由與原稽核來源

以第一批合入後的草稿 `ca2cdac381080c8c94cf97128513ada753e75128` 為基準。下列八支管理端 handler 在進入本體後一律回 410，沒有現行倉內呼叫者；只移除舊入口。下表的路徑共同前綴為 `/api/v1/orders/{case_no}`。

| 方法 | 舊尾路徑 | 現行入口／責任 |
| --- | --- | --- |
| PUT | `/status` | 依業務意圖使用 `/cancellation/{preview,apply}`、`/actual-start/{preview,apply}` 或 `/terms/{preview,apply}`。無通用狀態寫入。 |
| POST | `/cancel` | `/cancellation/{preview,apply}` |
| POST | `/actual-start/reconfirm` | `/actual-start/{preview,apply}` |
| POST | `/holds` | 由異常作業與來源 Domain 處理根因；無一般人工暫停寫入替代。 |
| POST | `/holds/{hold_key}/release` | 由異常作業與來源 Domain 處理根因；既有暫停紀錄仍唯讀。 |
| POST | `/lifecycle-corrections` | 由各來源 Domain 的 Preview／Apply 更正根因；無通用生命週期更正。 |
| POST | `/assignment-synchronization/preview` | `/assignment-plan/preview` |
| POST | `/assignment-synchronization/apply` | `/assignment-plan/apply` |

## 稽核來源

- 舊 v1 規則位置：`config/production_writer_inventory.v1.json` 的 `gone_route_rules` 最後一筆，`relative_path=api/routes/orders.py`。基準 Git blob `38532117a6133364ef671867572c721036246cda`，完整檔案 SHA-256 `a69278ea6c687479672be619598878337f636fdf2c7acdb270df4e9bc710e847`。
- 舊 v1 規則負責檢查這些 handler 仍存在且不呼叫已退役的寫入程式；隨入口退役僅移除這筆規則。其餘 v1 規則、owner 對應，以及 v3 的掃描、證據與驗證器保持不變。
