"""Due-date-only Client Finance writes, borrowed by authorized outer transactions."""
from dataclasses import dataclass
from datetime import date
from hashlib import sha256
import json

from infrastructure.mysql.client_obligation_writer import ClientObligationWriter


STAGE_DATE_COLUMN = {
    "deposit": "deposit_due_date",
    "first": "first_payment_due_date",
    "second": "second_payment_due_date",
}
_PREFIXES = ("manual-installment-due-date:", "service-date-due-sync:", "contract_signing_date:")


@dataclass(frozen=True)
class DueDateWriteResult:
    resulting_account_version: int
    changed: bool
    cancelled_reminders: int


class DueDateWriteConflict(ValueError):
    pass


def _mutation_key(mutation_identity: str, case_no: str) -> str:
    prefix = next((p for p in _PREFIXES if mutation_identity.startswith(p)), None)
    if prefix is None or len(mutation_identity) == len(prefix):
        raise ValueError("client_due_date_mutation_identity_invalid")
    # Avoid truncated/reused identity suffixes when commands have long keys.
    return prefix + sha256(f"{case_no}:{mutation_identity}".encode()).hexdigest()


def persist_client_due_date_changes(
    cursor, case_no: str, *, due_dates: dict[str, date | None], actor: str, reason: str,
    mutation_identity: str, expected_account_version: int | None = None,
    target_obligation_identity: str | None = None,
) -> DueDateWriteResult:
    """Write only dates; caller must lock Orders and authorize eligible details.

    Terms, obligations, outbox and cancellation of old unsent tasks are atomic.
    The single case-level version advances once regardless of changed stages.
    The selected manual obligation never rewrites another obligation.
    """
    if not due_dates or not set(due_dates) <= STAGE_DATE_COLUMN.keys():
        raise ValueError("client_due_date_stages_invalid")
    if any(value is None and stage != "second" for stage, value in due_dates.items()):
        raise ValueError("client_due_date_required")
    if target_obligation_identity is not None and len(due_dates) != 1:
        raise ValueError("client_due_date_target_invalid")
    key = _mutation_key(mutation_identity, case_no)
    cursor.execute(
        "SELECT aggregate_version FROM client_finance_accounts WHERE case_no=%s FOR UPDATE", (case_no,),
    )
    account = cursor.fetchone()
    if not account:
        raise DueDateWriteConflict("client_finance_account_missing")
    version = int(account["aggregate_version"])
    if expected_account_version is not None and version != expected_account_version:
        raise DueDateWriteConflict("client_due_date_version_conflict")
    cursor.execute(
        "SELECT policy_version,client_hourly_rate_ntd,deposit_service_days,deposit_due_date,"
        "first_payment_due_date,second_payment_due_date,current_event_id "
        "FROM client_payment_terms WHERE case_no=%s FOR UPDATE", (case_no,),
    )
    terms = cursor.fetchone()
    if not terms:
        raise DueDateWriteConflict("client_finance_payment_terms_missing")
    stages = tuple(sorted(due_dates))
    marks = ",".join("%s" for _ in stages)
    cursor.execute(
        "SELECT o.obligation_identity,o.obligation_type,o.source_obligation_identity,o.due_date,"
        "o.current_event_id,e.after_amount_ntd,o.status FROM client_obligations o "
        "JOIN client_obligation_events e ON e.id=o.current_event_id "
        f"WHERE o.case_no=%s AND o.obligation_type IN ({marks}) "
        "AND o.direction='receivable_from_client' ORDER BY o.obligation_identity FOR UPDATE",
        (case_no, *stages),
    )
    rows = tuple(cursor.fetchall())
    if target_obligation_identity is not None:
        matching = [row for row in rows if row["obligation_identity"] == target_obligation_identity and row["status"] == "open"]
        if len(matching) != 1:
            raise DueDateWriteConflict("client_due_date_target_not_open")
        rows = tuple(matching)

    values = {column: terms[column] for column in STAGE_DATE_COLUMN.values()}
    values.update({STAGE_DATE_COLUMN[stage]: value for stage, value in due_dates.items()})
    changed_stages = {stage for stage, column in STAGE_DATE_COLUMN.items() if terms[column] != values[column]}
    changed_rows = [row for row in rows
                    if row["status"] == "open" and row["due_date"] != due_dates[row["obligation_type"]]]
    # A null second due date is meaningful only without a receivable.
    if any(due_dates[row["obligation_type"]] is None for row in changed_rows):
        raise DueDateWriteConflict("client_due_date_open_stage_requires_date")
    if not changed_stages and not changed_rows:
        return DueDateWriteResult(version, False, 0)

    if changed_stages:
        cursor.execute(
            "INSERT INTO client_payment_terms_events "
            "(case_no,policy_version,client_hourly_rate_ntd,deposit_service_days,deposit_due_date,"
            "first_payment_due_date,second_payment_due_date,expected_account_version,source_event_identity,"
            "idempotency_key,actor,reason) VALUES(%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
            (case_no, terms["policy_version"], terms["client_hourly_rate_ntd"], terms["deposit_service_days"],
             values["deposit_due_date"], values["first_payment_due_date"], values["second_payment_due_date"],
             version, key + ":terms", key + ":terms", actor, reason),
        )
        cursor.execute(
            "UPDATE client_payment_terms SET deposit_due_date=%s,first_payment_due_date=%s,"
            "second_payment_due_date=%s,current_event_id=%s WHERE case_no=%s AND current_event_id=%s",
            (values["deposit_due_date"], values["first_payment_due_date"], values["second_payment_due_date"],
             cursor.lastrowid, case_no, terms["current_event_id"]),
        )
        if cursor.rowcount != 1:
            raise DueDateWriteConflict("client_finance_payment_terms_conflict")

    for ordinal, row in enumerate(changed_rows, 1):
        stage, identity = row["obligation_type"], row["obligation_identity"]
        due = due_dates[stage]
        event_key = f"{key}:obligation:{ordinal}"
        nominal = int(row["after_amount_ntd"])
        cursor.execute(
            "INSERT INTO client_obligation_events "
            "(obligation_identity,case_no,obligation_type,direction,event_type,before_amount_ntd,after_amount_ntd,"
            "before_due_date,after_due_date,source_event_identity,source_obligation_identity,"
            "expected_account_version,idempotency_key,actor,reason) "
            "VALUES(%s,%s,%s,'receivable_from_client','adjusted',%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
            (identity, case_no, stage, nominal, nominal, row["due_date"], due, event_key,
             row["source_obligation_identity"], version, event_key, actor, reason),
        )
        try:
            ClientObligationWriter(cursor).replace_deposit_due_date(
                identity, due, int(cursor.lastrowid), int(row["current_event_id"]),
            )
        except RuntimeError as error:
            if str(error) != "client_obligation_conflict":
                raise
            raise DueDateWriteConflict("client_obligation_conflict") from error
        changed_stages.add(stage)

    result_version = version + 1
    cursor.execute(
        "UPDATE client_finance_accounts SET aggregate_version=%s WHERE case_no=%s AND aggregate_version=%s",
        (result_version, case_no, version),
    )
    if cursor.rowcount != 1:
        raise DueDateWriteConflict("client_due_date_version_conflict")
    cursor.execute(
        "INSERT INTO client_finance_outbox(case_no,intent_type,intent_key,payload_snapshot) "
        "VALUES(%s,'projection_refresh',%s,%s)",
        (case_no, key + ":outbox", json.dumps({"case_no": case_no, "account_version": result_version})),
    )
    # Invalidate only reminders whose obligation date changed. A terms-only
    # repair with already-aligned obligations must not cancel current cards;
    # their reference/key did not change and the worker could not requeue them.
    reminder_stages = {row["obligation_type"] for row in changed_rows}
    reminder_stages |= changed_stages - {row["obligation_type"] for row in rows}
    changed_ids = tuple(row["obligation_identity"] for row in changed_rows)
    first_ids = tuple(row["obligation_identity"] for row in changed_rows if row["obligation_type"] == "first")
    return DueDateWriteResult(
        result_version, True, _cancel_unsent_reminders(cursor, case_no, reminder_stages, changed_ids, first_ids,
                                                      signing=key.startswith("contract_signing_date:")),
    )


