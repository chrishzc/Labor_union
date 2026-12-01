-- Withdraw a confirmed rematch's original signing evidence within its Orders transaction.
-- This release preserves all existing rows. It only installs tables and guards.
CREATE TABLE IF NOT EXISTS `contract_signback_purge_operations` (
  `rematch_event_id` bigint unsigned NOT NULL,
  `case_no` varchar(50) COLLATE utf8mb4_unicode_ci NOT NULL,
  `connection_id` bigint unsigned NOT NULL,
  `archive_receipt_id` bigint unsigned DEFAULT NULL,
  `archive_receipt_key` varchar(100) COLLATE utf8mb4_unicode_ci DEFAULT NULL,
  `completion_id` bigint DEFAULT NULL,
  `completion_lifecycle_id` bigint unsigned DEFAULT NULL,
  `completion_receipt_id` bigint DEFAULT NULL,
  `completion_outbox_id` bigint DEFAULT NULL,
  `file_count` int unsigned NOT NULL,
  `sealed_at_utc` datetime(6) DEFAULT NULL,
  PRIMARY KEY (`rematch_event_id`),
  UNIQUE KEY `uq_signback_purge_archive_key` (`case_no`,`archive_receipt_key`),
  CONSTRAINT `chk_signback_purge_archive` CHECK ((`archive_receipt_id` IS NULL AND `archive_receipt_key` IS NULL AND `file_count`=0) OR (`archive_receipt_id` IS NOT NULL AND `archive_receipt_key` IS NOT NULL AND `file_count`>0)),
  CONSTRAINT `chk_signback_purge_completion` CHECK ((`completion_id` IS NOT NULL OR (`completion_lifecycle_id` IS NULL AND `completion_receipt_id` IS NULL AND `completion_outbox_id` IS NULL)) AND (`completion_lifecycle_id` IS NOT NULL OR (`completion_receipt_id` IS NULL AND `completion_outbox_id` IS NULL)))
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS `contract_signback_purge_files` (
  `rematch_event_id` bigint unsigned NOT NULL,
  `file_id` varchar(64) COLLATE utf8mb4_unicode_ci NOT NULL,
  `object_key` varchar(191) COLLATE utf8mb4_unicode_ci NOT NULL,
  `storage_locator` varchar(500) COLLATE utf8mb4_unicode_ci NOT NULL,
  `staging_id` varchar(64) COLLATE utf8mb4_unicode_ci NOT NULL,
  `staging_locator` varchar(500) COLLATE utf8mb4_unicode_ci NOT NULL,
  `size_bytes` bigint unsigned NOT NULL,
  `content_sha256` char(64) COLLATE utf8mb4_unicode_ci NOT NULL,
  `state` enum('pending','removed','failed') COLLATE utf8mb4_unicode_ci NOT NULL DEFAULT 'pending',
  `outcome_code` varchar(80) COLLATE utf8mb4_unicode_ci DEFAULT NULL,
  `finished_at_utc` datetime(6) DEFAULT NULL,
  PRIMARY KEY (`file_id`),
  KEY `idx_signback_purge_file_operation` (`rematch_event_id`,`file_id`),
  KEY `idx_signback_purge_file_state` (`state`,`rematch_event_id`,`file_id`),
  CONSTRAINT `fk_signback_purge_file_operation` FOREIGN KEY (`rematch_event_id`) REFERENCES `contract_signback_purge_operations` (`rematch_event_id`) ON DELETE RESTRICT ON UPDATE RESTRICT,
  CONSTRAINT `chk_signback_purge_file_digest` CHECK (regexp_like(`content_sha256`,'^[0-9a-f]{64}$') AND `size_bytes`>0),
  CONSTRAINT `chk_signback_purge_file_state` CHECK ((`state`='pending' AND `outcome_code` IS NULL AND `finished_at_utc` IS NULL) OR (`state` IN ('removed','failed') AND `outcome_code` IS NOT NULL AND `finished_at_utc` IS NOT NULL))
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

DELIMITER $$

CREATE TRIGGER `trg_signback_purge_operation_insert` BEFORE INSERT ON `contract_signback_purge_operations` FOR EACH ROW
BEGIN
  IF NEW.connection_id <> CONNECTION_ID() OR NEW.sealed_at_utc IS NOT NULL OR NOT EXISTS (
    SELECT 1 FROM order_lifecycle_state_events event
    JOIN orders ord ON ord.case_no=event.case_no
    WHERE event.id=NEW.rematch_event_id AND event.case_no=NEW.case_no
      AND event.trigger_event='service_before_rematch_started' AND event.expected_version=ord.lifecycle_version
      AND event.before_status=ord.status AND event.after_status=ord.status
      AND ord.status IN ('待補件','洽談中','訂單成立')
  ) OR (NEW.archive_receipt_id IS NOT NULL AND NOT EXISTS (
    SELECT 1 FROM contract_signing_command_receipts receipt
    WHERE receipt.id=NEW.archive_receipt_id AND receipt.case_no=NEW.case_no
      AND receipt.idempotency_key=NEW.archive_receipt_key AND receipt.command_kind='archive_signed_contract'
      AND JSON_TYPE(JSON_EXTRACT(receipt.result_snapshot,'$.files'))='ARRAY'
      AND JSON_LENGTH(receipt.result_snapshot,'$.files')=NEW.file_count
  )) OR (NEW.completion_id IS NOT NULL AND NOT EXISTS (
    SELECT 1 FROM order_contract_flow_events completion
    WHERE completion.id=NEW.completion_id AND completion.case_no=NEW.case_no
      AND completion.event_type='contract_completed'
  )) OR (NEW.completion_lifecycle_id IS NOT NULL AND NOT EXISTS (
    SELECT 1 FROM order_lifecycle_state_events old_event
    JOIN order_contract_flow_events completion ON completion.case_no=old_event.case_no
      AND completion.idempotency_key=old_event.idempotency_key
    WHERE old_event.id=NEW.completion_lifecycle_id AND old_event.case_no=NEW.case_no
      AND old_event.trigger_event='contract_completed' AND completion.id=NEW.completion_id
  )) OR (NEW.completion_receipt_id IS NOT NULL AND NOT EXISTS (
    SELECT 1 FROM order_contract_completion_apply_receipts receipt
    WHERE receipt.id=NEW.completion_receipt_id AND receipt.case_no=NEW.case_no
      AND receipt.contract_event_id=NEW.completion_id AND receipt.lifecycle_event_id=NEW.completion_lifecycle_id
  )) OR (NEW.completion_outbox_id IS NOT NULL AND NOT EXISTS (
    SELECT 1 FROM orders_domain_outbox outbox
    JOIN order_contract_flow_events completion ON completion.case_no=outbox.case_no
    WHERE outbox.id=NEW.completion_outbox_id AND outbox.case_no=NEW.case_no
      AND outbox.lifecycle_event_id=NEW.completion_lifecycle_id AND completion.id=NEW.completion_id
      AND outbox.intent_type='lifecycle_projection_changed'
      AND outbox.intent_key=CONCAT('contract-completed:',completion.idempotency_key)
  )) THEN
    SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='signback purge requires exact rematch scope';
  END IF;
END$$

CREATE TRIGGER `trg_signback_purge_operation_update` BEFORE UPDATE ON `contract_signback_purge_operations` FOR EACH ROW
BEGIN
  IF OLD.sealed_at_utc IS NOT NULL OR NEW.sealed_at_utc IS NULL OR OLD.connection_id <> CONNECTION_ID()
    OR NOT (OLD.rematch_event_id <=> @contract_signback_purge_event)
    OR NOT (NEW.rematch_event_id <=> OLD.rematch_event_id AND NEW.case_no <=> OLD.case_no
      AND NEW.connection_id <=> OLD.connection_id AND NEW.archive_receipt_id <=> OLD.archive_receipt_id
      AND NEW.archive_receipt_key <=> OLD.archive_receipt_key AND NEW.completion_id <=> OLD.completion_id
      AND NEW.completion_lifecycle_id <=> OLD.completion_lifecycle_id AND NEW.completion_receipt_id <=> OLD.completion_receipt_id
      AND NEW.completion_outbox_id <=> OLD.completion_outbox_id AND NEW.file_count <=> OLD.file_count)
    OR (SELECT COUNT(*) FROM contract_signback_purge_files file WHERE file.rematch_event_id=OLD.rematch_event_id) <> OLD.file_count
    OR EXISTS (SELECT 1 FROM contract_signing_command_receipts receipt WHERE receipt.id=OLD.archive_receipt_id)
    OR EXISTS (SELECT 1 FROM order_contract_flow_events completion WHERE completion.id=OLD.completion_id)
  THEN
    SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='signback purge scope is immutable';
  END IF;
END$$

CREATE TRIGGER `trg_signback_purge_operation_delete` BEFORE DELETE ON `contract_signback_purge_operations` FOR EACH ROW
  SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='signback purge operations cannot be deleted'$$

CREATE TRIGGER `trg_signback_purge_file_insert` BEFORE INSERT ON `contract_signback_purge_files` FOR EACH ROW
BEGIN
  IF NEW.state <> 'pending' OR NOT EXISTS (
    SELECT 1 FROM contract_signback_purge_operations operation
    JOIN contract_signing_command_receipts receipt ON receipt.id=operation.archive_receipt_id
    JOIN controlled_file_objects obj ON obj.opaque_object_id=NEW.file_id
    JOIN controlled_file_staging_objects staging ON staging.id=obj.source_staging_id
    WHERE operation.rematch_event_id=NEW.rematch_event_id AND operation.sealed_at_utc IS NULL
      AND operation.connection_id=CONNECTION_ID()
      AND obj.owner_type='contract_signing' AND obj.purpose='final_signed_contract'
      AND obj.subject_reference=operation.case_no AND obj.object_key=NEW.object_key
      AND obj.storage_locator=NEW.storage_locator AND obj.size_bytes=NEW.size_bytes AND obj.content_sha256=NEW.content_sha256
      AND staging.staging_id=NEW.staging_id AND staging.storage_locator=NEW.staging_locator
      AND NEW.object_key LIKE 'signed-archive:%'
      AND JSON_CONTAINS(receipt.result_snapshot,JSON_OBJECT('file_id',NEW.file_id,'target',SUBSTRING(NEW.object_key,16)),'$.files')
  ) THEN
    SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='file must match the original signback archive';
  END IF;
END$$

CREATE TRIGGER `trg_signback_purge_file_update` BEFORE UPDATE ON `contract_signback_purge_files` FOR EACH ROW
BEGIN
  IF OLD.state='removed' OR NEW.state='pending' OR NOT (
    NEW.file_id <=> OLD.file_id AND NEW.rematch_event_id <=> OLD.rematch_event_id AND NEW.object_key <=> OLD.object_key
      AND NEW.storage_locator <=> OLD.storage_locator AND NEW.staging_id <=> OLD.staging_id
      AND NEW.staging_locator <=> OLD.staging_locator AND NEW.size_bytes <=> OLD.size_bytes
      AND NEW.content_sha256 <=> OLD.content_sha256
  ) OR NOT EXISTS (
    SELECT 1 FROM contract_signback_purge_operations operation
    WHERE operation.rematch_event_id=OLD.rematch_event_id AND operation.sealed_at_utc IS NOT NULL
  ) THEN
    SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='only a sealed signback file result can be recorded';
  END IF;
END$$

CREATE TRIGGER `trg_signback_purge_file_delete` BEFORE DELETE ON `contract_signback_purge_files` FOR EACH ROW
  SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='signback purge files cannot be deleted'$$

DROP TRIGGER IF EXISTS `trg_order_contract_completion_receipts_before_delete`$$
CREATE TRIGGER `trg_order_contract_completion_receipts_before_delete` BEFORE DELETE ON `order_contract_completion_apply_receipts` FOR EACH ROW
BEGIN
  IF NOT COALESCE(
    (EXISTS (
      SELECT 1 FROM contract_signback_purge_operations operation
      WHERE operation.rematch_event_id=@contract_signback_purge_event AND operation.case_no=OLD.case_no
        AND operation.connection_id=CONNECTION_ID() AND operation.sealed_at_utc IS NULL
        AND operation.completion_receipt_id=OLD.id
    )) OR
    ((@registry_delete_key IS NOT NULL AND @registry_delete_case IS NOT NULL AND EXISTS(SELECT 1 FROM application_command_claims cmd WHERE cmd.idempotency_key=(CONVERT(@registry_delete_key USING utf8mb4) COLLATE utf8mb4_bin) AND cmd.command_family='registry_delete/v1' AND cmd.aggregate_identity=(CONCAT('case:',CONVERT(@registry_delete_case USING utf8mb4)) COLLATE utf8mb4_bin)) AND NOT EXISTS(SELECT 1 FROM admin_command_receipts receipt WHERE receipt.command_family='registry_delete/v1' AND receipt.idempotency_key=(CONVERT(@registry_delete_key USING utf8mb4) COLLATE utf8mb4_bin))) AND ((OLD.`case_no`=(CONVERT(@registry_delete_case USING utf8mb4) COLLATE utf8mb4_unicode_ci)))),
    FALSE
  ) THEN
    SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT = 'order_contract_completion_apply_receipts cannot be deleted';
  END IF;
END$$

DROP TRIGGER IF EXISTS `trg_order_lifecycle_state_events_before_delete`$$
CREATE TRIGGER `trg_order_lifecycle_state_events_before_delete` BEFORE DELETE ON `order_lifecycle_state_events` FOR EACH ROW
BEGIN
  IF NOT COALESCE(
    (OLD.trigger_event='contract_completed' AND EXISTS (
      SELECT 1 FROM contract_signback_purge_operations operation
      WHERE operation.rematch_event_id=@contract_signback_purge_event AND operation.case_no=OLD.case_no
        AND operation.connection_id=CONNECTION_ID() AND operation.sealed_at_utc IS NULL
        AND operation.completion_lifecycle_id=OLD.id
    )) OR
    ((@registry_delete_key IS NOT NULL AND @registry_delete_case IS NOT NULL AND EXISTS(SELECT 1 FROM application_command_claims cmd WHERE cmd.idempotency_key=(CONVERT(@registry_delete_key USING utf8mb4) COLLATE utf8mb4_bin) AND cmd.command_family='registry_delete/v1' AND cmd.aggregate_identity=(CONCAT('case:',CONVERT(@registry_delete_case USING utf8mb4)) COLLATE utf8mb4_bin)) AND NOT EXISTS(SELECT 1 FROM admin_command_receipts receipt WHERE receipt.command_family='registry_delete/v1' AND receipt.idempotency_key=(CONVERT(@registry_delete_key USING utf8mb4) COLLATE utf8mb4_bin))) AND ((OLD.`case_no`=(CONVERT(@registry_delete_case USING utf8mb4) COLLATE utf8mb4_unicode_ci)))),
    FALSE
  ) THEN
    SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT = 'order_lifecycle_state_events records cannot be deleted';
  END IF;
END$$

DROP TRIGGER IF EXISTS `trg_order_contract_flow_events_before_delete`$$
CREATE TRIGGER `trg_order_contract_flow_events_before_delete` BEFORE DELETE ON `order_contract_flow_events` FOR EACH ROW
BEGIN
  IF NOT COALESCE(
    (OLD.event_type='contract_completed' AND EXISTS (
      SELECT 1 FROM contract_signback_purge_operations operation
      WHERE operation.rematch_event_id=@contract_signback_purge_event AND operation.case_no=OLD.case_no
        AND operation.connection_id=CONNECTION_ID() AND operation.sealed_at_utc IS NULL
        AND operation.completion_id=OLD.id
    )) OR
    ((@registry_delete_key IS NOT NULL AND @registry_delete_case IS NOT NULL AND EXISTS(SELECT 1 FROM application_command_claims cmd WHERE cmd.idempotency_key=(CONVERT(@registry_delete_key USING utf8mb4) COLLATE utf8mb4_bin) AND cmd.command_family='registry_delete/v1' AND cmd.aggregate_identity=(CONCAT('case:',CONVERT(@registry_delete_case USING utf8mb4)) COLLATE utf8mb4_bin)) AND NOT EXISTS(SELECT 1 FROM admin_command_receipts receipt WHERE receipt.command_family='registry_delete/v1' AND receipt.idempotency_key=(CONVERT(@registry_delete_key USING utf8mb4) COLLATE utf8mb4_bin))) AND ((OLD.`case_no`=(CONVERT(@registry_delete_case USING utf8mb4) COLLATE utf8mb4_unicode_ci)))),
    FALSE
  ) THEN
    SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT = 'order_contract_flow_events records cannot be deleted';
  END IF;
END$$

CREATE TRIGGER `trg_signback_archive_receipt_delete` BEFORE DELETE ON `contract_signing_command_receipts` FOR EACH ROW
BEGIN
  IF OLD.command_kind='archive_signed_contract' AND NOT COALESCE(
    EXISTS (
      SELECT 1 FROM contract_signback_purge_operations operation
      WHERE operation.rematch_event_id=@contract_signback_purge_event AND operation.case_no=OLD.case_no
        AND operation.connection_id=CONNECTION_ID() AND operation.sealed_at_utc IS NULL
        AND operation.archive_receipt_id=OLD.id
    ) OR
    ((@registry_delete_key IS NOT NULL AND @registry_delete_case IS NOT NULL AND EXISTS(SELECT 1 FROM application_command_claims cmd WHERE cmd.idempotency_key=(CONVERT(@registry_delete_key USING utf8mb4) COLLATE utf8mb4_bin) AND cmd.command_family='registry_delete/v1' AND cmd.aggregate_identity=(CONCAT('case:',CONVERT(@registry_delete_case USING utf8mb4)) COLLATE utf8mb4_bin)) AND NOT EXISTS(SELECT 1 FROM admin_command_receipts receipt WHERE receipt.command_family='registry_delete/v1' AND receipt.idempotency_key=(CONVERT(@registry_delete_key USING utf8mb4) COLLATE utf8mb4_bin))) AND ((OLD.`case_no`=(CONVERT(@registry_delete_case USING utf8mb4) COLLATE utf8mb4_unicode_ci)))),
    FALSE
  ) THEN
    SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='original signback requires a confirmed rematch or registry deletion';
  END IF;
END$$

CREATE TRIGGER `trg_signback_completion_outbox_delete` BEFORE DELETE ON `orders_domain_outbox` FOR EACH ROW
BEGIN
  IF OLD.intent_type='lifecycle_projection_changed' AND LEFT(OLD.intent_key,19)='contract-completed:' AND NOT COALESCE(
    EXISTS (
      SELECT 1 FROM contract_signback_purge_operations operation
      WHERE operation.rematch_event_id=@contract_signback_purge_event AND operation.case_no=OLD.case_no
        AND operation.connection_id=CONNECTION_ID() AND operation.sealed_at_utc IS NULL
        AND operation.completion_outbox_id=OLD.id
    ) OR
    ((@registry_delete_key IS NOT NULL AND @registry_delete_case IS NOT NULL AND EXISTS(SELECT 1 FROM application_command_claims cmd WHERE cmd.idempotency_key=(CONVERT(@registry_delete_key USING utf8mb4) COLLATE utf8mb4_bin) AND cmd.command_family='registry_delete/v1' AND cmd.aggregate_identity=(CONCAT('case:',CONVERT(@registry_delete_case USING utf8mb4)) COLLATE utf8mb4_bin)) AND NOT EXISTS(SELECT 1 FROM admin_command_receipts receipt WHERE receipt.command_family='registry_delete/v1' AND receipt.idempotency_key=(CONVERT(@registry_delete_key USING utf8mb4) COLLATE utf8mb4_bin))) AND ((OLD.`case_no`=(CONVERT(@registry_delete_case USING utf8mb4) COLLATE utf8mb4_unicode_ci)))),
    FALSE
  ) THEN
    SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='original signback requires a confirmed rematch or registry deletion';
  END IF;
END$$

CREATE TRIGGER `trg_signback_archive_receipt_insert` BEFORE INSERT ON `contract_signing_command_receipts` FOR EACH ROW
BEGIN
  IF NEW.command_kind='archive_signed_contract' AND EXISTS (
    SELECT 1 FROM contract_signback_purge_operations operation
    WHERE operation.case_no=NEW.case_no AND operation.archive_receipt_key=NEW.idempotency_key
      AND operation.sealed_at_utc IS NOT NULL
  ) THEN
    SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='original archive was withdrawn by confirmed rematch';
  END IF;
END$$

DELIMITER ;
