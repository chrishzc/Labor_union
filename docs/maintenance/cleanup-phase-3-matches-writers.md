# Matches：退役媒合紀錄的四個寫入入口

固定基準：`8d752df4e44cdbc32ad189ded420255705e117ea`。以下路徑以 `/api/v1/matches/{match_id}` 為前綴。四支皆在管理員驗權及輸入驗證後固定回 410，沒有找到現行倉內呼叫；移除後由框架回 404。

| 舊操作 | 現行入口（前綴 `/api/v1/orders/{case_no}/matching-plans/{plan_id}`） |
| --- | --- |
| `POST /send-info-1`、`POST /send-info-2` | `POST /segments/{segment_id}/information` |
| `PUT /reply` | `PUT /segments/{segment_id}/willingness` |
| `POST /send-resume` | `POST /resumes` |

保留規格 #19 明訂的三條公開舊履歷 410、現行配對與正式指派。公開履歷下載不是管理端的推薦包送出。

## 稽核來源

- 原四條路由及共用 `_raise_legacy_matching_gone`：`api/routes/matches.py`，Git blob `701757b99de52a270127338c9b21693556dd1c92`。舊 `MatchReplyRequest` 僅用於這批的 `PUT /reply`。 OpenAPI 的 `BaseResponse_bool_` 也隨僅引用它的 `PUT /reply`、`POST /send-resume` 消失，並未移除共用的 `BaseResponse`。
- 原 v1 `gone_route_rules`：`config/production_writer_inventory.v1.json` 中 `relative_path=api/routes/matches.py` 的最後一筆，Git blob `bcc2c2bf8bd4614ce0db39b75bcf1e396676f397`、SHA-256 `a5272fa71f4d26a8ffdf5355c43afa8421ef5c6db9cbe50f1e205f4de8c0ed87`。該筆只含本批四個符號；其他規則和 owner 對應不改。
- 原 LINE 授權矩陣 `RETIRED_410_HANDLERS` 所在 Git blob：`7858036c5af6dd5a046efe9e515e9e43a2976f01`。移除本批四個名稱，不改現行授權矩陣。v3 檢查仍禁止同名舊 SQL writer 或直接呼叫復活；不改檢查器或 v3 歷史證據。
