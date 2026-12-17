-- Add optional formal contract_signing_date on orders and append-only signed archive versions.
-- Historical orders remain unbackfilled with contract_signing_date = NULL.
ALTER TABLE orders
    ADD COLUMN contract_signing_date DATE NULL DEFAULT NULL COMMENT '正式簽約日期（可選，NULL 表示尚未設定，歷史案件不回填）';

CREATE TABLE IF NOT EXISTS contract_signed_archive_versions (
    id BIGINT UNSIGNED AUTO_INCREMENT PRIMARY KEY,
    case_no VARCHAR(50) NOT NULL,
    target_key VARCHAR(64) NOT NULL,
    version_number INT UNSIGNED NOT NULL,
    file_id VARCHAR(64) NOT NULL,
    filename VARCHAR(255) NOT NULL,
    return_date DATE NOT NULL,
    signing_date_snapshot DATE NULL DEFAULT NULL,
    note VARCHAR(500) NULL DEFAULT NULL,
    uploaded_by VARCHAR(100) NOT NULL,
    uploaded_at_utc DATETIME(6) NOT NULL,
    idempotency_key VARCHAR(120) NOT NULL,
    UNIQUE KEY uq_contract_signed_archive_version (case_no, target_key, version_number),
    UNIQUE KEY uq_contract_signed_archive_idem (case_no, idempotency_key),
    INDEX idx_contract_signed_archive_lookup (case_no, target_key, return_date, version_number),
    CONSTRAINT fk_contract_signed_archive_order
        FOREIGN KEY (case_no) REFERENCES orders(case_no)
        ON UPDATE RESTRICT ON DELETE RESTRICT,
    CONSTRAINT chk_contract_signed_archive_version_pos
        CHECK (version_number >= 1),
    CONSTRAINT chk_contract_signed_archive_target
        CHECK (target_key = 'client' OR target_key REGEXP '^staff:[1-9][0-9]*$'),
    CONSTRAINT chk_contract_signed_archive_file_id
        CHECK (file_id REGEXP '^cf_[0-9a-f]{32}$')
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;
