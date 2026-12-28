"""
File: orders_stage_projection_repository.py
Description: 依 Orders canonical lifecycle scope，以單一 bounded SQL 讀取七階段根事實。
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime, timezone
import re
from typing import Any

from domains.orders.lifecycle import OrderLifecycleScope, OrderLifecycleStatus
from infrastructure.mysql.client_reminder_collection import (
    reminder_subsidy_candidate_sql,
)
from infrastructure.mysql.replacement_matching_query import r04_successor_continuation_sql
from infrastructure.mysql.deposit_gate_override_sql import deposit_gate_override_active_sql, deposit_gate_override_at_sql
from infrastructure.mysql.root_obligation_settlement import root_obligation_is_open_sql
from subsystems.orders.stage_projection_query import MAXIMUM_PAGE_SIZE


# MySQL's UTC clock plus Taiwan's fixed UTC+8 offset is independent of the
# server session timezone. Keep the bounded projection's parameter contract.
_REPLACEMENT_SUCCESSOR_JOIN_SQL = f"""
  LEFT JOIN scheduling_generations replacement_current
    ON replacement_current.id=scheduling.effective_generation_id
   AND replacement_current.case_no=o.case_no
  LEFT JOIN (
       SELECT successor.case_no, successor.replacement_generation_id,
              successor.resume_step, successor.scenario,
              event.id AS event_id, event.created_at AS event_created_at,
              anchor.generation_number AS anchor_number,
              anchor.resulting_aggregate_version AS anchor_version
         FROM scheduling_service_before_replacement_successors successor
         JOIN scheduling_service_before_replacement_events event
           ON event.id=successor.replacement_event_id AND event.case_no=successor.case_no
          AND event.scenario=successor.scenario
          AND event.replacement_generation_id=successor.replacement_generation_id
         JOIN scheduling_generations anchor
           ON anchor.id=event.replacement_generation_id AND anchor.case_no=event.case_no
          AND anchor.resulting_aggregate_version=event.resulting_aggregate_version
          AND anchor.generation_number=event.resulting_generation_version
         JOIN scheduling_service_before_replacement_receipts receipt
           ON receipt.replacement_event_id=event.id AND receipt.case_no=event.case_no
         JOIN (
              SELECT case_no, MAX(id) AS successor_id
                FROM scheduling_service_before_replacement_successors
               GROUP BY case_no
         ) latest_replacement
           ON latest_replacement.case_no=successor.case_no
          AND latest_replacement.successor_id=successor.id
  ) replacement
    ON replacement.case_no = o.case_no
   AND (
       (replacement.scenario<>'R-04'
        AND replacement.replacement_generation_id = scheduling.effective_generation_id)
       OR (replacement.scenario='R-04' AND
           {r04_successor_continuation_sql(
               order_alias="o", aggregate_alias="scheduling", generation_alias="replacement_current",
               anchor_id="replacement.replacement_generation_id", anchor_number="replacement.anchor_number",
               anchor_version="replacement.anchor_version", event_time="replacement.event_created_at",
               event_id="replacement.event_id", as_of_date="DATE(UTC_TIMESTAMP() + INTERVAL 8 HOUR)",
           )})
   )
