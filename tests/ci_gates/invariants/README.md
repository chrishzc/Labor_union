# 無 DB 的不變量閘門

每次到 main 的 PR、main push 與手動執行，都遞迴收集此處的 `test_*.py`。不必改 workflow，也不必加 marker。沒有測試、skip 或預期失敗都不能讓閘門通過。

業務測試引用 `.arch-map/requirements/` 條文，用正反或邊界案例檢查使用者可觀察結果，不重複抄實作。只能用純資料與替身 port，不連 DB 或外網。現有 legacy 測試不因新增此目錄而停跑。
