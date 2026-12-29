"""MySQL facts and atomic persistence for canonical deposit reversal."""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date
import hashlib
import json
from typing import Iterator, Mapping

from pymysql.err import IntegrityError, OperationalError

from domains.client_finance.deposit_lifecycle import DepositLifecycleEvent
from infrastructure.mysql.client_ledger_allocation_sql import current_receipt_allocation_total
from infrastructure.mysql.client_obligation_writer import ClientObligationWriter
from infrastructure.mysql.unit_of_work import MySqlUnitOfWork
from shared_kernel.fingerprints import PreviewFingerprint
from subsystems.client_finance.deposit_reversal_workflow import (
    DepositReversalApplyRequest,
    DepositReversalCandidates,
    DepositReversalReceiptCandidate,
    DepositReversalFacts,
    DepositReversalReceipt,
    StoredDepositReversalReceipt,
)
_RETRYABLE_MYSQL_CODES = frozenset({1205, 1213})
_REVIEW_REQUIRED = "deposit_reversal_source_allocation_requires_review"
_TARGET_INVALID = "deposit_reversal_target_invalid"


class ClientDepositReversalRepositoryUnavailable(RuntimeError):
    """Signals a transient MySQL failure that permits exact command retry."""


class ClientDepositReversalMySqlUnitOfWork(MySqlUnitOfWork):
    def __enter__(self):
        try:
            return super().__enter__()
        except OperationalError as error:
            _raise_if_retryable(error)
            raise

    def commit(self) -> None:
        try:
            super().commit()
        except OperationalError as error:
            _raise_if_retryable(error)
            raise


