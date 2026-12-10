# 核心訂單寫入的真實回放與 4xx 契約（Phase 3 + 4）

本提交只建立工單。實作前，確認 #532 與 #533 均已進 main，將本分支對齊該最新基線並記錄 SHA。不得放寬任何 `z.strictObject`、用手寫 mock JSON 代替後端回應、跳過或停用測試。沿用 `.github/workflows/frontend-full-and-contract.yml` 同回合 FastAPI／Disposable MySQL 產出與 Vitest 回放機制，不接觸正式資料。

## Phase 3：四條真實寫入流程

| 流程 | 後端實跑 | 生產前端驗收 |
| --- | --- | --- |
| Actual Start | `date_only` 與 `reschedule` preview/apply，至少一份真實凍結提醒 | `orderActualStartClient` 與 `OrderActualStartPanel` 解析回應、呈現預覽與提醒，無 ApiDecodeError |
| Order Terms | preview/apply 成功，以及至少一筆正式入口的真實 4xx 拒絕 | 生產 client 與 `OrderTermsMutationPanel` 呈現成功及具體拒絕原因 |
| Assignment Plan | 含既有排班或凍結提醒的 preview；apply 取得 202 JobAcceptedResponse | `assignmentPlanMutationClient` 解碼並驗證受理狀態，不把 202 當成寫入已完成 |
| Official Service Date Correction | preview/apply | `officialServiceDateCorrectionClient` 解碼並驗證回執 |

- 捕捉每個真實 HTTP response 的 status、headers 和原始 JSON body。回放時使用生產 decoder 和指定元件，不以直接傳 props 或重造 payload 替代。
- 交換檔在該次執行由同一 checkout 產生，綁定提交與當次 run 識別，缺檔、不符版本或舊檔都必須失敗，不可沿用靜態快照。地端與 CI 皆跑四條且 0 skipped。
- 盤點 orders/scheduling 裡使用生產 Zod decoder 但尚未綁定的 endpoints；補入 `openapi_orders_bindings.ts`。若後端相關回應仍用 `dict[str, Any]`，以不改 wire 語意的具名 Pydantic model 宣告。

## Phase 4：共用錯誤解析與顯示

- 以既有 transport 的 strict 錯誤 schema 為起點，和 `typed_errors.ts` 整合為共用 parser／formatter；把 OpenAPI 的 `GlobalTypedErrorView` 連到同一個生產 schema。保留 code、message、field_errors、domain_blockers、retryable、correlation_id、current_version，不以 `z.array(z.never())` 拒絕非空資訊。
- 可辨識的 400/401/403/404/409/422 業務拒絕呈現後端文案（保留既有適用的友善覆寫）、欄位原因、阻擋原因及 code；對已明確拒絕的命令不進 `outcome_unknown`。驗收應從正式命令及後端資料狀態證明未寫入，不能只靠前端文案。
- ApiDecodeError：呈現「回應格式異常，本次未確認，請回報管理員」。5xx、逾時、網路中斷則保留結果未明與原冪等鍵重試，不誤報失敗或再發新命令。
- 先收斂 `order_mutation_errors.ts`、實際開始日、服務條件、指派及正式日期更正面板；盤點其他重複解析（含 LINE runtime target）。
- 真實後端錯誤信封含前端沒映射的 code、非空 field_errors 及 domain_blockers，交給共用 formatter 和上述面板。斷言保留後端文案及詳情、未走錯誤重試狀態；加反例驗證舊法會吞錯、修正版會攔。正式業務拒絕和測試專用的未知代碼用例須分辨，不在正式路由植入測試錯誤。

## 交付門檻

- [ ] #532、#533 都在最新 main，記錄分支基線與候選 SHA。
- [ ] 四條真實 MySQL 交換回放在地端、CI 都為 0 skipped；缺檔／過期必紅。
- [ ] 兩個遠端新門禁、Ruff、Pyright、build、lint 全過。未縮白名單或修改嚴格度。
- [ ] PR 說明列出新增路由數、四條案例及 4xx 覆蓋、舊版紅／修正版綠的證據、額外抓到的漂移或吞錯、未驗邊界。不得將純回放當作真瀏覽器端到端。

## 實作基線與測試分工

基線 main `2292633959a331b86196357cf7c5b23577f24e35`，包含 #532 與 #533。採用 [pstack CI 規則候選 `4661b51`](https://github.com/chrishzc/personal_tips/commit/4661b51053c75abdab669173cba948f81b1a5cf9)：介面結構用當次 OpenAPI 與正式 decoder 檢查；操作結果用同案正式寫入與讀回證明，不用樣本代寫。這不代表日常安裝已經更新。

- 真實 HTTP 交換檔由隔離 MySQL 和正式路由輸出。CI 檢查 pytest 實跑及無跳過，Vitest 比對 checkout SHA、run／attempt 與逐交易證據。
- Reschedule 後同案讀回實際日與原約定日，核對正式班表及帳務不變，並用新舊日期各提交一次正式候選路由；已進正式服務的兩筆候選請求都不新增推薦。
- 錯誤呈現先用實際條款拒絕；不依賴特定業務代碼的反吞錯誤對照另走測試專用 FastAPI 路由與正式錯誤序列化器，該探針不註冊於正式 app。
