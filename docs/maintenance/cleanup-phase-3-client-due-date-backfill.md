# Client Payments：移除舊付款日期回填路由

固定基準 `608b48c05725a9b478d92c5927aded8b660b471f`。舊 `POST /api/v1/client-payments/due-dates/backfill` 通過驗權後固定回 410；未找到現行倉內呼叫或書面 HTTP 相容承諾。移除後由框架回 404。

保留正式帳務查詢、歷史付款的 Preview／Apply／Readback、舊 `/transaction` 的拒絕行為，以及 [付款日維運手冊](../accounting-due-date-repair.md) 中獨立的受控 CLI。CLI 不呼叫這個 HTTP 路由，本批未執行回填。

原 handler Git blob `aa4d9e1aa0c93ffadd4612f063e3d63753e90d0c`；原 v1 Gone 規則位於 `config/production_writer_inventory.v1.json` 的 `api/routes/client_payments.py` 條目，Git blob `d35ba6738fbb23957afc22754e6482fc04aae80a`、完整檔案 SHA-256 `81dda40f1a0b1eeb05d698cdffac39fd5f54a09711d72742d717a9d99a78d8e4`。只移除 `backfill_client_payment_due_dates` 名稱，不改同規則另一名稱、owner 或 v3 歷史證據。