class MySqlClientDepositReversalRepository:
    def __init__(self, connection) -> None:
        self._connection = connection
        self._request: DepositReversalApplyRequest | None = None
        self._reversal_ledger_entry_id: int | None = None
        self._loaded: _CurrentDeposit | None = None

    def bind_apply_request(self, request: DepositReversalApplyRequest) -> None:
        self._request = request

    def clear_apply_request(self) -> None:
        self._request = None
        self._reversal_ledger_entry_id = None
        self._loaded = None

    def query_candidates(self, case_no: str) -> DepositReversalCandidates:
        with _mysql_cursor(self._connection) as cursor:
            case, version, deposit = _load_current_deposit(cursor, case_no, for_update=False)
        if deposit is None:
            return DepositReversalCandidates(case, version, None, None, None, None, ())
        return DepositReversalCandidates(
            case, version, deposit.nominal, deposit.net, deposit.due,
            deposit.due == 0, deposit.candidates,
        )

    def load(self, selection, *, for_update):
        # The same reader and predicates drive both the candidate GET and the
        # write-side revalidation. A UI ledger ID grants no authority.
        self._loaded = None
        with _mysql_cursor(self._connection) as cursor:
            case, version, deposit = _load_current_deposit(cursor, selection.case_no, for_update=for_update)
            if deposit is None or version is None:
                raise ValueError(_TARGET_INVALID)
            target = next((item for item in deposit.candidates
                           if item.original_ledger_entry_id == selection.original_ledger_entry_id), None)
            if target is None:
                raise ValueError(_TARGET_INVALID)
            suffix = " FOR UPDATE" if for_update else ""
            confirmed = None
            if deposit.due == 0:
                cursor.execute(_CONTROL_SELECT_SQL + suffix, (case,))
                confirmed = _confirmed_identity(cursor.fetchone())
            facts = DepositReversalFacts(
                case, version, deposit.identity, deposit.nominal, deposit.due_date,
                deposit.settlement_identity, target.original_ledger_entry_id, target.amount_ntd,
                deposit.actual_start_exists,
                deposit.order_status in {"服務中", "訂單完成"},
                deposit.order_status == "訂單完成", confirmed,
                deposit.net, deposit.due,
            )
            self._loaded = deposit
        return facts

    def find_receipt(self, key):
        with _mysql_cursor(self._connection) as cursor:
            cursor.execute(_RECEIPT_SELECT_SQL, (key.value,))
            row = cursor.fetchone()
        return None if row is None else _stored_receipt(row)

    def append_reversal_ledger_entry(self, candidate) -> None:
        request = self._require_request()
        with _mysql_cursor(self._connection) as cursor:
            cursor.execute(
                _REVERSAL_LEDGER_INSERT_SQL,
                (
                    candidate.case_no,
                    candidate.reversal_amount_ntd,
                    candidate.reversal_occurred_on,
                    (candidate.reversed_settlement_identity or candidate.fingerprint).value,
                    candidate.original_ledger_entry_id,
                    _child_key(request, "reversal-ledger"),
                    request.actor.actor_id,
                    request.reason,
                ),
            )
            self._reversal_ledger_entry_id = int(cursor.lastrowid or 0)
            if self._reversal_ledger_entry_id < 1:
                raise RuntimeError("deposit reversal ledger identity was not generated")
            # Allocations are unsigned; the canonical reversal type supplies
            # the negative sign at every balance reader.
            cursor.execute(
                _REVERSAL_ALLOCATION_INSERT_SQL,
                (self._reversal_ledger_entry_id, candidate.deposit_obligation_identity,
                 candidate.reversal_amount_ntd, 1),
            )

    def reopen_deposit_obligation(self, candidate) -> None:
        request = self._require_request()
        deposit = self._require_loaded()
        with _mysql_cursor(self._connection) as cursor:
            cursor.execute(
                _OBLIGATION_EVENT_INSERT_SQL,
                (
                    candidate.deposit_obligation_identity,
                    candidate.case_no,
                    candidate.before_amount_due_ntd,
                    candidate.contracted_amount_ntd,
                    deposit.due_date,
                    deposit.due_date,
                    _child_key(request, "obligation-event"),
                    deposit.source_obligation_identity,
                    request.expected_account_version.value,
                    _child_key(request, "obligation"),
                    request.actor.actor_id,
                    request.reason,
                ),
            )
            event_id = int(cursor.lastrowid or 0)
            if event_id < 1:
                raise RuntimeError("deposit reversal obligation event was not generated")
            # The current event's after_amount remains the authoritative
            # nominal charge. Only the open balance grows by this receipt.
            ClientObligationWriter(cursor).replace_terms_detail(
                (
                    candidate.after_amount_due_ntd, deposit.due_date, "open", event_id,
                    candidate.resulting_account_version, candidate.deposit_obligation_identity,
                    candidate.case_no,
                ),
            )
            if int(cursor.rowcount) != 1:
                raise RuntimeError("deposit obligation changed during reversal")

    def replace_deposit_settlement(self, candidate) -> None:
        request = self._require_request()
        deposit = self._require_loaded()
        reversal_entry_id = self._require_reversal_entry_id()
        with _mysql_cursor(self._connection) as cursor:
            if current_receipt_allocation_total(cursor, candidate.case_no, candidate.deposit_obligation_identity) != candidate.after_net_received_ntd:
                raise ValueError(_REVIEW_REQUIRED)
            projection = deposit.projection
            if projection is None:
                # No previously settled identity is invented. A complete
                # ledger/root proof permits establishing an unsettled view.
                cursor.execute(
                    _DEPOSIT_SETTLEMENT_INSERT_SQL,
                    (candidate.case_no, candidate.deposit_obligation_identity,
                     candidate.contracted_amount_ntd, candidate.after_net_received_ntd,
                     candidate.fingerprint.value, candidate.resulting_account_version, reversal_entry_id),
                )
            else:
                cursor.execute(
                    _DEPOSIT_SETTLEMENT_REVERSE_SQL,
                    (candidate.after_net_received_ntd, candidate.fingerprint.value,
                     candidate.resulting_account_version, reversal_entry_id, candidate.case_no,
                     candidate.deposit_obligation_identity, int(projection["projection_version"])),
                )
            if int(cursor.rowcount) != 1:
                raise RuntimeError("deposit settlement changed during reversal")
            cursor.execute(
                _ACCOUNT_VERSION_UPDATE_SQL,
                (
                    candidate.resulting_account_version,
                    candidate.case_no,
                    request.expected_account_version.value,
                ),
            )
            if int(cursor.rowcount) != 1:
                raise RuntimeError("deposit reversal candidate is stale")

    def append_orders_lifecycle_intent(self, candidate) -> None:
        request = self._require_request()
        payload = {
            "case_no": candidate.case_no,
            "reversed_settlement_identity": candidate.reversed_settlement_identity.value,
            "reversal_occurred_on": candidate.reversal_occurred_on.isoformat(),
            "resulting_account_version": candidate.resulting_account_version,
            "preserve_service_state": candidate.lifecycle_impact.preserve_service_state,
            "require_actual_start_reconfirmation": candidate.lifecycle_impact.require_actual_start_reconfirmation,
        }
        self._append_outbox("orders_deposit_reversed", "orders-deposit", payload)

    def append_anomaly_intent(self, candidate) -> None:
        self._append_outbox(
            "anomaly_review_required",
            "deposit-reversal-anomaly",
            {"case_no": candidate.case_no, "code": candidate.lifecycle_impact.anomaly_code},
        )

    def append_projection_refresh(self, candidate) -> None:
        self._append_outbox(
            "projection_refresh", "deposit-reversal-projection",
            {"case_no": candidate.case_no, "account_version": candidate.resulting_account_version},
        )

    def save_receipt(self, key, stored_receipt) -> None:
        receipt = stored_receipt.receipt
        with _mysql_cursor(self._connection) as cursor:
            cursor.execute(
                _RECEIPT_INSERT_SQL,
                (
                    key.value,
                    stored_receipt.command_fingerprint.value,
                    self._require_request().preview_fingerprint.value,
                    receipt.case_no,
                    receipt.account_version,
                    _canonical_json(_receipt_payload(receipt)),
                ),
            )

    def _append_outbox(self, intent_type, purpose, payload) -> None:
        request = self._require_request()
        with _mysql_cursor(self._connection) as cursor:
            cursor.execute(
                _OUTBOX_INSERT_SQL,
                (
                    request.selection.case_no,
                    intent_type,
                    _outbox_key(request, purpose),
                    _canonical_json(payload),
                ),
            )

    def _require_request(self) -> DepositReversalApplyRequest:
        if self._request is None:
            raise RuntimeError("Deposit Reversal Apply request is not bound")
        return self._request

    def _require_loaded(self) -> _CurrentDeposit:
        if self._loaded is None:
            raise RuntimeError("deposit reversal facts are not loaded")
        return self._loaded

    def _require_reversal_entry_id(self) -> int:
        if self._reversal_ledger_entry_id is None:
            raise RuntimeError("deposit reversal ledger entry is missing")
        return self._reversal_ledger_entry_id


