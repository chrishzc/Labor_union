module: delivery-task-presentation
parent_subsystem: line
architecture: ../../../../../../domains/external-integration/subsystems/line/modules/delivery-task-presentation.md
layout_status: custom_current
test_root: ui_react/src/tests/domains/external-integration/subsystems/line/integration/line_delivery_operations_workbench.test.tsx

# Owned verification
- `line_delivery_operations_workbench.test.tsx` — 驗證通知事項承接舊寄送入口、同鍵接續、可重送與不可重送狀態，以及寄送異常的修正入口。
