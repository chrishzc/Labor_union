"""Administrative LINE identity queries and durable revocation saga."""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import datetime, timezone
from typing import Callable

from domains.line.identities import LineUserId
from domains.line.identity_binding import LineBindingSubjectType, LineIdentityBindingStatus
from domains.line.identity_binding import LineIdentityClaim
from shared_kernel.fingerprints import fingerprint_payload
from shared_kernel.identities import (
    ActorContext,
    CorrelationId,
    ExpectedVersion,
    IdempotencyKey,
    IdempotencyReceipt,
)
from shared_kernel.ports import OutboxIntent
from subsystems.line.capabilities import LineCapability, require_line_capability
from subsystems.line.identity_management_contracts import (
    LineIdentityBindingListQuery,
    LineIdentityCandidateQuery,
    LineIdentityCurrentFactQuery,
    LineIdentityCurrentFactReadback,
    LineIdentityRevocationPreview,
    LineIdentityReplacementPreview,
    LineIdentityRoleContextReadback,
    LineIdentityRoleContextStatus,
    LineIdentityRoleSelectionPreview,
    LineIdentityRoleSelectionReceipt,
    LineIdentityRevocationStatus,
    RequestLineIdentityRevocationCommand,
    ReplaceLineIdentitySubjectCommand,
    LineIdentityBindingActionCommand,
    SelectLineIdentityRoleCommand,
    UnboundPairingCandidatesView,
    PairProvisionalRegistrationCommand,
)
from subsystems.line.ports import LineAuditIntent, LineUnitOfWorkPort
from subsystems.line.rich_menu_binding import (
    role_menu_definition_id,
    resolved_identity_binding,
    schedule_manual_menu_resync,
    schedule_resolved_identity_menu,
    schedule_revocation_successor_menu,
)
from subsystems.line.outbox_contracts import IDENTITY_MENU_RESET_INTENT, LineRichMenuSyncStatus




def _management_detail(unit_of_work, line_user_id, subject_type):
    if subject_type is None:
        return unit_of_work.identity_management.detail(line_user_id)
    return unit_of_work.identity_management.detail(line_user_id, subject_type)