@contextmanager
def _mysql_cursor(connection) -> Iterator[object]:
    try:
        with connection.cursor() as cursor:
            yield cursor
    except OperationalError as error:
        _raise_if_retryable(error)
        raise
    except IntegrityError as error:
        if error.args and int(error.args[0]) == 1062:
            raise ClientDepositReversalRepositoryUnavailable(
                "concurrent deposit reversal requires exact retry"
            ) from error
        raise


def _raise_if_retryable(error: OperationalError) -> None:
    if error.args and int(error.args[0]) in _RETRYABLE_MYSQL_CODES:
        raise ClientDepositReversalRepositoryUnavailable(
            "deposit reversal is temporarily unavailable"
        ) from error


@dataclass(frozen=True, slots=True)
class _CurrentDeposit:
    identity: str
    nominal: int
    net: int
    due: int
    due_date: date | None
    source_obligation_identity: str | None
    settlement_identity: PreviewFingerprint | None
    projection: Mapping[str, object] | None
    order_status: str
    actual_start_exists: bool
    candidates: tuple[DepositReversalReceiptCandidate, ...]


@dataclass(slots=True)
class _ReceiptEvidence:
    row_id: int
    entry_type: str
    amount_ntd: int
    occurred_on: date
    reversal_of_id: int | None
    allocations: dict[str, int]


def _load_current_deposit(cursor, case_no, *, for_update):
    suffix = " FOR UPDATE" if for_update else ""
    # The account is the mutation mutex; explicit lock ordering is shared with
    # the ordinary receipt reversal path. Preview/GET allocate no new account.
    cursor.execute("SELECT case_no,status,actual_start_date FROM orders WHERE case_no=%s" + suffix, (case_no,))
    order = cursor.fetchone()
    if order is None:
        raise ValueError("deposit_reversal_case_not_found")
    case = str(order["case_no"])
    cursor.execute("SELECT aggregate_version FROM client_finance_accounts WHERE case_no=%s" + suffix, (case,))
    account = cursor.fetchone()
    version = None if account is None else int(account["aggregate_version"])
    if str(order["status"]).startswith("歷史訂單"):
        return case, version, None
    cursor.execute(_DEPOSIT_ROOT_SELECT_SQL + suffix, (case,))
    roots = tuple(cursor.fetchall())
    cursor.execute(_DEPOSIT_PROJECTION_SELECT_SQL + suffix, (case,))
    projection = cursor.fetchone()
    if not roots:
        if projection is not None:
            raise ValueError(_REVIEW_REQUIRED)
        return case, version, None
    if len(roots) != 1 or version is None:
        raise ValueError(_REVIEW_REQUIRED)
    root = roots[0]
    identity = str(root["obligation_identity"])
    if root["nominal"] is None or root["direction"] != "receivable_from_client":
        raise ValueError(_REVIEW_REQUIRED)
    nominal = int(root["nominal"])
    due = int(root["amount_due_ntd"])
    net, ledger, net_at, candidates = _load_receipt_history(cursor, case, identity, suffix)
    if net != current_receipt_allocation_total(cursor, case, identity):
        raise ValueError(_REVIEW_REQUIRED)
    # A cancelled or zero-value stage has no applicable receipt. Existing
    # money or an incompatible projection instead requires manual review.
    if nominal == 0 and due == 0 and net == 0 and projection is None:
        return case, version, None
    if (nominal <= 0 or net < 0 or due < 0 or due + net != nominal
            or root["status"] != ("settled" if due == 0 else "open")):
        raise ValueError(_REVIEW_REQUIRED)
    settlement_identity = _validate_projection(
        cursor, case, identity, nominal, due, version, projection, ledger, net_at, suffix,
    )
    return case, version, _CurrentDeposit(
        identity, nominal, net, due, root["due_date"], root["source_obligation_identity"],
        settlement_identity, projection, str(order["status"]), order["actual_start_date"] is not None,
        candidates,
    )


