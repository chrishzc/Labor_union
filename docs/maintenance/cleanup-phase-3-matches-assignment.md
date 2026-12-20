# Matches：退役單人指派入口

基準草稿：`ddbd5d6500abedf5fd9d7ce12393b3d110f62c1b`。舊 `POST /api/v1/orders/{case_no}/assign-staff` 通過管理員驗權及舊輸入檢查後固定回 410，沒有找到倉內現行呼叫。移除後由框架回 404；正式指派仍走 `GET /api/v1/orders/{case_no}/assignment-plan` 及同路徑下的 `POST /preview`、`POST /apply`。

只移除這筆路由及其專用 `MatchAssignRequest`。其他八條退役／相容入口及 14 條現行操作保持不變，尤其規格 #19 明訂的三個舊履歷入口仍回 410。

## 稽核來源

- 原路由程式 Git blob：`b39c3e0365af24056c9538709876c0ea796590eb`，handler `assign_staff_to_order`。
- 原 v1 清單：`config/production_writer_inventory.v1.json` 的 `gone_route_rules`，`relative_path=api/routes/matches.py`。Git blob `58c9d7c43e3c2a19ad4fbed3ad021f9bf1444364`，完整檔案 SHA-256 `25151c24e341d942eaf3dc9d3dfeb9bccbc4e82acdcf9e79a8c4cdedc9787d6e`。
- v1 規則與 LINE 授權矩陣各移除同一個已不存在的符號；保留該規則的其他五個符號、owner 對應、全域寫入檢查與 v3 歷史證據。
