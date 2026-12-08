-- Relax persisted reason CHECK constraints for entries where user-entered reason is optional.
ALTER TABLE client_finance_noncash_events
    DROP CHECK chk_client_noncash_reason,
    ADD CONSTRAINT chk_client_noncash_reason CHECK (CHAR_LENGTH(reason) <= 500);

ALTER TABLE staff_recovery_noncash_events
    DROP CHECK chk_staff_noncash_reason,
    ADD CONSTRAINT chk_staff_noncash_reason CHECK (CHAR_LENGTH(reason) <= 500);

ALTER TABLE finance_case_accounting_markers
    DROP CHECK chk_finance_case_marker_text,
    ADD CONSTRAINT chk_finance_case_marker_text CHECK (
        CHAR_LENGTH(TRIM(actor)) > 0
        AND CHAR_LENGTH(TRIM(operation_key)) > 0
    );

ALTER TABLE finance_case_arrangement_events
    DROP CHECK chk_finance_arrangement_text,
    ADD CONSTRAINT chk_finance_arrangement_text CHECK (
        CHAR_LENGTH(TRIM(actor)) > 0
        AND CHAR_LENGTH(TRIM(operation_key)) > 0
    );

ALTER TABLE scheduling_leave_substitution_batches
    DROP CHECK chk_scheduling_leave_batch_identity,
    ADD CONSTRAINT chk_scheduling_leave_batch_identity CHECK (
        item_count >= 0
        AND CHAR_LENGTH(TRIM(batch_key)) > 0
        AND CHAR_LENGTH(TRIM(actor)) > 0
        AND CHAR_LENGTH(TRIM(correlation_id)) > 0
    );
