"""MySQL adapter for correction of an individually unpaid first/second due date."""
from dataclasses import asdict
from datetime import date
import json

from domains.client_finance.installment_due_date import (
    InstallmentDueDateConflict, InstallmentDueDateFact, InstallmentDueDateNotFound,
    eligible_due_date_candidates,
)
from infrastructure.mysql.admin_command_repository import AdminCommandRepository
from infrastructure.mysql.client_finance_due_date_writer import persist_client_due_date_changes
from infrastructure.mysql.client_obligation_writer import classify_client_obligation_mutability
from shared_kernel.fingerprints import fingerprint_payload
from subsystems.client_finance.installment_due_date_workflow import (
    AdjustInstallmentDueDate, InstallmentDueDateQuery, InstallmentDueDateReceipt,
)

_FAMILY = "client-installment-due-date"


def _fingerprint(command: AdjustInstallmentDueDate) -> str:
    return fingerprint_payload({
        "case_no": command.case_no, "obligation_identity": command.obligation_identity,
        "new_due_date": command.new_due_date.isoformat(),
        "expected_account_version": command.expected_account_version,
        "reason": command.reason, "actor": command.actor,
    }).value


class MySqlInstallmentDueDateRepository:
    def __init__(self, connection):
        self.connection = connection
        self.commands = AdminCommandRepository(connection)

    def query(self, case_no, *, lock=False):
        suffix = " FOR UPDATE" if lock else ""
        with self.connection.cursor() as cursor:
            cursor.execute("SELECT status,actual_start_date,start_date FROM orders WHERE case_no=%s" + suffix, (case_no,))
            order = cursor.fetchone()
            if not order:
                raise InstallmentDueDateNotFound("client_finance_case_not_found")
            cursor.execute("SELECT aggregate_version FROM client_finance_accounts WHERE case_no=%s" + suffix, (case_no,))
            account = cursor.fetchone()
            if not account:
                raise InstallmentDueDateNotFound("client_finance_account_missing")
            cursor.execute("SELECT current_event_id FROM client_payment_terms WHERE case_no=%s" + suffix, (case_no,))
            has_terms = cursor.fetchone() is not None
            historical = str(order["status"]).startswith("歷史")
            candidates = ()
            if has_terms and not historical:
                mutability = classify_client_obligation_mutability(cursor, case_no, lock=lock)
                cursor.execute(
                    "SELECT o.obligation_identity,o.obligation_type,o.direction,o.due_date,o.status,"
                    "o.amount_due_ntd,e.after_amount_ntd AS nominal_ntd "
                    "FROM client_obligations o JOIN client_obligation_events e ON e.id=o.current_event_id "
                    "WHERE o.case_no=%s AND o.obligation_type IN ('first','second') "
                    "ORDER BY o.obligation_identity" + suffix, (case_no,),
                )
                facts = tuple(InstallmentDueDateFact(
                    row["obligation_identity"], row["obligation_type"], row["direction"], row["due_date"],
                    row["status"], int(row["amount_due_ntd"]), int(row["nominal_ntd"]),
                    mutability.permits_repricing(row["obligation_identity"]),
                ) for row in cursor.fetchall())
                candidates = eligible_due_date_candidates(
                    facts, historical=historical, root_closed=mutability.root_closed, has_terms=has_terms,
                )
            return InstallmentDueDateQuery(
                case_no, int(account["aggregate_version"]),
                order["actual_start_date"] or order["start_date"], candidates,
            )

    def replay(self, command):
        fingerprint = _fingerprint(command)
        claim = self.commands.claim_receipt(_FAMILY, command.key, fingerprint)
        if claim == "conflict":
            raise InstallmentDueDateConflict("client_due_date_idempotency_conflict")
        stored = self.commands.load_receipt(_FAMILY, command.key)
        if stored is None:
            if claim == "replay":
                # A successful claim and receipt are in the same transaction.
                # Do not guess when historical claim evidence is incomplete.
                raise InstallmentDueDateConflict("client_due_date_receipt_missing")
            return None
        if stored["request_fingerprint"] != fingerprint:
            raise InstallmentDueDateConflict("client_due_date_idempotency_conflict")
        raw = stored["result_snapshot"]
        result = json.loads(raw) if isinstance(raw, str) else raw
        return InstallmentDueDateReceipt(
            result["case_no"], result["obligation_identity"],
            date.fromisoformat(result["old_due_date"]) if result["old_due_date"] else None,
            date.fromisoformat(result["new_due_date"]), int(result["resulting_account_version"]),
            bool(result["changed"]), int(result["cancelled_reminders"]),
        )

    def persist(self, command, candidate):
        with self.connection.cursor() as cursor:
            result = persist_client_due_date_changes(
                cursor, command.case_no, due_dates={candidate.obligation_type: command.new_due_date},
                actor=command.actor, reason=command.reason,
                mutation_identity=f"manual-installment-due-date:{command.key}",
                expected_account_version=command.expected_account_version,
                target_obligation_identity=command.obligation_identity,
            )
        receipt = InstallmentDueDateReceipt(
            command.case_no, command.obligation_identity, candidate.due_date, command.new_due_date,
            result.resulting_account_version, result.changed, result.cancelled_reminders,
        )
        payload = asdict(receipt)
        payload["old_due_date"] = receipt.old_due_date.isoformat() if receipt.old_due_date else None
        payload["new_due_date"] = receipt.new_due_date.isoformat()
        fingerprint = _fingerprint(command)
        self.commands.save_receipt(
            _FAMILY, command.key, fingerprint, fingerprint, command.actor, command.reason, payload,
        )
        return receipt