class LineIdentityManagementApplication:
    def __init__(
        self,
        unit_of_work_factory: Callable[[], LineUnitOfWorkPort],
        now: Callable[[], datetime],
    ) -> None:
        self._unit_of_work_factory = unit_of_work_factory
        self._now = now

    def list(self, query: LineIdentityBindingListQuery):
        with self._unit_of_work_factory() as unit_of_work:
            return unit_of_work.identity_management.list(query)

    def resync_menu(self, command: LineIdentityBindingActionCommand):
        require_line_capability(command.actor, LineCapability.IDENTITY_BINDING_MANAGE)
        user_id = command.line_user_id
        subject_type = command.subject_type
        key = _derived_key(command.idempotency_key, f"menu-resync:{user_id.value}")
        fingerprint = fingerprint_payload({
            "line_user_id": user_id.value,
            "subject_type": subject_type.value,
            "binding_version": command.expected_version.value,
        })
        with self._unit_of_work_factory() as unit_of_work:
            unit_of_work.outbox.lock_menu_user(user_id)
            current = _management_detail(unit_of_work, user_id, subject_type)
            existing = unit_of_work.receipts.get(key)
            if existing is not None:
                if existing.payload_fingerprint != fingerprint:
                    raise RuntimeError("line_identity_menu_resync_idempotency_conflict")
                return current
            if current.version != command.expected_version.value:
                raise RuntimeError("line_identity_binding_version_conflict")
            if current.status is not LineIdentityBindingStatus.BOUND:
                raise RuntimeError("line_identity_binding_not_bound")
            if unit_of_work.outbox.menu_reset_pending(user_id):
                raise RuntimeError("line_identity_revocation_in_progress")
            binding = resolved_identity_binding(unit_of_work, user_id)
            if binding is None or binding.subject_type is not subject_type:
                raise RuntimeError("line_identity_menu_role_not_active")
            if current.rich_menu_sync_status is not LineRichMenuSyncStatus.PENDING or current.rich_menu_sync_stale:
                schedule_manual_menu_resync(unit_of_work, binding, key.value.rsplit(":", 1)[-1])
                unit_of_work.audit.append(LineAuditIntent(
                    "line.identity.menu.resync_requested", command.actor.actor_id,
                    "line_identity_binding", user_id.value,
                ))
            unit_of_work.receipts.append(IdempotencyReceipt(
                key, fingerprint, f"line-identity-menu-resync:{subject_type.value}",
            ))
            result = _management_detail(unit_of_work, user_id, subject_type)
            unit_of_work.commit()
            return result

    def delete_revoked_binding(self, command: LineIdentityBindingActionCommand) -> None:
        require_line_capability(command.actor, LineCapability.IDENTITY_BINDING_MANAGE)
        user_id = command.line_user_id
        role = command.subject_type
        expected_updated_at = command.expected_updated_at
        if expected_updated_at is None:
            raise RuntimeError("line_identity_binding_version_conflict")
        if expected_updated_at.tzinfo is not None:
            expected_updated_at = expected_updated_at.astimezone(timezone.utc).replace(tzinfo=None)
        key = _derived_key(command.idempotency_key, f"delete-revoked:{user_id.value}")
        fingerprint = fingerprint_payload({
            "subject_type": role.value, "binding_version": command.expected_version.value,
            "updated_at": expected_updated_at.isoformat(),
        })
        with (
            self._unit_of_work_factory() as unit_of_work,
            unit_of_work.outbox.menu_provider_lock(user_id) as acquired,
        ):
            if not acquired:
                raise RuntimeError("line_identity_menu_operation_in_progress")
            unit_of_work.outbox.lock_menu_user(user_id)
            receipt = unit_of_work.receipts.get(key)
            if receipt is not None:
                if receipt.payload_fingerprint != fingerprint:
                    raise RuntimeError("line_identity_binding_version_conflict")
                return
            current = unit_of_work.identities.get(user_id, role)
            if current is None:
                raise LookupError("line_identity_binding_not_found")
            if current.version != command.expected_version:
                raise RuntimeError("line_identity_binding_version_conflict")
            if current.status not in {
                LineIdentityBindingStatus.REVOCATION_PENDING, LineIdentityBindingStatus.REVOKED,
            }:
                raise RuntimeError("line_identity_binding_not_revoked")
            owner = unit_of_work.identity_management.subject_candidate(role, current.subject_reference)
            if _candidate_line_user_id(owner) == user_id:
                if current.status is LineIdentityBindingStatus.REVOKED:
                    raise RuntimeError("line_identity_owner_projection_conflict")
                _clear_binding_owner(unit_of_work, current)
            unit_of_work.identity_management.delete_revoked_binding(
                user_id, role, command.expected_version, expected_updated_at, role_menu_definition_id(role),
            )
            unit_of_work.receipts.append(IdempotencyReceipt(key, fingerprint, "line-identity-binding-deleted"))
            unit_of_work.audit.append(LineAuditIntent(
                "line.identity.binding.deleted", command.actor.actor_id, "line_identity_binding", role.value,
            ))
            unit_of_work.commit()

    def replacement_candidates(self, query: LineIdentityCandidateQuery):
        with self._unit_of_work_factory() as unit_of_work:
            return unit_of_work.identity_management.replacement_candidates(query)

    def binding_reminders(self, query: LineIdentityCandidateQuery):
        with self._unit_of_work_factory() as unit_of_work:
            return unit_of_work.identity_management.binding_reminders(query)

    def dismiss_customer_binding_reminder(self, subject_reference: int, case_no: str,
            reason: str, key: IdempotencyKey, actor: ActorContext) -> bool:
        require_line_capability(actor, LineCapability.IDENTITY_BINDING_MANAGE)
        if subject_reference <= 0 or not case_no.strip():
            raise LookupError('binding_reminder_subject_changed')
        fingerprint = fingerprint_payload({'action':'dismiss_customer_binding_reminder',
            'subject_reference':subject_reference, 'case_no':case_no, 'reason':reason.strip()})
        reference = f'binding-reminder-dismissed:customer:{subject_reference}:{case_no}'
        with self._unit_of_work_factory() as unit:
            if not unit.identity_management.lock_customer_reminder_subject(subject_reference, case_no):
                raise LookupError('binding_reminder_subject_changed')
            existing = unit.receipts.get(key, for_update=True)
            if existing is not None:
                if existing.payload_fingerprint != fingerprint or existing.result_reference != reference:
                    raise RuntimeError('binding_reminder_idempotency_conflict')
                return True
            unit.receipts.append(IdempotencyReceipt(key, fingerprint, reference), result_snapshot={
                'subject_reference':subject_reference, 'case_no':case_no, 'reason':reason.strip(),
                'actor_id':actor.actor_id, 'dismissed_at':self._now().isoformat()})
            unit.audit.append(LineAuditIntent('line.binding_reminder.dismissed', actor.actor_id,
                'customer_binding_reminder', f'{subject_reference}:{case_no}'))
            unit.commit()
            return False

    def subject_contexts(self, subjects):
        with self._unit_of_work_factory() as unit_of_work:
            return unit_of_work.identity_management.subject_contexts(subjects)

    def unbound_pairing_candidates(self) -> UnboundPairingCandidatesView:
        with self._unit_of_work_factory() as unit_of_work:
            return unit_of_work.identity_management.list_unbound_pairing_candidates()

    def delete_pending_provisional_registration(
        self, registration_id: int, version: ExpectedVersion, actor: ActorContext, idempotency_key: IdempotencyKey,
    ) -> None:
        require_line_capability(actor, LineCapability.IDENTITY_BINDING_MANAGE)
        fingerprint = fingerprint_payload({
            "action": "delete-pending-line-pairing", "id": registration_id,
            "version": version.value, "actor": actor.actor_id,
        })
        with self._unit_of_work_factory() as unit_of_work:
            existing = unit_of_work.receipts.get(idempotency_key)
            if existing is not None:
                if existing.payload_fingerprint != fingerprint:
                    raise RuntimeError("line_provisional_registration_idempotency_conflict")
                return
            try:
                unit_of_work.identity_management.delete_pending_provisional_registration(registration_id, version)
            except RuntimeError as error:
                if str(error) != "line_provisional_registration_stale":
                    raise
                replay = unit_of_work.receipts.get(idempotency_key, for_update=True)
                if replay is not None and replay.payload_fingerprint == fingerprint:
                    return
                raise
            unit_of_work.receipts.append(IdempotencyReceipt(idempotency_key, fingerprint, f"line-pairing-deleted:{registration_id}"))
            unit_of_work.audit.append(LineAuditIntent(
                "line.identity.provisional.deleted", actor.actor_id, "provisional_client_registration", str(registration_id),
            ))
            unit_of_work.commit()

    def pair_provisional_registration(self, command: PairProvisionalRegistrationCommand) -> dict:
        require_line_capability(command.actor, LineCapability.IDENTITY_BINDING_MANAGE)
        _require_reason(command.reason)
        with self._unit_of_work_factory() as unit_of_work:
            order = unit_of_work.identity_management.get_order_by_case_no(command.target_case_no)
            if not order:
                raise LookupError("line_unbound_order_not_found")
            client_id = int(order["client_id"])
            if order.get("client_line_user_id"):
                raise RuntimeError("line_order_client_already_bound")
            if order.get("status") in {"訂單取消", "成立後未服務"}:
                raise RuntimeError("line_order_already_cancelled")

            provisional = unit_of_work.identity_management.get_provisional_registration(command.provisional_registration_id)
            if not provisional:
                raise LookupError("line_provisional_registration_not_found")
            if provisional.get("status") != "submitted":
                raise RuntimeError("line_provisional_registration_already_issued")
            raw_line_uid = str(provisional.get("active_line_user_id") or provisional.get("line_user_id") or "").strip()
            if not raw_line_uid:
                raise RuntimeError("line_provisional_registration_missing_line_user_id")
            line_user_id = LineUserId(raw_line_uid)

            current = unit_of_work.identities.get(line_user_id, LineBindingSubjectType.CUSTOMER)
            if current and current.status is LineIdentityBindingStatus.BOUND:
                if current.subject_reference != str(client_id):
                    raise RuntimeError("line_identity_already_used_by_customer")

            claim = LineIdentityClaim(
                line_user_id,
                LineBindingSubjectType.CUSTOMER,
                str(client_id),
            )
            if current and current.status is LineIdentityBindingStatus.REVOKED:
                current = unit_of_work.identities.save_claim(claim, current.version)
            elif current is None:
                current = unit_of_work.identities.save_claim(claim, ExpectedVersion(0))

            expected_version = current.version
            unit_of_work.identities.bind(
                claim,
                expected_version,
                command.actor.actor_id,
                command.idempotency_key,
                command.correlation_id.value,
            )

            unit_of_work.customers.bind_customer(
                str(client_id),
                line_user_id,
                expected_current_line_user_id=None,
            )

            unit_of_work.identity_management.consume_provisional_registration(
                registration_id=command.provisional_registration_id,
                case_no=command.target_case_no,
                client_id=client_id,
                beclass_record_id=provisional.get("beclass_record_id"),
            )

            unit_of_work.audit.append(
                LineAuditIntent(
                    "line.identity.provisional.paired",
                    command.actor.actor_id,
                    "provisional_client_registration",
                    str(command.provisional_registration_id),
                )
            )

            schedule_resolved_identity_menu(unit_of_work, line_user_id)
            unit_of_work.commit()

            return {
                "case_no": command.target_case_no,
                "client_id": client_id,
                "client_name": str(order.get("client_name") or "-"),
                "line_user_id": line_user_id.value,
                "status": "bound",
            }

    def detail(self, line_user_id: LineUserId, subject_type=None):
        with self._unit_of_work_factory() as unit_of_work:
            return _management_detail(unit_of_work, line_user_id, subject_type)

    def current_fact(self, line_user_id: LineUserId) -> LineIdentityCurrentFactReadback:
        """Return the zero-write LINE identity owner readback."""

        query = LineIdentityCurrentFactQuery(line_user_id)
        with self._unit_of_work_factory() as unit_of_work:
            return unit_of_work.identity_management.current_fact(query)

    def role_context(self, line_user_id: LineUserId) -> LineIdentityRoleContextReadback:
        with self._unit_of_work_factory() as unit_of_work:
            return _role_context(unit_of_work, line_user_id)

    def preview_role_selection(
        self,
        line_user_id: LineUserId,
        target_role: LineBindingSubjectType,
    ) -> LineIdentityRoleSelectionPreview:
        with self._unit_of_work_factory() as unit_of_work:
            return self.preview_role_selection_in_unit_of_work(
                unit_of_work,
                line_user_id,
                target_role,
            )

    def preview_role_selection_in_unit_of_work(
        self,
        unit_of_work: LineUnitOfWorkPort,
        line_user_id: LineUserId,
        target_role: LineBindingSubjectType,
    ) -> LineIdentityRoleSelectionPreview:
        """Build role preview from a caller-owned LINE transaction."""

        readback = _role_context(unit_of_work, line_user_id)
        blockers = _role_selection_blockers(readback, target_role)
        return LineIdentityRoleSelectionPreview(
            readback,
            target_role,
            _role_selection_fingerprint(readback, target_role),
            blockers,
        )

    def select_role(
        self,
        command: SelectLineIdentityRoleCommand,
    ) -> LineIdentityRoleSelectionReceipt:
        with self._unit_of_work_factory() as unit_of_work:
            result = self.select_role_in_unit_of_work(unit_of_work, command)
            unit_of_work.commit()
        return result

    def select_role_in_unit_of_work(
        self,
        unit_of_work: LineUnitOfWorkPort,
        command: SelectLineIdentityRoleCommand,
    ) -> LineIdentityRoleSelectionReceipt:
        """Apply role context on a caller-owned LINE transaction.

        Existing canonical LIFF flows already own the outer transaction.  This
        adapter keeps the role-selection invariants in this application while
        allowing those flows to select their explicit customer/staff context
        without opening a second transaction or adding a public route.
        """

        existing = unit_of_work.receipts.get(command.idempotency_key)
        if existing is not None:
            if existing.payload_fingerprint != command.preview_fingerprint:
                raise RuntimeError("line_identity_role_selection_idempotency_conflict")
            result = _role_context(unit_of_work, command.line_user_id)
            return LineIdentityRoleSelectionReceipt(
                result,
                True,
                existing.result_reference,
            )
        readback = _role_context(unit_of_work, command.line_user_id)
        fingerprint = _role_selection_fingerprint(readback, command.target_role)
        if (
            readback.context_version != command.expected_context_version
            or fingerprint != command.preview_fingerprint
        ):
            raise RuntimeError("line_identity_role_selection_stale")
        blockers = _role_selection_blockers(readback, command.target_role)
        if blockers:
            raise RuntimeError(blockers[0])
        resulting_version = unit_of_work.identities.select_role(
            command.line_user_id,
            command.target_role,
            command.expected_context_version,
        )
        receipt_identity = (
            f"line-identity-role:{command.line_user_id.value}:"
            f"{command.target_role.value}:{resulting_version.value}"
        )
        unit_of_work.receipts.append(
            IdempotencyReceipt(
                command.idempotency_key,
                fingerprint,
                receipt_identity,
            )
        )
        unit_of_work.audit.append(
            LineAuditIntent(
                "line.identity.role.selected",
                command.actor.actor_id,
                "line_identity_role_context",
                command.line_user_id.value,
            )
        )
        schedule_resolved_identity_menu(
            unit_of_work, command.line_user_id, selection_version=resulting_version
        )
        result = _role_context(unit_of_work, command.line_user_id)
        return LineIdentityRoleSelectionReceipt(result, False, receipt_identity)

    def preview_revocation(
        self,
        line_user_id: LineUserId,
        subject_type=None,
    ) -> LineIdentityRevocationPreview:
        with self._unit_of_work_factory() as unit_of_work:
            binding = _management_detail(unit_of_work, line_user_id, subject_type)
            publication = unit_of_work.identity_management.default_menu_publication()
        blockers = _revocation_blockers(binding.status, publication)
        return LineIdentityRevocationPreview(
            binding,
            int(publication["id"]) if publication else None,
            str(publication["line_rich_menu_id"]) if publication else None,
            blockers,
        )

    def preview_replacement(
        self,
        line_user_id: LineUserId,
        target_subject_reference: str,
        subject_type=None,
    ) -> LineIdentityReplacementPreview:
        with self._unit_of_work_factory() as unit_of_work:
            binding = _management_detail(unit_of_work, line_user_id, subject_type)
            candidate = unit_of_work.identity_management.subject_candidate(
                binding.subject_type,
                target_subject_reference,
            )
        blockers = _replacement_blockers(binding, candidate, target_subject_reference)
        return LineIdentityReplacementPreview(
            binding,
            target_subject_reference,
            str((candidate or {}).get("subject_name") or "-"),
            blockers,
        )

    # Kept cohesive so binding root and both owner projections change in one transaction.
    def replace_subject(self, command: ReplaceLineIdentitySubjectCommand):
        require_line_capability(command.actor, LineCapability.IDENTITY_BINDING_MANAGE)
        _require_reason(command.reason)
        with self._unit_of_work_factory() as unit_of_work:
            current = (
                unit_of_work.identities.get(command.line_user_id, command.subject_type)
                if command.subject_type is not None else unit_of_work.identities.get(command.line_user_id)
            )
            if current is None or current.subject_type is None:
                raise LookupError("line_identity_binding_not_found")
            if current.subject_reference == command.target_subject_reference:
                unit_of_work.commit()
                return current
            candidate = unit_of_work.identity_management.subject_candidate(
                current.subject_type,
                command.target_subject_reference,
            )
            blockers = _replacement_blockers(
                current,
                candidate,
                command.target_subject_reference,
            )
            if blockers:
                raise RuntimeError(blockers[0])
            claim = LineIdentityClaim(
                command.line_user_id,
                current.subject_type,
                command.target_subject_reference,
            )
            resulting = unit_of_work.identities.replace_subject(
                claim,
                command.expected_version,
                command.actor.actor_id,
                command.idempotency_key,
                command.correlation_id.value,
            )
            _clear_binding_owner(unit_of_work, current)
            _bind_replacement_owner(
                unit_of_work,
                resulting,
                _candidate_line_user_id(candidate),
            )
            backfill_warning: str | None = None
            if (
                resulting.subject_type is LineBindingSubjectType.CUSTOMER
                and hasattr(unit_of_work.identity_management, "backfill_unbound_questionnaire_for_customer")
            ):
                try:
                    target_client_id = int(command.target_subject_reference)
                except (TypeError, ValueError):
                    target_client_id = None
                try:
                    previous_client_id = int(current.subject_reference)
                except (TypeError, ValueError):
                    previous_client_id = None
                if target_client_id is not None and target_client_id > 0:
                    backfill_outcome = unit_of_work.identity_management.backfill_unbound_questionnaire_for_customer(
                        target_client_id=target_client_id,
                        target_case_no=(candidate or {}).get("subject_display_reference"),
                        line_user_id=command.line_user_id.value,
                        previous_client_id=previous_client_id,
                    )
                    backfill_warning = (backfill_outcome or {}).get("warning")
            unit_of_work.audit.append(
                LineAuditIntent(
                    "line.identity.binding.replaced",
                    command.actor.actor_id,
                    "line_identity_binding",
                    command.line_user_id.value,
                )
            )
            schedule_resolved_identity_menu(unit_of_work, command.line_user_id)
            result = _management_detail(unit_of_work, command.line_user_id, command.subject_type)
            if backfill_warning:
                result = replace(result, questionnaire_backfill_warning=backfill_warning)
            unit_of_work.commit()
        return result

    # Kept cohesive so binding disable, saga root, audit, and outbox share one commit.
    def request_revocation(self, command: RequestLineIdentityRevocationCommand):
        require_line_capability(command.actor, LineCapability.IDENTITY_BINDING_MANAGE)
        _require_reason(command.reason)
        with self._unit_of_work_factory() as unit_of_work:
            request = _request_revocation_in_uow(unit_of_work, command, subject_type=command.subject_type)
            unit_of_work.commit()
        return request

    def retry(self, request_id: int, actor, reason: str):
        require_line_capability(actor, LineCapability.IDENTITY_BINDING_MANAGE)
        _require_reason(reason)
        with self._unit_of_work_factory() as unit_of_work:
            request = unit_of_work.identity_management.get_request(request_id)
            unit_of_work.outbox.lock_menu_user(request.line_user_id)
            request = unit_of_work.identity_management.get_request(request_id, lock=True)
            if request.status not in {
                LineIdentityRevocationStatus.MENU_RESET_FAILED,
                LineIdentityRevocationStatus.MANUAL_COMPLETED,
            }:
                raise RuntimeError("line_identity_revocation_not_retryable")
            publication = unit_of_work.identity_management.default_menu_publication()
            if publication is None:
                raise RuntimeError("line_identity_default_menu_not_published")
            request = unit_of_work.identity_management.retarget_menu(
                request_id,
                publication,
            )
            unit_of_work.outbox.append(_menu_reset_intent(request, request.attempt_count + 1))
            unit_of_work.audit.append(_audit("retry", actor.actor_id, request))
            unit_of_work.commit()
        return request

    # Kept cohesive so binding, owner projection, saga root, and audit commit atomically.
    def finalize(self, request_id: int, *, manual_actor=None, reason: str | None = None):
        manual = manual_actor is not None
        if manual:
            require_line_capability(
                manual_actor,
                LineCapability.IDENTITY_BINDING_OVERRIDE,
            )
            _require_reason(reason or "")
        with self._unit_of_work_factory() as unit_of_work:
            request = unit_of_work.identity_management.get_request(request_id)
            unit_of_work.outbox.lock_menu_user(request.line_user_id)
            request = unit_of_work.identity_management.get_request(request_id, lock=True)
            result = self.finalize_in_unit_of_work(unit_of_work, request, manual_actor=manual_actor, reason=reason)
            unit_of_work.commit()
        return result

    def finalize_in_unit_of_work(
        self, unit_of_work, request, *, manual_actor=None, reason=None, schedule_successor=True,
    ):
        """Complete using the caller's locked request and outer transaction."""
        manual = manual_actor is not None
        actor_id = manual_actor.actor_id if manual else "system:line-worker"
        request_id = request.request_id
        if not manual and request.status is LineIdentityRevocationStatus.MANUAL_COMPLETED:
            unit_of_work.identity_management.complete_manual_menu_repair(request_id)
            unit_of_work.audit.append(_audit("menu_repaired", actor_id, request))
            return unit_of_work.identity_management.get_request(request_id)
        if request.status in _COMPLETED_STATUSES:
            return request
        if manual and request.status is not LineIdentityRevocationStatus.MENU_RESET_FAILED:
            raise RuntimeError("line_identity_manual_completion_forbidden")
        completed = unit_of_work.identities.complete_revocation(
            request.line_user_id, request.pending_binding_version, actor_id,
            _completion_key(request, manual), f"line-identity-revocation:{request_id}", request.subject_type,
        )
        _clear_owner_projection(unit_of_work, request)
        unit_of_work.identity_management.complete(
            request, completed.version, actor_id, manual=manual, reason=reason,
        )
        unit_of_work.audit.append(_audit("completed", actor_id, request))
        if schedule_successor:
            schedule_revocation_successor_menu(unit_of_work, request.line_user_id, request_id)
        return unit_of_work.identity_management.get_request(request_id)


