# Matches：退役舊案件履歷送出入口

固定基準：`7367504f803f117f15336f692b555acf52d6d948`。舊 `POST /api/v1/orders/{case_no}/send-resume` 通過管理員驗權後固定回 410，未找到現行倉內呼叫者。移除後由框架回 404。正式推薦包送出仍使用 `POST /api/v1/orders/{case_no}/matching-plans/{plan_id}/resumes`，受原 LINE 媒合寄送權限保護。

本批不改 schema、其餘四個退役管理端 writer、現行配對及正式指派。規格 #19 指定的三個舊履歷下載入口仍回 410。

## 稽核來源

- 原 handler：`api/routes/matches.py::send_resume_for_case`，Git blob `5f557bbf3ce893c158080f5bc707e67fee355b48`。
- 原 v1 Gone 規則：`config/production_writer_inventory.v1.json` 的 `gone_route_rules`，`relative_path=api/routes/matches.py`。完整 Git blob `72f3c1b300243b508ef2784456c2d20c007fe91d`，SHA-256 `1dbf174710a091c5d25ab5a6a1be0d3185d02f5fca5412a9e70c69f85c6499d5`。
- 原授權矩陣：`tests/test_line_knowledge_authorization_route_matrix.py` 的 `RETIRED_410_HANDLERS`，Git blob `65dbfed03ca452f456aa113ab0141030ede8724e`。與 v1 規則各只移除 `send_resume_for_case`；owner 對應、其他規則、v3 SQL writer 檢查與歷史證據保持原狀。
