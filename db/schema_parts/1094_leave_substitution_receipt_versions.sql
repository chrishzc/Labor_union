-- The leave substitution receipt records actual versions; frozen owners are not advanced.
ALTER TABLE scheduling_leave_substitution_receipts
    DROP CHECK chk_scheduling_leave_receipt_versions,
    ADD CONSTRAINT chk_scheduling_leave_receipt_versions CHECK (
        resulting_order_version = expected_order_version + 1
        AND resulting_scheduling_version = expected_scheduling_version + 1
        AND (resulting_client_finance_version = expected_client_finance_version
            OR resulting_client_finance_version = expected_client_finance_version + 1)
        AND (resulting_payroll_version = expected_payroll_version
            OR resulting_payroll_version = expected_payroll_version + 1)
    );