def request_staff_retirement_revocation(
    unit_of_work,
    *,
    staff_id: int,
    lifecycle_version: int,
    correlation_id: CorrelationId,
) -> LineIdentityRevocationRequest | None:
    """Request exact Staff-role revocation inside the Staff outer transaction."""

    current = unit_of_work.identities.get_by_subject(
        LineBindingSubjectType.STAFF,
        str(staff_id),
    )
    if current is None or current.status is LineIdentityBindingStatus.REVOKED:
        return None
    if current.status is not LineIdentityBindingStatus.BOUND:
        raise RuntimeError("line_identity_staff_retirement_revocation_blocked")
    command = RequestLineIdentityRevocationCommand(
        current.line_user_id,
        current.version,
        ActorContext("system:staff-retirement"),
        "Staff lifecycle 已正式退役，解除 staff role。",
        IdempotencyKey(
            f"staff-retirement-line-revoke:{staff_id}:{lifecycle_version}"
        ),
        correlation_id,
    )
    return _request_revocation_in_uow(
        unit_of_work,
        command,
        subject_type=LineBindingSubjectType.STAFF,
    )


def _request_revocation_in_uow(unit_of_work, command, *, subject_type=None):
    replay = unit_of_work.identity_management.get_request_by_key(
        command.idempotency_key.value
    )
    if replay is not None:
        _require_same_request(replay, command)
        return replay
    publication = unit_of_work.identity_management.default_menu_publication()
    if publication is None:
        raise RuntimeError("line_identity_default_menu_not_published")
    current = unit_of_work.identities.get(command.line_user_id, subject_type)
    if current is None or current.subject_type is None:
        raise LookupError("line_identity_binding_not_found")
    pending = unit_of_work.identities.request_revocation(
        command.line_user_id,
        command.expected_version,
        command.actor.actor_id,
        _derived_key(command.idempotency_key, "pending"),
        command.correlation_id.value,
        current.subject_type,
    )
    request = unit_of_work.identity_management.create_request(
        command,
        pending,
        publication,
    )
    unit_of_work.outbox.append(_menu_reset_intent(request))
    unit_of_work.audit.append(_audit("requested", command.actor.actor_id, request))
    return request


