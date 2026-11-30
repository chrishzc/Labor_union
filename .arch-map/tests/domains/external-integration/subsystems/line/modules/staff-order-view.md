module: staff-order-view
parent_subsystem: line
architecture: ../../../../../../domains/external-integration/subsystems/line/modules/staff-order-view.md
test_root: tests/domains/external-integration/subsystems/line/modules/staff-order-view/

# Owned verification
- 「我的訂單」載入已驗證月嫂本人可查看的正式訂單，以及已成立未首排的現行已接受方案案件。測試涵蓋同案去重、他人隔離及方案變動。
- The request schema permits an empty optional filter while preserving the bounded typed contract.
