# Ubuntu PR-B：互動安裝與復原精靈

1. 站點：選填管理端與 LINE 的 HTTPS origin；全跳過時可純本機首裝。
2. 整合：銀行代碼與完整 LINE／Google Maps 白名單；敏感值以隱藏輸入取得，預覽遮罩。
3. 備份：Google Workspace 共用雲端硬碟的 drive ID、folder ID、上傳專用 Contributor 憑證、原生加密金鑰及預設關閉的備份排程。既有非互動 GCS 介面相容。
4. 更新：簽章發布來源、通道、離線公鑰與可選檢查時間。選填 download_key_file，驗證 0600 權限後複製到 /etc/union/secrets/update-download.key，供私有 HTTPS 更新網域驗證。計時器不自動開啟。
5. Cloudflare Tunnel：只列出正式支援的四條登記路徑，健康通過後再顯式啟用。
6. 遮罩預覽與確認：下次操作與離線保管路徑；取消、EOF 或唯讀計畫不寫入，原設定不被覆寫。

復原精靈支援共用硬碟指定收據及短效唯讀憑證，或本機加密備份。必須輸入 `RESTORE union_db` 才寫入，沿用既有雜湊、原金鑰、空機、登入和健康檢查。

隔離驗收先以固定 #606 候選測試雙 VM；正式合併順序仍為 #606、#607。不得用合成 Workspace 帳號替代真實租戶權限驗收。
