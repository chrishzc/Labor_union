# 前後端回應契約門禁與全量前端 CI

狀態：施工工單，非現行規格或驗收結果。

## 目的與範圍

同一次 CI checkout 由 `api.main:app` 產出 OpenAPI，不啟動服務或存取正式資料。以宣告契約產生回應樣本，跑正式前端 decoder 及全量 Vitest。不放寬 strict object、不略過已納管契約、不跳過失敗測試。

基線 `2408412` 尚未納入 #532（候選 `1b5d446`）。保持本 PR 以 main 為目標，實作時核對最新 main，僅對齊門禁所需的實際開始日 response parser，不挪入 #532 其他畫面改動。

## 實作與驗收

1. **先更新 pstack。** 用獨立 pstack PR 記錄契約型 mock 的產生、路由綁定和舊版紅／新版綠的驗收。接手前讀固定候選版本，不把讀檔當成原生載入或自動執行。
2. **匯出。** `python -m scripts.export_openapi_schema --output /tmp/openapi.json` 在乾淨環境成功，不需要 MySQL／Redis。每次 CI 都重新生成，不提交固定 OpenAPI 快照。
3. **契約。** 在 `openapi_zod_contract.test.ts` 綁定正式實際開始日四種回應、條款、指派計畫、服務日期更正、帳務與計價／補助／差額，以及對帳／永豐／台新。用合法完整樣本及缺省、null、半小時和所有 union 分支驗證，失敗指向 OpenAPI 與 Zod 的欄位。先確認樣本符合 OpenAPI，再由正式 decoder 判定；不得放寬或忽略。逐一記錄查到的漂移。
4. **CI。** PR／main push 跑契約與全量前端兩 job，包含建置與 lint。先跑全量找出基線失敗或跳過原因，不以刪測試、加 skip 或改業務預期換綠燈。
5. **回證。** 未知欄位反例要被攔，且舊前端收到後端合法的新欄位會紅、修正版綠。列出跑過的指令、案例、passed／failed／skipped、Ruff 與 Pyright。未通過或未跑的範圍明列，不合併、不部署。