def _revocation_blockers(status, publication) -> tuple[str, ...]:
    blockers = []
    if status is not LineIdentityBindingStatus.BOUND:
        blockers.append("line_identity_binding_not_bound")
    if publication is None:
        blockers.append("line_identity_default_menu_not_published")
    return tuple(blockers)


def _role_context(unit_of_work, line_user_id):
    available = tuple(
        sorted(
            (
                binding.subject_type
                for binding in unit_of_work.identities.list_by_user(line_user_id)
                if binding.status is LineIdentityBindingStatus.BOUND
                and binding.subject_type in {
                    LineBindingSubjectType.CUSTOMER,
                    LineBindingSubjectType.STAFF,
                }
            ),
            key=lambda role: role.value,
        )
    )
    selected, version = unit_of_work.identities.selected_role(line_user_id)
    if not available:
        status = LineIdentityRoleContextStatus.NO_BINDING
        effective = None
    elif len(available) == 1:
        status = LineIdentityRoleContextStatus.SINGLE_ROLE
        effective = available[0]
    elif selected is None:
        status = LineIdentityRoleContextStatus.SELECTION_REQUIRED
        effective = None
    elif selected not in available:
        status = LineIdentityRoleContextStatus.STALE_SELECTION
        effective = None
    else:
        status = LineIdentityRoleContextStatus.SELECTED
        effective = selected
    return LineIdentityRoleContextReadback(
        line_user_id,
        available,
        selected,
        effective,
        version,
        status,
    )


