# 隔離 MySQL 契約閘門

在任意子目錄放入 `test_*.py`，有 DB 路徑變更或手動執行時自動收集。沒有測試檔時不啟動此目錄的 MySQL job；已有測試檔卻零收集、skip 或預期失敗都不能通過。

僅放必須用真實 DB 驗證的 SQL、交易或跨表讀回。測試需透過既有隔離 bootstrap／fixtures 建立測試 schema，不連正式 DB。一般業務規則放在 `../invariants/`。保留既有歷史帳務 MySQL 套件，不拿這個資料夾替代舊覆蓋。