"""


_PAGE_SQL = f"""
SELECT o.case_no,
       o.status AS lifecycle_status,
       replacement.resume_step AS replacement_resume_step,
       o.lifecycle_version AS order_version,
       o.updated_at AS order_updated_at,
       import_fact.import_receipt_id,
       import_fact.import_created_at,
       bootstrap_fact.bootstrap_event_id,
       bootstrap_fact.bootstrap_created_at,
       CASE WHEN o.start_date IS NOT NULL
                  AND o.service_days > 0
                  AND o.service_hours_per_day > 0
                  AND o.floor_fee IS NOT NULL
                  AND o.service_start_time IS NOT NULL
                  AND o.service_end_time IS NOT NULL
                  AND o.service_end_day_offset IN (0, 1)
            THEN 1 ELSE 0 END AS imported_terms_complete,
       CASE WHEN o.start_date IS NULL THEN 1 ELSE 0 END AS intake_start_date_missing,
       CASE WHEN o.service_days IS NULL OR o.service_days <= 0
            THEN 1 ELSE 0 END AS intake_service_days_missing,
       CASE WHEN o.service_hours_per_day IS NULL OR o.service_hours_per_day <= 0
                  OR o.service_start_time IS NULL OR o.service_end_time IS NULL
                  OR o.service_end_day_offset IS NULL OR o.service_end_day_offset NOT IN (0, 1)
            THEN 1 ELSE 0 END AS intake_service_time_missing,
       CASE WHEN o.floor_fee IS NULL THEN 1 ELSE 0 END AS intake_floor_fee_missing,
       historical_binding_generation.receipt_id AS historical_binding_receipt_id,
       historical_binding_generation.created_at AS historical_binding_at,
       COALESCE(historical_binding.bound_staff_count, 0) AS historical_bound_staff_count,
       terms_fact.terms_event_id,
       terms_fact.terms_version,
       terms_fact.terms_created_at,
       candidate_pool.pool_id AS candidate_pool_id,
       candidate_pool.pool_created_at AS candidate_pool_created_at,
       COALESCE(candidate_pool.candidate_count, 0) AS candidate_pool_candidate_count,
       COALESCE(candidate_pool.contacted_count, 0) AS candidate_pool_contacted_count,
       candidate_pool.contacted_at AS candidate_pool_contacted_at,
       COALESCE(candidate_pool.replied_count, 0) AS candidate_pool_replied_count,
       COALESCE(candidate_pool.willing_count, 0) AS candidate_pool_willing_count,
       candidate_pool.replied_at AS candidate_pool_replied_at,
       plan.id AS matching_plan_id,
       plan.version AS matching_plan_version,
       plan.status AS matching_plan_status,
       plan.created_at AS matching_created_at,
       customer_response.response_value AS matching_customer_decision,
       customer_response.occurred_at_utc AS matching_customer_decision_at,
       COALESCE(response_fact.unwilling_count, 0) AS matching_unwilling_count,
       waiting_deposit_lock.id AS waiting_deposit_lock_id,
       waiting_deposit_lock.created_at AS waiting_deposit_lock_created_at,
       GREATEST(COALESCE(willingness.willingness_count, 0), COALESCE(communication.contact_attempt_count, 0), COALESCE(response_fact.replied_count, 0)) AS willingness_contact_attempt_count,
       GREATEST(COALESCE(willingness.willingness_count, 0), COALESCE(communication.contact_sent_count, 0), COALESCE(response_fact.replied_count, 0)) AS willingness_count,
       GREATEST(COALESCE(willingness.willingness_replied_count, 0), COALESCE(response_fact.replied_count, 0)) AS willingness_replied_count,
       GREATEST(COALESCE(willingness.willingness_accepted_count, 0), COALESCE(response_fact.willing_count, 0)) AS willingness_accepted_count,
       COALESCE(GREATEST(willingness.willingness_contacted_at, communication.contact_sent_at), willingness.willingness_contacted_at, communication.contact_sent_at) AS willingness_contacted_at,
       COALESCE(GREATEST(willingness.willingness_replied_at, response_fact.replied_at), willingness.willingness_replied_at, response_fact.replied_at) AS willingness_replied_at,
       GREATEST(COALESCE(willingness.resume_sent_count, 0), COALESCE(communication.resume_attempt_count, 0), COALESCE(manual_profile.resume_sent_count, 0)) AS resume_attempt_count,
       GREATEST(COALESCE(willingness.resume_sent_count, 0), COALESCE(communication.resume_sent_count, 0), COALESCE(manual_profile.resume_sent_count, 0)) AS resume_sent_count,
       COALESCE(GREATEST(willingness.resume_sent_at, communication.resume_sent_at, manual_profile.resume_sent_at), willingness.resume_sent_at, communication.resume_sent_at, manual_profile.resume_sent_at) AS resume_sent_at,
       COALESCE(segment_fact.matching_segment_count, 0) AS matching_segment_count,
       COALESCE(contract_document_fact.staff_contract_document_count, 0) AS staff_contract_document_count,
       COALESCE(signing.staff_contract_sent_count, 0) AS staff_contract_sent_count,
       signing.staff_contract_sent_at,
       COALESCE(signing.staff_contract_signed_count, 0) AS staff_contract_signed_count,
       signing.staff_contract_signed_at,
       COALESCE(signing.client_contract_sent_count, 0) AS client_contract_sent_count,
       signing.client_contract_sent_at,
       COALESCE(signing.client_contract_signed_count, 0) AS client_contract_signed_count,
       signing.client_contract_signed_at,
       external_session.external_signing_session_id,
       external_session.aggregate_version AS external_signing_status_version,
       external_session.created_at_utc AS external_signing_handoff_at,
       COALESCE(final_contract.final_document_id, signed_archive.archive_id) AS final_contract_document_id,
       COALESCE(final_contract.created_at_utc, signed_archive.archived_at) AS final_contract_completed_at,
       contract_fact.contract_event_id,
       contract_fact.contract_created_at,
       finance.aggregate_version AS finance_version,
       COALESCE(deposit_fact.deposit_obligation_count, 0) AS deposit_obligation_count,
       COALESCE(deposit_fact.deposit_open_count, 0) AS deposit_open_count,
       deposit_fact.deposit_updated_at,
       {deposit_gate_override_active_sql('payment_terms_event')} AS deposit_gate_override_active,
       {deposit_gate_override_at_sql('payment_terms_event')} AS deposit_gate_override_at,
       confirmed.id AS confirmed_version_id,
       confirmed.version AS confirmed_version,
       confirmed.confirmed_at_utc AS confirmed_at,
       scheduling.aggregate_version AS scheduling_version,
       COALESCE(assignments.assignment_count, 0) AS assignment_count,
       COALESCE(assignments.assignment_active_count, 0) AS assignment_active_count,
       COALESCE(assignments.assignment_completed_count, 0) AS assignment_completed_count,
       assignments.assignment_updated_at,
       assignments.assignment_first_service_date,
       assignments.assignment_last_service_date,
       TIME_TO_SEC(o.service_start_time) AS service_start_seconds,
       TIME_TO_SEC(o.service_end_time) AS service_end_seconds,
       o.service_end_day_offset,
       CONCAT('orders-auto-completion-receipt:', completion_fact.receipt_id) AS service_completion_identity,
       UNIX_TIMESTAMP(completion_fact.completed_at) AS service_completed_at,
       COALESCE(client_fact.client_obligation_count, 0)
           + COALESCE(client_recovery.open_count, 0) AS client_obligation_count,
       COALESCE(client_fact.client_open_count, 0)
           + COALESCE(client_recovery.open_count, 0) AS client_open_count,
       COALESCE(client_fact.client_open_refund_count, 0) AS client_open_refund_count,
       EXISTS (
           SELECT 1
             FROM client_over_refund_recoveries subsidy_recovery
            WHERE subsidy_recovery.case_no = o.case_no
              AND subsidy_recovery.status IN ('open', 'partially_recovered')
              AND subsidy_recovery.amount_due_ntd > 0
       ) AS client_has_open_recovery,
       {reminder_subsidy_candidate_sql("o")} AS client_subsidy_candidate,
       UNIX_TIMESTAMP(client_fact.client_updated_at) AS client_updated_at,
       COALESCE(staff_fact.staff_obligation_count, 0)
           + COALESCE(staff_recovery.open_count, 0) AS staff_obligation_count,
       COALESCE(staff_fact.staff_open_count, 0)
           + COALESCE(staff_recovery.open_count, 0) AS staff_open_count,
       staff_fact.staff_payables_version,
       UNIX_TIMESTAMP(staff_fact.staff_updated_at) AS staff_updated_at
  FROM orders o FORCE INDEX (PRIMARY)
  LEFT JOIN (
       SELECT case_no, MAX(id) AS import_receipt_id, MAX(created_at) AS import_created_at
         FROM case_import_receipts GROUP BY case_no
  ) import_fact ON import_fact.case_no = o.case_no
  LEFT JOIN (
       SELECT case_no, MAX(id) AS bootstrap_event_id,
              MAX(created_at) AS bootstrap_created_at
         FROM case_architecture_bootstrap_events GROUP BY case_no
  ) bootstrap_fact ON bootstrap_fact.case_no = o.case_no
  LEFT JOIN (
       SELECT aggregate.case_no, receipt.id AS receipt_id, receipt.created_at
         FROM scheduling_aggregates aggregate
         JOIN scheduling_command_receipts receipt
           ON receipt.case_no = aggregate.case_no
          AND receipt.resulting_generation_id = aggregate.effective_generation_id
          AND receipt.command_family IN (
              'orders_historical_precision_restart',
              'orders_historical_restart_arrangement',
              'historical_restart_service_dates'
          )
  ) historical_binding_generation
    ON historical_binding_generation.case_no = o.case_no
  LEFT JOIN (
       SELECT receipt.case_no, COUNT(DISTINCT evidence.staff_id) AS bound_staff_count
         FROM historical_order_adoption_receipts receipt
         JOIN historical_order_pairing_evidence evidence ON evidence.receipt_id = receipt.id
         JOIN (
              SELECT case_no, MAX(id) AS receipt_id
                FROM historical_order_adoption_receipts
               WHERE outcome = 'adopted'
               GROUP BY case_no
         ) latest_adoption ON latest_adoption.receipt_id = receipt.id
        WHERE evidence.staff_id IS NOT NULL
        GROUP BY receipt.case_no
  ) historical_binding ON historical_binding.case_no = o.case_no
  LEFT JOIN (
       SELECT case_no, MAX(id) AS terms_event_id, MAX(resulting_order_version) AS terms_version,
              MAX(created_at) AS terms_created_at
         FROM order_terms_change_events GROUP BY case_no
  ) terms_fact ON terms_fact.case_no = o.case_no
  LEFT JOIN (
       SELECT pool.case_no,
              pool.id AS pool_id,
              pool.created_at AS pool_created_at,
              COUNT(DISTINCT entry.id) AS candidate_count,
              COUNT(DISTINCT CASE
                  WHEN (
                      event.event_type = 'willingness_changed'
                      AND JSON_UNQUOTE(JSON_EXTRACT(event.payload, '$.willingness')) IN ('willing', 'unwilling')
                  ) OR (
                      event.event_type IN ('info_1_sent', 'info_2_sent')
                      AND (
                          candidate_delivery.processing_status = 'sent'
                          OR JSON_UNQUOTE(JSON_EXTRACT(event.payload, '$.delivery_status')) = 'manually_confirmed'
                      )
                  )
                  THEN entry.id
              END) AS contacted_count,
              MAX(CASE
                  WHEN (
                      event.event_type = 'willingness_changed'
                      AND JSON_UNQUOTE(JSON_EXTRACT(event.payload, '$.willingness')) IN ('willing', 'unwilling')
                  ) OR (
                      event.event_type IN ('info_1_sent', 'info_2_sent')
                      AND (
                          candidate_delivery.processing_status = 'sent'
                          OR JSON_UNQUOTE(JSON_EXTRACT(event.payload, '$.delivery_status')) = 'manually_confirmed'
                      )
                  )
                  THEN COALESCE(candidate_delivery.sent_at_utc, event.occurred_at)
              END) AS contacted_at,
              COUNT(DISTINCT CASE
                  WHEN event.event_type = 'willingness_changed'
                   AND JSON_UNQUOTE(JSON_EXTRACT(event.payload, '$.willingness')) IN ('willing', 'unwilling')
                  THEN entry.id
              END) AS replied_count,
              COUNT(DISTINCT CASE
                  WHEN event.event_type = 'willingness_changed'
                   AND JSON_UNQUOTE(JSON_EXTRACT(event.payload, '$.willingness')) = 'willing'
                   AND NOT EXISTS (
                       SELECT 1
                         FROM caregiver_candidate_contact_events newer
                        WHERE newer.pool_id = event.pool_id
                          AND newer.candidate_id = event.candidate_id
                          AND newer.event_type = 'willingness_changed'
                          AND JSON_UNQUOTE(JSON_EXTRACT(newer.payload, '$.willingness')) IN ('willing', 'unwilling')
                          AND (
                              newer.occurred_at > event.occurred_at
                              OR (newer.occurred_at = event.occurred_at AND newer.id > event.id)
                          )
                   )
                  THEN entry.id
              END) AS willing_count,
              MAX(CASE
                  WHEN event.event_type = 'willingness_changed'
                   AND JSON_UNQUOTE(JSON_EXTRACT(event.payload, '$.willingness')) IN ('willing', 'unwilling')
                  THEN event.occurred_at
              END) AS replied_at
         FROM caregiver_candidate_contact_pools pool
         LEFT JOIN caregiver_candidate_contact_entries entry
           ON entry.pool_id = pool.id AND entry.active_marker = 1
         LEFT JOIN caregiver_candidate_contact_events event
           ON event.pool_id = pool.id AND event.candidate_id = entry.id
         LEFT JOIN line_delivery_tasks candidate_delivery
           ON event.event_type IN ('info_1_sent', 'info_2_sent')
          AND candidate_delivery.id = CAST(JSON_UNQUOTE(JSON_EXTRACT(event.payload, '$.line_task_id')) AS UNSIGNED)
        GROUP BY pool.case_no, pool.id, pool.created_at
  ) candidate_pool ON candidate_pool.case_no = o.case_no
  LEFT JOIN caregiver_matching_plans plan
    ON plan.case_no = o.case_no AND plan.is_active = 1
  LEFT JOIN caregiver_availability_locks waiting_deposit_lock
    ON waiting_deposit_lock.plan_id = plan.id
   AND waiting_deposit_lock.status = 'active'
   AND waiting_deposit_lock.is_active = 1
  LEFT JOIN (
       SELECT case_no, COUNT(*) AS willingness_count,
              SUM(replied_at IS NOT NULL) AS willingness_replied_count,
              SUM(caregiver_accepted = 1) AS willingness_accepted_count,
              MAX(sent_at) AS willingness_contacted_at,
              MAX(replied_at) AS willingness_replied_at,
              SUM(sent_resume_at IS NOT NULL) AS resume_sent_count,
              MAX(sent_resume_at) AS resume_sent_at
         FROM matching_records GROUP BY case_no
  ) willingness ON willingness.case_no = o.case_no
  LEFT JOIN (
       SELECT intent.plan_id,
              COUNT(DISTINCT CASE WHEN intent.notification_kind IN ('caregiver_info_1','caregiver_info_2')
                                        AND intent.projection_status <> 'cancelled'
                                   THEN intent.segment_id END) AS contact_attempt_count,
              COUNT(DISTINCT CASE WHEN intent.notification_kind IN ('caregiver_info_1','caregiver_info_2')
                                        AND delivery.processing_status = 'sent'
                                   THEN intent.segment_id END) AS contact_sent_count,
              MAX(CASE WHEN intent.notification_kind IN ('caregiver_info_1','caregiver_info_2')
                        AND delivery.processing_status = 'sent' THEN delivery.sent_at_utc END) AS contact_sent_at,
              MAX(CASE WHEN intent.notification_kind = 'customer_profiles'
                        AND intent.projection_status <> 'cancelled' THEN 1 ELSE 0 END) AS resume_attempt_count,
              MAX(CASE WHEN intent.notification_kind = 'customer_profiles'
                        AND delivery.processing_status = 'sent' THEN 1 ELSE 0 END) AS resume_sent_count,
              MAX(CASE WHEN intent.notification_kind = 'customer_profiles'
                        AND delivery.processing_status = 'sent' THEN delivery.sent_at_utc END) AS resume_sent_at
         FROM matching_notification_intents intent
         LEFT JOIN line_delivery_tasks delivery ON delivery.id = intent.delivery_task_id
        GROUP BY intent.plan_id
  ) communication ON communication.plan_id = plan.id
  LEFT JOIN (
       SELECT segment.plan_id,
              CASE WHEN COUNT(DISTINCT segment.id) > 0
                         AND COUNT(DISTINCT event.segment_id) = COUNT(DISTINCT segment.id)
                   THEN 1 ELSE 0 END AS resume_sent_count,
              MAX(event.occurred_at) AS resume_sent_at
         FROM caregiver_matching_plan_segments segment
         LEFT JOIN caregiver_matching_plan_events event
           ON event.plan_id = segment.plan_id
          AND event.segment_id = segment.id
          AND event.event_type = 'resume_sent'
          AND JSON_UNQUOTE(JSON_EXTRACT(event.payload, '$.delivery_status')) = 'manually_confirmed'
        GROUP BY segment.plan_id
  ) manual_profile ON manual_profile.plan_id = plan.id
  LEFT JOIN (
       SELECT response.plan_id,
              COUNT(DISTINCT response.segment_id) AS replied_count,
              COUNT(DISTINCT CASE WHEN response.response_value = 'willing' THEN response.segment_id END) AS willing_count,
              COUNT(DISTINCT CASE WHEN response.response_value = 'unwilling' THEN response.segment_id END) AS unwilling_count,
              MAX(response.occurred_at_utc) AS replied_at
         FROM matching_response_events response
        WHERE response.response_type = 'caregiver_willingness'
          AND NOT EXISTS (
              SELECT 1 FROM matching_response_events newer
               WHERE newer.plan_id = response.plan_id
                 AND newer.segment_id = response.segment_id
                 AND newer.response_type = response.response_type
                 AND (newer.occurred_at_utc > response.occurred_at_utc
                      OR (newer.occurred_at_utc = response.occurred_at_utc AND newer.id > response.id))
          )
        GROUP BY response.plan_id
  ) response_fact ON response_fact.plan_id = plan.id
  LEFT JOIN (
       SELECT response.plan_id,
              response.response_value,
              response.occurred_at_utc
         FROM matching_response_events response
        WHERE response.response_type = 'customer_decision'
          AND NOT EXISTS (
              SELECT 1 FROM matching_response_events newer
               WHERE newer.plan_id = response.plan_id
                 AND newer.response_type = response.response_type
                 AND (newer.occurred_at_utc > response.occurred_at_utc
                      OR (newer.occurred_at_utc = response.occurred_at_utc AND newer.id > response.id))
          )
  ) customer_response ON customer_response.plan_id = plan.id
  LEFT JOIN (
       SELECT plan_id, COUNT(*) AS matching_segment_count
         FROM caregiver_matching_plan_segments GROUP BY plan_id
  ) segment_fact ON segment_fact.plan_id = plan.id
  LEFT JOIN (
       SELECT event.matching_plan_id,
              COUNT(DISTINCT CASE WHEN document.document_scope = 'staff_segment'
                                   AND event.event_type = 'sent'
                                  THEN event.matching_segment_id END) AS staff_contract_sent_count,
              MAX(CASE WHEN document.document_scope = 'staff_segment'
                        AND event.event_type = 'sent' THEN event.occurred_at END) AS staff_contract_sent_at,
              COUNT(DISTINCT CASE WHEN document.document_scope = 'staff_segment'
                                   AND event.event_type = 'signed_received'
                                  THEN event.matching_segment_id END) AS staff_contract_signed_count,
              MAX(CASE WHEN document.document_scope = 'staff_segment'
                        AND event.event_type = 'signed_received' THEN event.occurred_at END) AS staff_contract_signed_at,
              MAX(CASE WHEN document.document_scope = 'client_contract'
                        AND event.event_type = 'sent' THEN 1 ELSE 0 END) AS client_contract_sent_count,
              MAX(CASE WHEN document.document_scope = 'client_contract'
                        AND event.event_type = 'sent' THEN event.occurred_at END) AS client_contract_sent_at,
              MAX(CASE WHEN document.document_scope = 'client_contract'
                        AND event.event_type = 'signed_received' THEN 1 ELSE 0 END) AS client_contract_signed_count,
              MAX(CASE WHEN document.document_scope = 'client_contract'
                        AND event.event_type = 'signed_received' THEN event.occurred_at END) AS client_contract_signed_at
         FROM contract_signing_events event
         JOIN contract_document_versions document ON document.id = event.document_version_id
        GROUP BY event.matching_plan_id
  ) signing ON signing.matching_plan_id = plan.id
  LEFT JOIN (
       SELECT document.matching_plan_id,
              COUNT(DISTINCT CASE WHEN document.document_scope = 'staff_segment'
                                   AND document.document_role = 'template_generated'
                                  THEN document.matching_segment_id END) AS staff_contract_document_count
         FROM contract_document_versions document
        GROUP BY document.matching_plan_id
  ) contract_document_fact ON contract_document_fact.matching_plan_id = plan.id
  LEFT JOIN contract_external_signing_sessions external_session
    ON external_session.active_case_key = o.case_no
  LEFT JOIN contract_final_document_versions final_contract
    ON final_contract.external_signing_session_id = external_session.id
  LEFT JOIN (
       SELECT case_no, MAX(id) AS contract_event_id, MAX(created_at) AS contract_created_at
         FROM order_contract_flow_events GROUP BY case_no
  ) contract_fact ON contract_fact.case_no = o.case_no
  LEFT JOIN (
       SELECT case_no, MAX(idempotency_key) AS archive_id, MAX(created_at) AS archived_at
       FROM contract_signing_command_receipts WHERE command_kind = 'archive_signed_contract'
       GROUP BY case_no
  ) signed_archive ON signed_archive.case_no = o.case_no
  LEFT JOIN client_finance_accounts finance ON finance.case_no = o.case_no
  LEFT JOIN client_payment_terms payment_terms ON payment_terms.case_no = o.case_no
  LEFT JOIN client_payment_terms_events payment_terms_event
    ON payment_terms_event.id = payment_terms.current_event_id
  LEFT JOIN (
       SELECT co.case_no,
              SUM(co.status IN ('open','settled')) AS deposit_obligation_count,
              SUM(co.status = 'open' AND {root_obligation_is_open_sql('co.case_no', 'co.obligation_identity', include_legacy=True)}) AS deposit_open_count,
              MAX(co.updated_at) AS deposit_updated_at
         FROM client_obligations co
        WHERE co.obligation_type = 'deposit' AND co.direction = 'receivable_from_client'
        GROUP BY co.case_no
  ) deposit_fact ON deposit_fact.case_no = o.case_no
  LEFT JOIN confirmed_service_date_versions confirmed
    ON confirmed.case_no = o.case_no AND confirmed.is_current = 1
  LEFT JOIN scheduling_aggregates scheduling ON scheduling.case_no = o.case_no
{_REPLACEMENT_SUCCESSOR_JOIN_SQL}
  LEFT JOIN (
       SELECT assignment.case_no,
              COUNT(DISTINCT CASE WHEN assignment.status NOT IN ('cancelled','replaced') THEN assignment.id END) AS assignment_count,
              COUNT(DISTINCT CASE WHEN assignment.status = 'active' THEN assignment.id END) AS assignment_active_count,
              COUNT(DISTINCT CASE WHEN assignment.status = 'completed' THEN assignment.id END) AS assignment_completed_count,
              MAX(assignment.updated_at) AS assignment_updated_at,
              MIN(CASE WHEN assignment.status NOT IN ('cancelled','replaced') THEN schedule.work_date END) AS assignment_first_service_date,
              MAX(CASE WHEN assignment.status NOT IN ('cancelled','replaced') THEN schedule.work_date END) AS assignment_last_service_date
         FROM case_staff_assignments assignment
         JOIN scheduling_aggregates current_scheduling
           ON current_scheduling.case_no = assignment.case_no
          AND current_scheduling.effective_generation_id = assignment.generation_id
         LEFT JOIN staff_schedule schedule
           ON schedule.assignment_id = assignment.id
          AND schedule.effective_marker = 1
          AND schedule.is_work_day = 1
        GROUP BY assignment.case_no
  ) assignments ON assignments.case_no = o.case_no
  LEFT JOIN (
       SELECT case_no, MAX(id) AS receipt_id, MAX(created_at) AS completed_at
         FROM order_auto_completion_apply_receipts GROUP BY case_no
  ) completion_fact ON completion_fact.case_no = o.case_no
  LEFT JOIN (
       SELECT co.case_no,
              SUM(co.status IN ('open','settled')) AS client_obligation_count,
              SUM(co.status = 'open' AND co.obligation_type <> 'subsidy_return' AND {root_obligation_is_open_sql('co.case_no', 'co.obligation_identity', include_legacy=True)}) AS client_open_count,
              SUM(co.status = 'open' AND co.obligation_type = 'refund' AND {root_obligation_is_open_sql('co.case_no', 'co.obligation_identity', include_legacy=True)}) AS client_open_refund_count,
              MAX(co.updated_at) AS client_updated_at
         FROM client_obligations co GROUP BY co.case_no
  ) client_fact ON client_fact.case_no = o.case_no
  LEFT JOIN (
       SELECT case_no, COUNT(*) AS open_count
         FROM client_over_refund_recoveries
        WHERE status IN ('open','partially_recovered') AND amount_due_ntd > 0
        GROUP BY case_no
  ) client_recovery ON client_recovery.case_no = o.case_no AND o.status = '成立後未服務'
  LEFT JOIN (
       SELECT obligation.case_no,
              COUNT(*) AS staff_obligation_count,
              SUM(COALESCE(projection.status, 'payable') <> 'completed'
                  AND historical_confirmation.obligation_identity IS NULL
                  AND {root_obligation_is_open_sql('obligation.case_no', 'obligation.obligation_identity', include_legacy=True)}) AS staff_open_count,
              MAX(account.aggregate_version) AS staff_payables_version,
              MAX(COALESCE(projection.updated_at, obligation.updated_at)) AS staff_updated_at
         FROM staff_obligations obligation
         LEFT JOIN staff_payable_projections projection
           ON projection.obligation_identity = obligation.obligation_identity
         LEFT JOIN historical_staff_payout_projections historical_confirmation
           ON historical_confirmation.obligation_identity = obligation.obligation_identity
          AND historical_confirmation.amount_snapshot_ntd = obligation.amount_due_ntd
          AND historical_confirmation.obligation_payroll_version = obligation.payroll_version
         LEFT JOIN staff_payable_accounts account
           ON account.staff_id = obligation.staff_id
        WHERE obligation.direction = 'payable_to_staff'
          AND obligation.status <> 'cancelled'
          AND obligation.amount_due_ntd > 0
        GROUP BY obligation.case_no
  ) staff_fact ON staff_fact.case_no = o.case_no
  LEFT JOIN (
       SELECT obligation.case_no, COUNT(DISTINCT recovery.recovery_identity) AS open_count
         FROM staff_overpayment_recoveries recovery
         JOIN staff_obligations obligation
           ON JSON_CONTAINS(recovery.source_obligation_identities, JSON_QUOTE(obligation.obligation_identity))
        WHERE recovery.remaining_amount_ntd > 0
        GROUP BY obligation.case_no
  ) staff_recovery ON staff_recovery.case_no = o.case_no AND o.status = '成立後未服務'
 WHERE o.case_no > %s
   AND (%s = 'all' OR o.status NOT IN (%s, %s))
 ORDER BY o.case_no
 LIMIT %s