def _role_selection_blockers(readback, target_role):
    blockers = []
    if target_role not in {
        LineBindingSubjectType.CUSTOMER,
        LineBindingSubjectType.STAFF,
    }:
        blockers.append("line_identity_selected_role_invalid")
    elif target_role not in readback.available_roles:
        blockers.append("line_identity_selected_role_not_bound")
    return tuple(blockers)


def _role_selection_fingerprint(readback, target_role):
    return fingerprint_payload(
        {
            "line_user_id": readback.line_user_id.value,
            "available_roles": tuple(role.value for role in readback.available_roles),
            "selected_role": (
                readback.selected_role.value if readback.selected_role else None
            ),
            "context_version": readback.context_version.value,
            "target_role": target_role.value,
        }
    )


def _replacement_blockers(binding, candidate, target_reference) -> tuple[str, ...]:
    blockers = []
    if binding.status is not LineIdentityBindingStatus.BOUND:
        blockers.append("line_identity_binding_not_bound")
    if binding.subject_reference == target_reference:
        blockers.append("line_identity_subject_unchanged")
    if candidate is None:
        blockers.append("line_identity_replacement_subject_not_found")
    elif (
        (candidate_line_user_id := _candidate_line_user_id(candidate)) is not None
        and candidate_line_user_id != _binding_line_user_id(binding)
    ):
        blockers.append("line_identity_replacement_subject_already_bound")
    return tuple(blockers)


