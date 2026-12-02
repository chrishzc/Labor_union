-- Extend confirmed-rematch cleanup to legacy signed returns and final documents.
-- Keep the applied 1089 operation and archive-file contracts intact.
CREATE TABLE IF NOT EXISTS `contract_signback_purge_extra_files` (
  `rematch_event_id` bigint unsigned NOT NULL,
  `source_kind` enum('legacy_return','final_document') COLLATE utf8mb4_unicode_ci NOT NULL,
  `source_document_id` bigint unsigned NOT NULL,
  `storage_object_id` bigint unsigned NOT NULL,
  `file_id` varchar(64) COLLATE utf8mb4_unicode_ci NOT NULL,
  `object_key` varchar(500) COLLATE utf8mb4_unicode_ci NOT NULL,
  `storage_locator` varchar(500) COLLATE utf8mb4_unicode_ci NOT NULL,
  `staging_id` varchar(64) COLLATE utf8mb4_unicode_ci DEFAULT NULL,
  `staging_locator` varchar(500) COLLATE utf8mb4_unicode_ci DEFAULT NULL,
  `size_bytes` bigint unsigned NOT NULL,
  `content_sha256` char(64) COLLATE utf8mb4_unicode_ci NOT NULL,
  `legacy_receipt_keys` json NOT NULL,
  `state` enum('pending','removed','failed') COLLATE utf8mb4_unicode_ci NOT NULL DEFAULT 'pending',
  `outcome_code` varchar(80) COLLATE utf8mb4_unicode_ci DEFAULT NULL,
  `finished_at_utc` datetime(6) DEFAULT NULL,
  PRIMARY KEY (`file_id`),
  KEY `idx_signback_extra_operation` (`rematch_event_id`,`file_id`),
  KEY `idx_signback_extra_state` (`state`,`rematch_event_id`,`file_id`),
  KEY `idx_signback_extra_document` (`source_kind`,`source_document_id`,`rematch_event_id`),
  CONSTRAINT `fk_signback_extra_operation` FOREIGN KEY (`rematch_event_id`) REFERENCES `contract_signback_purge_operations` (`rematch_event_id`) ON DELETE RESTRICT ON UPDATE RESTRICT,
  CONSTRAINT `chk_signback_extra_digest` CHECK (regexp_like(`content_sha256`,'^[0-9a-f]{64}$','c') AND `size_bytes`>0),
  CONSTRAINT `chk_signback_extra_source` CHECK (
    JSON_TYPE(`legacy_receipt_keys`)='ARRAY' AND (
      (`source_kind`='legacy_return' AND `staging_id` IS NULL AND `staging_locator` IS NULL)
      OR (`source_kind`='final_document' AND `staging_id` IS NOT NULL AND `staging_locator` IS NOT NULL AND JSON_LENGTH(`legacy_receipt_keys`)=0)
    )
  ),
  CONSTRAINT `chk_signback_extra_state` CHECK ((`state`='pending' AND `outcome_code` IS NULL AND `finished_at_utc` IS NULL) OR (`state` IN ('removed','failed') AND `outcome_code` IS NOT NULL AND `finished_at_utc` IS NOT NULL))
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;

DELIMITER $$

CREATE TRIGGER `trg_signback_extra_file_insert` BEFORE INSERT ON `contract_signback_purge_extra_files` FOR EACH ROW
BEGIN
  IF NEW.state <> 'pending' OR NOT EXISTS (
    SELECT 1 FROM contract_signback_purge_operations operation
    WHERE operation.rematch_event_id=NEW.rematch_event_id AND operation.sealed_at_utc IS NULL
      AND operation.connection_id=CONNECTION_ID()
      AND (
        (NEW.source_kind='legacy_return' AND EXISTS (
          SELECT 1 FROM contract_document_versions document
          JOIN media_assets asset ON asset.id=document.media_asset_id
          WHERE document.id=NEW.source_document_id AND CAST(document.case_no AS BINARY)=CAST(operation.case_no AS BINARY)
            AND document.document_role='signed_return'
            AND asset.id=NEW.storage_object_id AND asset.category='contract' AND asset.storage_provider='local'
            AND asset.owner_type='contract_signing' AND CAST(asset.owner_id AS BINARY)=CAST(operation.case_no AS BINARY)
            AND NEW.file_id=CONCAT('legacy:',document.id)
            AND CAST(NEW.object_key AS BINARY)=CAST(asset.storage_key AS BINARY)
            AND CAST(NEW.storage_locator AS BINARY)=CAST(asset.storage_key AS BINARY)
            AND NEW.size_bytes=asset.file_size AND CAST(NEW.content_sha256 AS BINARY)=CAST(asset.sha256 AS BINARY)
            AND JSON_LENGTH(NEW.legacy_receipt_keys)=(
              SELECT COUNT(*) FROM contract_signing_command_receipts receipt
              LEFT JOIN contract_signing_events event ON event.id=receipt.signing_event_id
                AND CAST(event.case_no AS BINARY)=CAST(operation.case_no AS BINARY) AND event.event_type='signed_received'
              WHERE CAST(receipt.case_no AS BINARY)=CAST(operation.case_no AS BINARY)
                AND (receipt.document_version_id=document.id OR event.document_version_id=document.id)
            )
            AND NOT EXISTS (
              SELECT 1 FROM contract_signing_command_receipts receipt
              LEFT JOIN contract_signing_events event ON event.id=receipt.signing_event_id
                AND CAST(event.case_no AS BINARY)=CAST(operation.case_no AS BINARY) AND event.event_type='signed_received'
              WHERE CAST(receipt.case_no AS BINARY)=CAST(operation.case_no AS BINARY)
                AND (receipt.document_version_id=document.id OR event.document_version_id=document.id)
                AND NOT JSON_CONTAINS(NEW.legacy_receipt_keys,JSON_QUOTE(receipt.idempotency_key))
            )
        ))
        OR (NEW.source_kind='final_document' AND EXISTS (
          SELECT 1 FROM contract_final_document_versions document
          JOIN contract_external_signing_sessions session ON session.id=document.external_signing_session_id
          JOIN controlled_file_objects obj ON obj.id=NEW.storage_object_id
          JOIN controlled_file_staging_objects staging ON staging.id=obj.source_staging_id
          WHERE document.id=NEW.source_document_id AND CAST(document.case_no AS BINARY)=CAST(operation.case_no AS BINARY)
            AND CAST(session.active_case_key AS BINARY)=CAST(operation.case_no AS BINARY)
            AND obj.owner_type='contract_signing' AND obj.purpose='final_signed_contract'
            AND CAST(obj.subject_reference AS BINARY)=CAST(operation.case_no AS BINARY) AND CAST(obj.opaque_object_id AS BINARY)=CAST(NEW.file_id AS BINARY)
            AND CAST(obj.object_key AS BINARY)=CAST(NEW.object_key AS BINARY)
            AND CAST(obj.storage_locator AS BINARY)=CAST(NEW.storage_locator AS BINARY)
            AND obj.size_bytes=NEW.size_bytes AND CAST(obj.content_sha256 AS BINARY)=CAST(NEW.content_sha256 AS BINARY)
            AND CAST(staging.staging_id AS BINARY)=CAST(NEW.staging_id AS BINARY) AND CAST(staging.storage_locator AS BINARY)=CAST(NEW.staging_locator AS BINARY)
            AND CAST(staging.owner_type AS BINARY)=CAST(obj.owner_type AS BINARY) AND CAST(staging.purpose AS BINARY)=CAST(obj.purpose AS BINARY) AND CAST(staging.subject_reference AS BINARY)=CAST(obj.subject_reference AS BINARY)
            AND CAST(staging.object_key AS BINARY)=CAST(obj.object_key AS BINARY)
            AND staging.size_bytes=obj.size_bytes AND CAST(staging.content_sha256 AS BINARY)=CAST(obj.content_sha256 AS BINARY)
            AND (
              (document.controlled_file_object_id=obj.id AND CAST(obj.object_key AS BINARY)=CAST('final-signed-contract' AS BINARY)
                AND document.size_bytes=obj.size_bytes AND CAST(document.content_sha256 AS BINARY)=CAST(obj.content_sha256 AS BINARY))
              OR EXISTS (
                SELECT 1 FROM contract_external_signing_receipts receipt
                JOIN JSON_TABLE(receipt.result_snapshot, '$.documents[*]' COLUMNS (
                  member_file_id VARCHAR(64) PATH '$.controlled_file_id',
                  member_scope VARCHAR(16) PATH '$.scope',
                  member_segment BIGINT PATH '$.matching_segment_id',
                  member_document BIGINT PATH '$.document_version_id'
                )) receipt_member ON CAST(receipt_member.member_file_id AS BINARY)=CAST(obj.opaque_object_id AS BINARY)
                WHERE receipt.final_document_version_id=document.id
                  AND receipt.external_signing_session_id=session.id AND receipt.command_type='apply_final_signed_contract'
                  AND CAST(JSON_UNQUOTE(JSON_EXTRACT(receipt.result_snapshot,'$.session_id')) AS BINARY)=CAST(session.external_signing_session_id AS BINARY)
                  AND CAST(JSON_UNQUOTE(JSON_EXTRACT(receipt.result_snapshot,'$.document.case_no')) AS BINARY)=CAST(operation.case_no AS BINARY)
                  AND CAST(JSON_UNQUOTE(JSON_EXTRACT(receipt.result_snapshot,'$.document.final_document_id')) AS BINARY)=CAST(document.final_document_id AS BINARY)
                  AND receipt_member.member_document>0
                  AND ((receipt_member.member_scope='client' AND receipt_member.member_segment IS NULL)
                    OR (receipt_member.member_scope='staff' AND receipt_member.member_segment>0))
                  AND CAST(obj.object_key AS BINARY)=CAST(CONCAT('signed-contract:',session.external_signing_session_id,':',
                    IF(receipt_member.member_scope='client','client',CONCAT('staff:',receipt_member.member_segment)),
                    ':v',receipt_member.member_document) AS BINARY)
              )
            )
        ))
      )
  ) THEN
    SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='file must match an original signback source';
  END IF;
END$$

CREATE TRIGGER `trg_signback_extra_file_update` BEFORE UPDATE ON `contract_signback_purge_extra_files` FOR EACH ROW
BEGIN
  IF OLD.state='removed' OR NEW.state='pending' OR NOT (
    NEW.rematch_event_id <=> OLD.rematch_event_id AND NEW.source_kind <=> OLD.source_kind
    AND NEW.source_document_id <=> OLD.source_document_id AND NEW.storage_object_id <=> OLD.storage_object_id
    AND CAST(NEW.file_id AS BINARY) <=> CAST(OLD.file_id AS BINARY)
    AND CAST(NEW.object_key AS BINARY) <=> CAST(OLD.object_key AS BINARY)
    AND CAST(NEW.storage_locator AS BINARY) <=> CAST(OLD.storage_locator AS BINARY)
    AND CAST(NEW.staging_id AS BINARY) <=> CAST(OLD.staging_id AS BINARY)
    AND CAST(NEW.staging_locator AS BINARY) <=> CAST(OLD.staging_locator AS BINARY)
    AND NEW.size_bytes <=> OLD.size_bytes AND CAST(NEW.content_sha256 AS BINARY) <=> CAST(OLD.content_sha256 AS BINARY)
    AND NEW.legacy_receipt_keys <=> OLD.legacy_receipt_keys
  ) OR NOT EXISTS (
    SELECT 1 FROM contract_signback_purge_operations operation
    WHERE operation.rematch_event_id=OLD.rematch_event_id AND operation.sealed_at_utc IS NOT NULL
  ) THEN
    SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='only a sealed signback file result can be recorded';
  END IF;
END$$

CREATE TRIGGER `trg_signback_extra_file_delete` BEFORE DELETE ON `contract_signback_purge_extra_files` FOR EACH ROW
  SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='signback purge files cannot be deleted'$$

CREATE TRIGGER `trg_signback_extra_seal` BEFORE UPDATE ON `contract_signback_purge_operations` FOR EACH ROW
BEGIN
  IF EXISTS (
    SELECT 1 FROM contract_signback_purge_extra_files file
    JOIN contract_document_versions document ON document.id=file.source_document_id
    WHERE file.rematch_event_id=OLD.rematch_event_id AND file.source_kind='legacy_return'
  ) OR EXISTS (
    SELECT 1 FROM contract_signback_purge_extra_files file
    JOIN contract_final_document_versions document ON document.id=file.source_document_id
    WHERE file.rematch_event_id=OLD.rematch_event_id AND file.source_kind='final_document'
  ) THEN
    SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='original signback rows must be withdrawn before sealing';
  END IF;
END$$

CREATE TRIGGER `trg_signback_extra_receipt_insert` BEFORE INSERT ON `contract_signing_command_receipts` FOR EACH ROW
BEGIN
  IF EXISTS (
    SELECT 1 FROM contract_signback_purge_operations operation
    JOIN contract_signback_purge_extra_files file ON file.rematch_event_id=operation.rematch_event_id
    WHERE CAST(operation.case_no AS BINARY)=CAST(NEW.case_no AS BINARY) AND operation.sealed_at_utc IS NOT NULL AND file.source_kind='legacy_return'
      AND JSON_CONTAINS(file.legacy_receipt_keys,JSON_QUOTE(NEW.idempotency_key))
  ) THEN
    SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='original return was withdrawn by confirmed rematch';
  END IF;
END$$

DROP TRIGGER IF EXISTS `trg_contract_document_versions_before_update`$$
CREATE TRIGGER `trg_contract_document_versions_before_update` BEFORE UPDATE ON `contract_document_versions` FOR EACH ROW
BEGIN
  IF NOT (
    OLD.replaces_document_version_id IS NOT NULL AND NEW.replaces_document_version_id IS NULL
    AND OLD.id <=> NEW.id AND CAST(OLD.case_no AS BINARY) <=> CAST(NEW.case_no AS BINARY)
    AND OLD.document_scope <=> NEW.document_scope AND OLD.document_role <=> NEW.document_role
    AND OLD.matching_plan_id <=> NEW.matching_plan_id AND OLD.matching_segment_id <=> NEW.matching_segment_id
    AND CAST(OLD.document_target_key AS BINARY) <=> CAST(NEW.document_target_key AS BINARY)
    AND OLD.source_document_version_id <=> NEW.source_document_version_id
    AND CAST(OLD.template_key AS BINARY) <=> CAST(NEW.template_key AS BINARY)
    AND CAST(OLD.template_sha256 AS BINARY) <=> CAST(NEW.template_sha256 AS BINARY)
    AND CAST(OLD.mapping_sha256 AS BINARY) <=> CAST(NEW.mapping_sha256 AS BINARY)
    AND CAST(OLD.facts_snapshot_sha256 AS BINARY) <=> CAST(NEW.facts_snapshot_sha256 AS BINARY)
    AND OLD.media_asset_id <=> NEW.media_asset_id AND OLD.version_number <=> NEW.version_number
    AND CAST(OLD.created_by AS BINARY) <=> CAST(NEW.created_by AS BINARY) AND OLD.created_at <=> NEW.created_at
    AND EXISTS (
      SELECT 1 FROM contract_signback_purge_operations operation
      JOIN contract_signback_purge_extra_files file ON file.rematch_event_id=operation.rematch_event_id
      WHERE operation.rematch_event_id=@contract_signback_purge_event AND CAST(operation.case_no AS BINARY)=CAST(OLD.case_no AS BINARY)
        AND operation.connection_id=CONNECTION_ID() AND operation.sealed_at_utc IS NULL
        AND file.source_kind='legacy_return' AND file.source_document_id=OLD.replaces_document_version_id
    )
  ) THEN
    SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='contract_document_versions records cannot be updated';
  END IF;
END$$

-- Preserve the registry-delete branch from 1080 in each replacement guard.
DROP TRIGGER IF EXISTS `trg_contract_document_versions_before_delete`$$
CREATE TRIGGER `trg_contract_document_versions_before_delete` BEFORE DELETE ON `contract_document_versions` FOR EACH ROW
BEGIN
  IF NOT COALESCE(
  EXISTS (
    SELECT 1 FROM contract_signback_purge_operations operation
    JOIN contract_signback_purge_extra_files file ON file.rematch_event_id=operation.rematch_event_id
    WHERE operation.rematch_event_id=@contract_signback_purge_event
      AND operation.connection_id=CONNECTION_ID() AND operation.sealed_at_utc IS NULL
      AND CAST(operation.case_no AS BINARY)=CAST(OLD.case_no AS BINARY) AND file.source_kind='legacy_return'
      AND OLD.document_role='signed_return' AND file.source_document_id=OLD.id
      AND file.storage_object_id=OLD.media_asset_id
  ) OR
    ((@registry_delete_key IS NOT NULL AND @registry_delete_case IS NOT NULL AND EXISTS(SELECT 1 FROM application_command_claims cmd WHERE cmd.idempotency_key=(CONVERT(@registry_delete_key USING utf8mb4) COLLATE utf8mb4_bin) AND cmd.command_family='registry_delete/v1' AND cmd.aggregate_identity=(CONCAT('case:',CONVERT(@registry_delete_case USING utf8mb4)) COLLATE utf8mb4_bin)) AND NOT EXISTS(SELECT 1 FROM admin_command_receipts receipt WHERE receipt.command_family='registry_delete/v1' AND receipt.idempotency_key=(CONVERT(@registry_delete_key USING utf8mb4) COLLATE utf8mb4_bin))) AND ((OLD.`case_no`=(CONVERT(@registry_delete_case USING utf8mb4) COLLATE utf8mb4_unicode_ci)))), FALSE
  ) THEN
    SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT = 'contract_document_versions records cannot be deleted';
  END IF;
END$$

DROP TRIGGER IF EXISTS `trg_contract_signing_events_before_delete`$$
CREATE TRIGGER `trg_contract_signing_events_before_delete` BEFORE DELETE ON `contract_signing_events` FOR EACH ROW
BEGIN
  IF NOT COALESCE(
  EXISTS (
    SELECT 1 FROM contract_signback_purge_operations operation
    JOIN contract_signback_purge_extra_files file ON file.rematch_event_id=operation.rematch_event_id
    WHERE operation.rematch_event_id=@contract_signback_purge_event
      AND operation.connection_id=CONNECTION_ID() AND operation.sealed_at_utc IS NULL
      AND CAST(operation.case_no AS BINARY)=CAST(OLD.case_no AS BINARY) AND file.source_kind='legacy_return'
      AND OLD.event_type='signed_received' AND file.source_document_id=OLD.document_version_id
  ) OR
    ((@registry_delete_key IS NOT NULL AND @registry_delete_case IS NOT NULL AND EXISTS(SELECT 1 FROM application_command_claims cmd WHERE cmd.idempotency_key=(CONVERT(@registry_delete_key USING utf8mb4) COLLATE utf8mb4_bin) AND cmd.command_family='registry_delete/v1' AND cmd.aggregate_identity=(CONCAT('case:',CONVERT(@registry_delete_case USING utf8mb4)) COLLATE utf8mb4_bin)) AND NOT EXISTS(SELECT 1 FROM admin_command_receipts receipt WHERE receipt.command_family='registry_delete/v1' AND receipt.idempotency_key=(CONVERT(@registry_delete_key USING utf8mb4) COLLATE utf8mb4_bin))) AND ((OLD.`case_no`=(CONVERT(@registry_delete_case USING utf8mb4) COLLATE utf8mb4_unicode_ci)))), FALSE
  ) THEN
    SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT = 'contract_signing_events records cannot be deleted';
  END IF;
END$$

DROP TRIGGER IF EXISTS `trg_contract_external_reports_before_delete`$$
CREATE TRIGGER `trg_contract_external_reports_before_delete` BEFORE DELETE ON `contract_external_completion_reports` FOR EACH ROW
BEGIN
  IF NOT COALESCE(
  EXISTS (
    SELECT 1 FROM contract_signback_purge_operations operation
    JOIN contract_signback_purge_extra_files file ON file.rematch_event_id=operation.rematch_event_id
    WHERE operation.rematch_event_id=@contract_signback_purge_event
      AND operation.connection_id=CONNECTION_ID() AND operation.sealed_at_utc IS NULL
      AND CAST(operation.case_no AS BINARY)=CAST(OLD.case_no AS BINARY) AND file.source_kind='legacy_return'
      AND file.source_document_id=OLD.document_version_id
  ) OR
    ((@registry_delete_key IS NOT NULL AND @registry_delete_case IS NOT NULL AND EXISTS(SELECT 1 FROM application_command_claims cmd WHERE cmd.idempotency_key=(CONVERT(@registry_delete_key USING utf8mb4) COLLATE utf8mb4_bin) AND cmd.command_family='registry_delete/v1' AND cmd.aggregate_identity=(CONCAT('case:',CONVERT(@registry_delete_case USING utf8mb4)) COLLATE utf8mb4_bin)) AND NOT EXISTS(SELECT 1 FROM admin_command_receipts receipt WHERE receipt.command_family='registry_delete/v1' AND receipt.idempotency_key=(CONVERT(@registry_delete_key USING utf8mb4) COLLATE utf8mb4_bin))) AND ((OLD.`case_no`=(CONVERT(@registry_delete_case USING utf8mb4) COLLATE utf8mb4_unicode_ci)))), FALSE
  ) THEN
    SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT = 'contract_external_completion_reports records cannot be deleted';
  END IF;
END$$

DROP TRIGGER IF EXISTS `trg_contract_final_documents_before_delete`$$
CREATE TRIGGER `trg_contract_final_documents_before_delete` BEFORE DELETE ON `contract_final_document_versions` FOR EACH ROW
BEGIN
  IF NOT COALESCE(
  EXISTS (
    SELECT 1 FROM contract_signback_purge_operations operation
    JOIN contract_signback_purge_extra_files file ON file.rematch_event_id=operation.rematch_event_id
    WHERE operation.rematch_event_id=@contract_signback_purge_event
      AND operation.connection_id=CONNECTION_ID() AND operation.sealed_at_utc IS NULL
      AND CAST(operation.case_no AS BINARY)=CAST(OLD.case_no AS BINARY) AND file.source_kind='final_document'
      AND file.source_document_id=OLD.id AND file.storage_object_id=OLD.controlled_file_object_id
  ) OR
    ((@registry_delete_key IS NOT NULL AND @registry_delete_case IS NOT NULL AND EXISTS(SELECT 1 FROM application_command_claims cmd WHERE cmd.idempotency_key=(CONVERT(@registry_delete_key USING utf8mb4) COLLATE utf8mb4_bin) AND cmd.command_family='registry_delete/v1' AND cmd.aggregate_identity=(CONCAT('case:',CONVERT(@registry_delete_case USING utf8mb4)) COLLATE utf8mb4_bin)) AND NOT EXISTS(SELECT 1 FROM admin_command_receipts receipt WHERE receipt.command_family='registry_delete/v1' AND receipt.idempotency_key=(CONVERT(@registry_delete_key USING utf8mb4) COLLATE utf8mb4_bin))) AND ((OLD.`case_no`=(CONVERT(@registry_delete_case USING utf8mb4) COLLATE utf8mb4_unicode_ci)))), FALSE
  ) THEN
    SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT = 'contract_final_document_versions records cannot be deleted';
  END IF;
END$$

DROP TRIGGER IF EXISTS `trg_contract_external_receipts_before_delete`$$
CREATE TRIGGER `trg_contract_external_receipts_before_delete` BEFORE DELETE ON `contract_external_signing_receipts` FOR EACH ROW
BEGIN
  IF NOT COALESCE(
  EXISTS (
    SELECT 1 FROM contract_signback_purge_operations operation
    JOIN contract_signback_purge_extra_files file ON file.rematch_event_id=operation.rematch_event_id
    JOIN contract_external_completion_reports report ON report.id=OLD.completion_report_id AND report.external_signing_session_id=OLD.external_signing_session_id
    WHERE operation.rematch_event_id=@contract_signback_purge_event
      AND operation.connection_id=CONNECTION_ID() AND operation.sealed_at_utc IS NULL
      AND CAST(operation.case_no AS BINARY)=CAST(report.case_no AS BINARY) AND file.source_kind='legacy_return'
      AND file.source_document_id=report.document_version_id
  ) OR
  EXISTS (
    SELECT 1 FROM contract_signback_purge_operations operation
    JOIN contract_signback_purge_extra_files file ON file.rematch_event_id=operation.rematch_event_id
    JOIN contract_final_document_versions document ON document.id=OLD.final_document_version_id AND document.external_signing_session_id=OLD.external_signing_session_id
    WHERE operation.rematch_event_id=@contract_signback_purge_event
      AND operation.connection_id=CONNECTION_ID() AND operation.sealed_at_utc IS NULL
      AND CAST(operation.case_no AS BINARY)=CAST(document.case_no AS BINARY) AND file.source_kind='final_document'
      AND OLD.command_type='apply_final_signed_contract' AND file.source_document_id=document.id
      AND file.storage_object_id=document.controlled_file_object_id
      AND NOT EXISTS (
        SELECT 1 FROM JSON_TABLE(OLD.result_snapshot, '$.documents[*]' COLUMNS (
          member_file_id VARCHAR(64) PATH '$.controlled_file_id'
        )) receipt_member
        WHERE NOT EXISTS (
          SELECT 1 FROM contract_signback_purge_extra_files member_file
          WHERE member_file.rematch_event_id=operation.rematch_event_id AND member_file.source_kind='final_document'
            AND member_file.source_document_id=document.id
            AND CAST(member_file.file_id AS BINARY)=CAST(receipt_member.member_file_id AS BINARY)
        )
      )
  ) OR
    ((@registry_delete_key IS NOT NULL AND @registry_delete_case IS NOT NULL AND EXISTS(SELECT 1 FROM application_command_claims cmd WHERE cmd.idempotency_key=(CONVERT(@registry_delete_key USING utf8mb4) COLLATE utf8mb4_bin) AND cmd.command_family='registry_delete/v1' AND cmd.aggregate_identity=(CONCAT('case:',CONVERT(@registry_delete_case USING utf8mb4)) COLLATE utf8mb4_bin)) AND NOT EXISTS(SELECT 1 FROM admin_command_receipts receipt WHERE receipt.command_family='registry_delete/v1' AND receipt.idempotency_key=(CONVERT(@registry_delete_key USING utf8mb4) COLLATE utf8mb4_bin))) AND ((EXISTS(SELECT 1 FROM `contract_final_document_versions` r103 WHERE ((r103.`case_no`=(CONVERT(@registry_delete_case USING utf8mb4) COLLATE utf8mb4_unicode_ci))) AND OLD.`final_document_version_id`=r103.`id`) OR EXISTS(SELECT 1 FROM `contract_external_completion_reports` r100 WHERE ((r100.`case_no`=(CONVERT(@registry_delete_case USING utf8mb4) COLLATE utf8mb4_unicode_ci))) AND OLD.`completion_report_id`=r100.`id`) OR EXISTS(SELECT 1 FROM `contract_external_signing_sessions` r102 WHERE ((r102.`case_no`=(CONVERT(@registry_delete_case USING utf8mb4) COLLATE utf8mb4_unicode_ci))) AND OLD.`external_signing_session_id`=r102.`id`)))), FALSE
  ) THEN
    SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT = 'contract_external_signing_receipts records cannot be deleted';
  END IF;
END$$

DELIMITER ;