"""


_CASE_FACT_TABLES = (
    "case_import_receipts",
    "case_architecture_bootstrap_events",
    "scheduling_aggregates",
    "scheduling_command_receipts",
    "historical_order_adoption_receipts",
    "order_terms_change_events",
    "caregiver_candidate_contact_pools",
    "matching_records",
    "order_contract_flow_events",
    "contract_signing_command_receipts",
    "client_obligations",
    "scheduling_service_before_replacement_successors",
    "case_staff_assignments",
    "order_auto_completion_apply_receipts",
    "client_over_refund_recoveries",
    "staff_obligations",
)
_PLAN_FACT_KEYS = {
    "matching_notification_intents": "plan_id",
    "caregiver_matching_plan_segments": "plan_id",
    "matching_response_events": "plan_id",
    "contract_signing_events": "matching_plan_id",
    "contract_document_versions": "matching_plan_id",
}


def _bounded_facts_sql() -> str:
    """Restrict aggregate inputs to the selected cases and their active plans."""
    body, _, _ = _PAGE_SQL.partition(" WHERE o.case_no > %s")
    body = body.replace(
        "FROM orders o FORCE INDEX (PRIMARY)",
        "FROM projection_cases page JOIN orders o ON o.case_no = page.case_no",
    )
    ctes = [
        """projection_plans AS (
    SELECT plan.id
      FROM caregiver_matching_plans plan
      JOIN projection_cases page ON page.case_no = plan.case_no
     WHERE plan.is_active = 1
)"""
    ]
    for table in _CASE_FACT_TABLES:
        ctes.append(
            f"page_{table} AS (SELECT fact.* FROM {table} fact "
            "JOIN projection_cases page ON page.case_no = fact.case_no)"
        )
        body = re.sub(rf"\b(FROM|JOIN) {table}\b", rf"\1 page_{table}", body)
    for table, plan_key in _PLAN_FACT_KEYS.items():
        ctes.append(
            f"page_{table} AS (SELECT fact.* FROM {table} fact "
            f"JOIN projection_plans plan ON plan.id = fact.{plan_key})"
        )
        # Signing events resolve their referenced document by primary key.
        body = re.sub(rf"\bFROM {table}\b", f"FROM page_{table}", body)
    return ",\n".join(ctes) + "\n" + body + " ORDER BY o.case_no\n LIMIT %s"


_BOUNDED_FACTS_SQL = _bounded_facts_sql()


def _candidate_filters(
    case_nos: tuple[str, ...] | None,
    lifecycle_statuses: frozenset[OrderLifecycleStatus] | None,
) -> tuple[str, tuple[str, ...]]:
    predicates = []
    parameters: list[str] = []
    statuses = (
        None if lifecycle_statuses is None else tuple(sorted(status.value for status in lifecycle_statuses))
    )
    for column, values in (("case_no", case_nos), ("status", statuses)):
        if values is None:
            continue
        if values:
            placeholders = ", ".join("%s" for _ in values)
            predicates.append(f"   AND o.{column} IN ({placeholders})\n")
            parameters.extend(values)
        else:
            predicates.append("   AND FALSE\n")
    return "".join(predicates), tuple(parameters)


class MySqlOrdersStageProjectionRepository:
    def __init__(self, connection: Any) -> None:
        self._connection = connection

    def fetch_page(
        self, *, after_case_no: str | None, page_size: int,
        lifecycle_scope: OrderLifecycleScope = OrderLifecycleScope.ALL,
        case_nos: tuple[str, ...] | None = None,
        lifecycle_statuses: frozenset[OrderLifecycleStatus] | None = None,
    ) -> tuple[Mapping[str, object], ...]:
        cursor_identity = _cursor(after_case_no)
        result_limit = _limit(page_size)
        filters, filter_parameters = _candidate_filters(case_nos, lifecycle_statuses)
        sql = f"""