def _candidate_line_user_id(candidate) -> LineUserId | None:
    raw_value = (candidate or {}).get("line_user_id")
    if isinstance(raw_value, LineUserId):
        return raw_value
    value = str(raw_value or "").strip()
    return LineUserId(value) if value else None


def _binding_line_user_id(binding) -> LineUserId:
    raw_value = binding.line_user_id
    return raw_value if isinstance(raw_value, LineUserId) else LineUserId(str(raw_value))


def _menu_reset_intent(request, retry_number: int = 0) -> OutboxIntent:
    payload = json.dumps(
        {
            "line_user_id": request.line_user_id.value,
            "provider_menu_id": request.provider_menu_id,
            "request_id": request.request_id,
        },
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    suffix = f":retry:{retry_number}" if retry_number else ""
    return OutboxIntent(
        "line_identity_revocation",
        str(request.request_id),
        IDENTITY_MENU_RESET_INTENT,
        payload,
        f"identity-menu-reset:{request.request_id}{suffix}",
    )


def _derived_key(key: IdempotencyKey, suffix: str) -> IdempotencyKey:
    digest = fingerprint_payload({"key": key.value, "suffix": suffix})
    return IdempotencyKey(f"identity-management:{digest.value}")


def _completion_key(request, manual: bool) -> IdempotencyKey:
    suffix = "manual" if manual else "provider"
    return IdempotencyKey(f"identity-revocation:{request.request_id}:{suffix}")


def _require_same_request(request, command) -> None:
    if request.line_user_id != command.line_user_id:
        raise RuntimeError("line_identity_revocation_idempotency_conflict")
    if command.subject_type is not None and request.subject_type != command.subject_type:
        raise RuntimeError("line_identity_revocation_idempotency_conflict")
    expected = (
        command.expected_version,
        command.actor.actor_id,
        command.reason,
        command.idempotency_key.value,
        command.correlation_id.value,
    )
    actual = (
        request.requested_binding_version,
        request.requested_by_actor_id,
        request.reason,
        request.idempotency_key,
        request.correlation_id,
    )
    if actual != expected:
        raise RuntimeError("line_identity_revocation_idempotency_conflict")


def _require_reason(reason: str) -> None:
    if not isinstance(reason, str) or len(reason) > 1000:
        raise ValueError("line_identity_revocation_reason_invalid")


def _audit(action: str, actor_id: str, request) -> LineAuditIntent:
    return LineAuditIntent(
        f"line.identity.revocation.{action}",
        actor_id,
        "line_identity_revocation_request",
        str(request.request_id),
    )


def _clear_owner_projection(unit_of_work, request) -> None:
    if request.subject_type.value == "customer":
        unit_of_work.customers.clear_customer(
            request.subject_reference,
            request.line_user_id,
        )
        return
    if request.subject_type.value == "staff":
        unit_of_work.staff.clear_staff(
            request.subject_reference,
            request.line_user_id,
        )
        return
    unit_of_work.admins.clear_admin(
        request.subject_reference,
        request.line_user_id,
    )


def _clear_binding_owner(unit_of_work, binding) -> None:
    line_user_id = _binding_line_user_id(binding)
    if binding.subject_type.value == "customer":
        unit_of_work.customers.clear_customer(binding.subject_reference, line_user_id)
        return
    if binding.subject_type.value == "staff":
        unit_of_work.staff.clear_staff(binding.subject_reference, line_user_id)
        return
    unit_of_work.admins.clear_admin(binding.subject_reference, line_user_id)


def _bind_replacement_owner(
    unit_of_work,
    binding,
    expected_current_line_user_id: LineUserId | None,
) -> None:
    if binding.subject_type.value == "customer":
        unit_of_work.customers.bind_customer(
            binding.subject_reference,
            binding.line_user_id,
            expected_current_line_user_id,
        )
        return
    if binding.subject_type.value == "staff":
        unit_of_work.staff.bind_staff(
            binding.subject_reference,
            binding.line_user_id,
            expected_current_line_user_id,
        )
        return
    unit_of_work.admins.bind_admin(
        binding.subject_reference,
        binding.line_user_id,
        expected_current_line_user_id,
    )


_COMPLETED_STATUSES = {
    LineIdentityRevocationStatus.COMPLETED,
    LineIdentityRevocationStatus.MANUAL_COMPLETED,
}


__all__ = ["IDENTITY_MENU_RESET_INTENT", "LineIdentityManagementApplication"]