def _load_receipt_history(cursor, case, identity, suffix):
    # Include both the rows allocating this deposit and *all* reversals of
    # those originals. In particular a legacy reversal with missing allocation
    # cannot escape by being absent from the allocation join.
    cursor.execute(_DEPOSIT_HISTORY_SELECT_SQL + suffix, (identity, identity))
    entries = {}
    for row in cursor.fetchall():
        ledger_id = int(row["ledger_id"])
        if row["ledger_case_no"] != case:
            raise ValueError(_REVIEW_REQUIRED)
        if ledger_id not in entries:
            entries[ledger_id] = _ReceiptEvidence(
                ledger_id, str(row["entry_type"]), int(row["ledger_amount_ntd"]),
                row["occurred_on"], None if row["reversal_of_entry_id"] is None else int(row["reversal_of_entry_id"]),
                {},
            )
        evidence = entries[ledger_id]
        allocation_identity = row["allocated_identity"]
        if allocation_identity is None:
            continue
        if row["allocated_case_no"] != case or int(row["allocated_amount_ntd"]) <= 0:
            raise ValueError(_REVIEW_REQUIRED)
        amount = int(row["allocated_amount_ntd"])
        evidence.allocations[allocation_identity] = evidence.allocations.get(allocation_identity, 0) + amount

    reversed_ids = set()
    net, net_at = 0, {}
    for ledger_id, entry in entries.items():
        allocations = entry.allocations
        if (not allocations or identity not in allocations or entry.amount_ntd <= 0
                or sum(allocations.values()) > entry.amount_ntd):
            raise ValueError(_REVIEW_REQUIRED)
        if entry.entry_type == "receipt" and entry.reversal_of_id is None:
            net += allocations[identity]
        elif entry.entry_type == "reversal":
            original = entries.get(entry.reversal_of_id)
            if (original is None or original.row_id >= entry.row_id or original.entry_type != "receipt"
                    or original.reversal_of_id is not None or original.row_id in reversed_ids
                    or entry.amount_ntd != original.amount_ntd or allocations != original.allocations
                    or sum(allocations.values()) != entry.amount_ntd):
                raise ValueError(_REVIEW_REQUIRED)
            reversed_ids.add(original.row_id)
            net -= allocations[identity]
        else:
            raise ValueError(_REVIEW_REQUIRED)
        if net < 0:
            raise ValueError(_REVIEW_REQUIRED)
        net_at[ledger_id] = net

    # A mixed or overage receipt is not a pure full original deposit receipt.
    # It remains governed by the existing ordinary composite reversal owner.
    candidates = tuple(
        DepositReversalReceiptCandidate(entry.row_id, entry.occurred_on, entry.amount_ntd)
        for entry in entries.values()
        if entry.entry_type == "receipt" and entry.row_id not in reversed_ids
        and entry.allocations == {identity: entry.amount_ntd}
    )
    return net, entries, net_at, candidates


