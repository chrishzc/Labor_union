# LINE CI 小範圍清理查核

固定 main `81f30ea80c17dcaa29b003ddc3f89750e21592f4`。沒有直接移除任何測試或收窄真實變更的觸發。

- `.github/workflows/shared-line-faq.yml` 有一個已不存在的 `line/static/service_help.html`；現役的 `api/routes/line_service_help.py`、測試、相容 410 及 workflow 自身的觸發均保留。
- `line-worker-publish-push` 在同一 runner 連續兩次安裝 fonts-noto-cjk。最窄做法是保留第一個安裝、移入原字型可讀斷言、移除第二個相同安裝；另一 runner 的裝字步驟獨立保留。
- 不刪 LINE rich menu 專用流程：有獨立前端觸發及安裝設定。Finance performance 仍有手動 A/B 用途；不移除固定比較版本。不改歷史帳務 paths、不集中 Python 版本、不變更其它 checkout 或真實瀏覽器作業。

先用同一靜態檢查核對舊版確有重複／失效 path，候選不再有但保留保護；再讀候選 CI 是否確實執行 FAQ、表格圖像與投遞。
