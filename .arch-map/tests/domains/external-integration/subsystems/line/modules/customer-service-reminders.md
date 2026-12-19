# Tests: Customer Service reminders

architecture: ../../../../../../domains/external-integration/subsystems/line/modules/customer-service-reminders.md

test_root: tests/domains/external-integration/subsystems/line/modules/customer-service-reminders/
UI integration coverage follows the parent LINE test ownership; the reminder cases and fixture remain in its canonical integration directory.

Owner SQL is exercised against isolated in-memory facts; reader transport, true pagination, multi-source de-duplication and zero-write behavior remain observable. HTTP tests distinguish authorized legacy queries (410 and no record access) from unauthorized queries. The transition completion still verifies versions and evidence, releases holds without LINE Push, and replays the original receipt. React tests verify old tab links redirect without querying legacy tickets.