def _validate_projection(cursor, case, identity, nominal, due, version, projection, ledger, net_at, suffix):
    if projection is None:
        if due == 0:
            # The transition must be tied to a real, existing settlement.
            raise ValueError(_REVIEW_REQUIRED)
        return None
    state = "settled" if due == 0 else "unsettled"
    if (projection["deposit_obligation_identity"] != identity or projection["settlement_state"] != state
            or int(projection["contracted_amount_ntd"]) != nominal
            or not 0 < int(projection["projection_version"]) <= version):
        raise ValueError(_REVIEW_REQUIRED)
    projected_net = int(projection["allocated_net_amount_ntd"])
    latest_id = projection["latest_ledger_entry_id"]
    settlement = projection["settlement_identity"]
    if state == "settled":
        if projected_net != nominal or latest_id is None or settlement is None:
            raise ValueError(_REVIEW_REQUIRED)
        cursor.execute(
            "SELECT case_no,entry_type,reconciliation_reference FROM client_ledger_entries WHERE id=%s" + suffix,
            (latest_id,),
        )
        latest = cursor.fetchone()
        if (latest is None or latest["case_no"] != case or latest["entry_type"] != "receipt"
                or latest["reconciliation_reference"] != settlement
                or any(ledger_id > int(latest_id) for ledger_id in ledger)):
            raise ValueError(_REVIEW_REQUIRED)
        return PreviewFingerprint(str(settlement))
    if settlement is not None or not 0 <= projected_net < nominal:
        raise ValueError(_REVIEW_REQUIRED)
    # A later partial receipt need not have refreshed a prior unsettled view.
    # Its saved net still has to agree with the exact original ledger prefix.
    if latest_id is None:
        if projected_net != 0:
            raise ValueError(_REVIEW_REQUIRED)
    elif net_at.get(int(latest_id)) != projected_net:
        raise ValueError(_REVIEW_REQUIRED)
    return None


def _confirmed_identity(control):
    if control is None or control.get("state") != "cleared":
        return None
    value = control.get("deposit_settlement_identity_hash")
    return None if value is None else PreviewFingerprint(str(value))


def _mapping(value, name):
    if not isinstance(value, Mapping):
        raise TypeError(f"{name} is invalid")
    return value


def _stored_receipt(row):
    payload = _json_object(row["result_snapshot"])
    receipt = DepositReversalReceipt(
        str(payload["case_no"]),
        int(payload["account_version"]),
        int(payload["original_ledger_entry_id"]),
        int(payload["reversal_amount_ntd"]),
        None if payload.get("lifecycle_intent") is None else DepositLifecycleEvent(str(payload["lifecycle_intent"])),
        None if payload.get("anomaly_code") is None else str(payload["anomaly_code"]),
    )
    return StoredDepositReversalReceipt(
        PreviewFingerprint(str(row["command_fingerprint"])), receipt
    )


def _receipt_payload(receipt):
    return {
        "case_no": receipt.case_no,
        "account_version": receipt.account_version,
        "original_ledger_entry_id": receipt.original_ledger_entry_id,
        "reversal_amount_ntd": receipt.reversal_amount_ntd,
        "lifecycle_intent": None if receipt.lifecycle_intent is None else receipt.lifecycle_intent.value,
        "anomaly_code": receipt.anomaly_code,
    }


def _child_key(request, purpose):
    digest = hashlib.sha256(f"{request.idempotency_key.value}:{purpose}".encode()).hexdigest()
    return f"deposit-reversal:{digest}"


def _outbox_key(request, purpose):
    digest = hashlib.sha256(f"{request.idempotency_key.value}:{purpose}".encode()).hexdigest()
    return f"client-finance:{digest}"


def _canonical_json(payload):
    return json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _json_object(value):
    payload = json.loads(value) if isinstance(value, str) else value
    return _mapping(payload, "result snapshot")