WITH projection_cases AS (
    SELECT o.case_no
      FROM orders o
 WHERE o.case_no > %s
   AND (%s = 'all' OR o.status NOT IN (%s, %s))
{filters} ORDER BY o.case_no
 LIMIT %s
),
{_BOUNDED_FACTS_SQL}
"""
        with self._connection.cursor() as cursor:
            cursor.execute(
                sql,
                (
                    cursor_identity,
                    lifecycle_scope.value,
                    OrderLifecycleStatus.COMPLETED.value,
                    OrderLifecycleStatus.HISTORICAL_ACCOUNTING_COMPLETED.value,
                    *filter_parameters,
                    result_limit,
                    result_limit,
                ),
            )
            return _finalize_projection_rows(self._connection, cursor.fetchall() or ())


def _query_subsidy_accounting_batch(
    connection: Any, cases: Mapping[str, str],
) -> Mapping[str, Any]:
    from infrastructure.mysql.case_list_accounting_repository import (
        query_case_list_accounting_batch,
    )

    return query_case_list_accounting_batch(connection, cases)


def _subsidy_clears_client_receivables(source: Any) -> bool:
    if source is None or source.accounting_read_failed:
        return False
    if source.customer_collection:
        return all(item.remaining_ntd <= 0 for item in source.customer_collection)
    progress = source.accounting.collection_progress
    return bool(
        source.accounting.full_subsidy
        and progress is not None
        and progress.sources_complete is True
        and progress.remaining_ntd == 0
    )


def _apply_subsidy_client_settlement(
    connection: Any, rows: tuple[dict[str, object], ...],
) -> tuple[Mapping[str, object], ...]:
    candidates = {
        str(row["case_no"]): str(row["lifecycle_status"])
        for row in rows
        if (
            bool(row.get("client_subsidy_candidate"))
            and int(row.get("client_open_count") or 0) > 0
            and int(row.get("client_open_refund_count") or 0) == 0
            and not bool(row.get("client_has_open_recovery"))
        )
    }
    sources = _query_subsidy_accounting_batch(connection, candidates) if candidates else {}
    for row in rows:
        case_no = row.get("case_no")
        if (
            isinstance(case_no, str)
            and case_no in candidates
            and _subsidy_clears_client_receivables(sources.get(case_no))
        ):
            row["client_open_count"] = 0
        for helper_key in (
            "client_open_refund_count",
            "client_has_open_recovery",
            "client_subsidy_candidate",
        ):
            row.pop(helper_key, None)
    return tuple(rows)


def _finalize_projection_rows(connection: Any, rows: Any) -> tuple[Mapping[str, object], ...]:
    return _apply_subsidy_client_settlement(connection, _settlement_timestamps(rows))


def _settlement_timestamps(rows):
    for row in rows:
        # Settlement timestamps are compared together; carry an explicit zone for each.
        for field in ("service_completed_at", "client_updated_at", "staff_updated_at"):
            if row[field] is not None:
                row[field] = datetime.fromtimestamp(float(row[field]), timezone.utc)
    return tuple(rows)


def _cursor(value: str | None) -> str:
    if value is None:
        return ""
    if not isinstance(value, str) or not value or value != value.strip() or len(value) > 50:
        raise ValueError("after_case_no must be a canonical case identity")
    return value


def _limit(value: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= MAXIMUM_PAGE_SIZE:
        raise ValueError("page_size is outside the bounded query policy")
    return value + 1


__all__ = ["MySqlOrdersStageProjectionRepository"]
