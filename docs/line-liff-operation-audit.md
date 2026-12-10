# LINE LIFF 與後台：掃描存證

基線：`e4afe4ab21b51fee8996aa3000e7e4839b83a25c`。目前先掃描，不改程式。以下為正常可達入口的固定版程式碼證據，沒有生產寫入或瀏覽器實跑。

## LINE 介面設定 → LIFF 卡片 → 開啟正式入口

- `LineManagementPage.tsx:1077` 掛載 `LiffCardStudio`；其 :231–249 呼叫 runtime-config，:413–433 只在解碼成功時提供入口。
- `api/routes/line_identity.py:206–223` 固定回傳 `staff_schedule_liff_id`（設定時字串，未設為 null）；`line_identity_runtime_config_client.ts:10–13` 的 strict schema 未宣告。正常成功的 HTTP 回應就會被拒絕，不需合成非法資料。
- 既有 client fixture 未帶此欄位，OpenAPI/Zod 尚無此 GET。回歸應用最新 OpenAPI 對生產 decoder；串接設定有值／null 真回應，確認既有入口可用。

## LINE 後台 → AI 事件 → 儲存／重設別名：拒絕訊息遺失

- 正常編輯允許輸入撞名，`navigation_catalog.py:305–312` 拒絕。路由把 domain ValueError 轉成普通 400，再由 global handler 轉型別信封並清理未明示的 detail；`AiEventStudio.tsx:266–280,301–311` 把 detail 當字串，將明確拒絕誤標結果未明。修復時先讓服務回穩定的別名衝突代碼及可顯示原因，再用生產共用錯誤解析器顯示。測普通管理員合法儲存及撞名拒絕、無寫入、無結果未明。
- 權限：兩個寫入路由目前用 read capability，值得對照正式契約；目前真人角色會取得完整 capability registry，換單一依賴不會讓所謂 line_viewer 自動變成 403。未證有正式可配置的 read-only principal 前，這點只待規格核對，不用合成角色宣稱真實權限缺口。

## LINE 後台 → 引導動作 → 恢復預設：跨路由別名重複

正常操作可先把原路由的預設別名移除，再將詞合法存到另一可編輯路由。此時按原路由「恢復預設」，`navigation_catalog.py:325–332` 未共用一般儲存的跨路由唯一性檢查，仍可引入相同詞；`:261–266` 只取先比對到的路由。用隔離 catalog 走真實編輯→移轉→恢復，驗證不會把同詞指到兩條路由，不需造非法初始資料。固定碼證據，尚未實跑。