_DEPOSIT_ROOT_SELECT_SQL = (
    "SELECT o.obligation_identity,o.amount_due_ntd,o.status,o.direction,o.due_date,"
    "o.source_obligation_identity,e.after_amount_ntd AS nominal "
    "FROM client_obligations o LEFT JOIN client_obligation_events e "
    "ON e.id=o.current_event_id AND e.case_no=o.case_no AND e.obligation_identity=o.obligation_identity "
    "AND e.obligation_type='deposit' AND e.direction='receivable_from_client' "
    "WHERE o.case_no=%s AND o.obligation_type='deposit'"
)
_DEPOSIT_PROJECTION_SELECT_SQL = (
    "SELECT deposit_obligation_identity,settlement_state,contracted_amount_ntd,allocated_net_amount_ntd,"
    "settlement_identity,projection_version,latest_ledger_entry_id "
    "FROM client_deposit_settlement_projection WHERE case_no=%s"
)
_DEPOSIT_HISTORY_SELECT_SQL = (
    "SELECT l.id AS ledger_id,l.case_no AS ledger_case_no,l.entry_type,l.amount_ntd AS ledger_amount_ntd,"
    "l.occurred_on,l.reversal_of_entry_id,a.obligation_identity AS allocated_identity,"
    "a.amount_ntd AS allocated_amount_ntd,o.case_no AS allocated_case_no "
    "FROM (SELECT da.ledger_entry_id AS ledger_id FROM client_ledger_obligation_allocations da "
    "WHERE da.obligation_identity=%s UNION "
    "SELECT reversal.id AS ledger_id FROM client_ledger_obligation_allocations original_da "
    "JOIN client_ledger_entries reversal ON reversal.reversal_of_entry_id=original_da.ledger_entry_id "
    "WHERE original_da.obligation_identity=%s) relevant "
    "JOIN client_ledger_entries l ON l.id=relevant.ledger_id "
    "LEFT JOIN client_ledger_obligation_allocations a ON a.ledger_entry_id=l.id "
    "LEFT JOIN client_obligations o ON o.obligation_identity=a.obligation_identity "
    "ORDER BY l.id,a.allocation_ordinal"
)
_CONTROL_SELECT_SQL = (
    "SELECT state,deposit_settlement_identity_hash "
    "FROM order_lifecycle_control_state "
    "WHERE case_no=%s AND control_type='actual_start_reconfirmation' "
    "AND control_key='actual_start_reconfirmation'"
)
_REVERSAL_LEDGER_INSERT_SQL = (
    "INSERT INTO client_ledger_entries "
    "(case_no,finance_import_row_id,entry_type,amount_ntd,occurred_on,"
    "reconciliation_reference,reversal_of_entry_id,idempotency_key,actor,reason) "
    "VALUES (%s,NULL,'reversal',%s,%s,%s,%s,%s,%s,%s)"
)
_REVERSAL_ALLOCATION_INSERT_SQL = (
    "INSERT INTO client_ledger_obligation_allocations "
    "(ledger_entry_id,obligation_identity,amount_ntd,allocation_ordinal) "
    "VALUES (%s,%s,%s,%s)"
)
_OBLIGATION_EVENT_INSERT_SQL = (
    "INSERT INTO client_obligation_events "
    "(obligation_identity,case_no,obligation_type,direction,event_type,"
    "before_amount_ntd,after_amount_ntd,before_due_date,after_due_date,"
    "source_event_identity,source_obligation_identity,expected_account_version,"
    "idempotency_key,actor,reason) "
    "VALUES (%s,%s,'deposit','receivable_from_client','reversed',%s,%s,%s,%s,"
    "%s,%s,%s,%s,%s,%s)"
)
_DEPOSIT_SETTLEMENT_INSERT_SQL = (
    "INSERT INTO client_deposit_settlement_projection "
    "(case_no,deposit_obligation_identity,settlement_state,contracted_amount_ntd,allocated_net_amount_ntd,"
    "settlement_identity,source_fingerprint,projection_version,latest_ledger_entry_id) "
    "VALUES (%s,%s,'unsettled',%s,%s,NULL,%s,%s,%s)"
)
_DEPOSIT_SETTLEMENT_REVERSE_SQL = (
    "UPDATE client_deposit_settlement_projection SET settlement_state='unsettled',"
    "allocated_net_amount_ntd=%s,settlement_identity=NULL,source_fingerprint=%s,"
    "projection_version=%s,latest_ledger_entry_id=%s "
    "WHERE case_no=%s AND deposit_obligation_identity=%s AND projection_version=%s"
)
_ACCOUNT_VERSION_UPDATE_SQL = (
    "UPDATE client_finance_accounts SET aggregate_version=%s "
    "WHERE case_no=%s AND aggregate_version=%s"
)
_OUTBOX_INSERT_SQL = (
    "INSERT INTO client_finance_outbox(case_no,intent_type,intent_key,payload_snapshot) "
    "VALUES (%s,%s,%s,%s)"
)
_RECEIPT_SELECT_SQL = (
    "SELECT command_fingerprint,result_snapshot FROM client_deposit_reversal_apply_receipts "
    "WHERE idempotency_key=%s FOR UPDATE"
)
_RECEIPT_INSERT_SQL = (
    "INSERT INTO client_deposit_reversal_apply_receipts "
    "(idempotency_key,command_fingerprint,preview_fingerprint,case_no,"
    "resulting_account_version,result_snapshot) VALUES (%s,%s,%s,%s,%s,%s)"
)