def _cancel_unsent_reminders(cursor, case_no, stages, identities, first_ids, *, signing):
    predicates, args = [], []
    if identities:
        marks = ",".join("%s" for _ in identities)
        predicates.append(
            "(source_aggregate_type IN ('client_payment_initial_reminder','client_payment_automatic_followup',"
            "'manual_payment_overdue_reminder','manual_case_payment_reminder') "
            f"AND source_aggregate_identity IN ({marks}))"
        )
        args.extend(identities)
    # Opening greeting includes the first-payment due date when its immutable
    # reference binds that exact obligation. Preserve greeting-only tasks.
    for identity in first_ids:
        predicates.append("(source_aggregate_type='order_service_start_greeting' AND source_aggregate_identity=%s AND correlation_id LIKE %s)")
        args.extend((case_no, f"opening-greeting:%:{sha256(identity.encode()).hexdigest()}:%"))
    if "deposit" in stages:
        predicates.append("(source_aggregate_type='client_deposit_reminder' AND SUBSTRING_INDEX(source_aggregate_identity,':',1)=%s)")
        args.append(case_no)
    if "second" in stages:
        predicates.append("(source_aggregate_type='client_second_payment_reminder' AND source_aggregate_identity=%s)")
        args.append(case_no)
    if not predicates:
        return 0
    cursor.execute(
        "UPDATE line_delivery_tasks SET processing_status='cancelled',error_code=%s,error_message=%s,"
        "lease_owner=NULL,lease_acquired_at_utc=NULL,lease_expires_at_utc=NULL,next_attempt_at_utc=NULL "
        "WHERE processing_status IN ('pending','retryable_failed') AND completed_attempts=0 AND ("
        + " OR ".join(predicates) + ")",
        ("superseded_by_signing_date" if signing else "superseded_by_payment_due_date",
         "簽約日／訂金應繳日已更新，取消舊版提醒" if signing else "期款應繳日已更新，取消舊版提醒", *args),
    )
    return int(cursor.rowcount or 0)
