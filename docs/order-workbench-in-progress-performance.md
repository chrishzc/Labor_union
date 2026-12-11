# 待辦看板：首次統計、進行中摘要與階段快取

基線：e4afe4ab21b51fee8996aa3000e7e4839b83a25c（原草稿的 `origin/main`）。實作納入較新的 `origin/main`，維持下列範圍與驗收。

## 不可用 unfinished 代替進行中

`core_stage_filter_query.py::_matches_workbench_scope` 將已完工、目前仍在 client_settlement 或 staff_payout 的正式案件保留在進行中。既有 `order_summary_query_repository.py` 的 unfinished 會排除所有「訂單完成」。直接把摘要從 all 改 unfinished 會讓原本合法的待結案件失去客戶、期間與月嫂資料，也不能以客戶姓名搜尋。

看板沿用現有摘要欄位投影，以核心階段回傳的唯一案號，最多每批 100 筆呼叫原摘要查詢。已確認的抽屜深連結可另帶該案。摘要端驗證並以參數化案號限制 SQL，不逐案讀取、不複製進行中業務判定。原摘要呼叫者可省略 `case_nos`，授權與回應欄位不變。

## 回歸

1. 初次開啟看板且「案件受理統計」折疊，統計 query 0 次。首次打開讀取補助與非市民兩類；收起後重開不重拉仍新鮮的資料。
2. 以正式完工尚待客戶或月嫂結算案作正例；其姓名、約定日期及正式指派月嫂仍顯示，姓名搜尋找得到。放置無關已結清歷史案作負例，不讀取全歷史或為每案各打一支 API。
3. 新鮮 all 快照含多階段、後端權威計數與匯入欄位告警：任意切階段及回全部時只按 currentStage.code 本地過濾，保留 stageCounts 原值，核心與告警請求數不增，「處理」保持可點。無快照、過期、明確刷新或抽屜寫入失效後要重查；直接以特定階段進入仍有人可操作，不以不完整快照當 all。
4. 跑 `order_workbench_v2*.test.tsx`、`admin_operations_view_cache_pages.test.tsx` 及適用契約、建置。若另有真正瀏覽器與隔離 MySQL，再分開回報；不要把免請求的單元斷言當成生產效能測量。
