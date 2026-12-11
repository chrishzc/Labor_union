from collections import defaultdict

from infrastructure.mysql.root_obligation_settlement import root_obligation_is_open_sql

from infrastructure.mysql.staff_payable_correction_sql import (
    effective_staff_obligation_amount,
    selectable_staff_obligation,
    staff_obligation_funding_not_held,
)
from infrastructure.mysql.staff_payout_repository import (
    project_staff_funding_portions,
    project_staff_funding_settlements,
)
from subsystems.finance_import.query import BankPairingAmountScope


_SCOPE_LIMIT = 100


def load_bank_pairing_candidate_amounts(cursor, scopes: tuple[BankPairingAmountScope, ...]) -> dict:
    staff = tuple(dict.fromkeys((s.case_no, s.person_id) for s in scopes if s.purpose == "staff_salary"))
    clients = tuple(dict.fromkeys((s.case_no, s.person_id) for s in scopes if s.purpose != "staff_salary"))
    staff_rows = _staff_rows(cursor, staff)
    client_rows = _client_rows(cursor, clients)
    installments, settlements = _funding_rows(cursor, tuple(
        str(row["obligation_identity"]) for rows in staff_rows.values() for row in rows if row["obligation_status"] != "cancelled" and row["has_installments"]
    ))
    result = {}
    for scope in scopes:
        key = (scope.case_no, scope.person_id)
        if scope.purpose == "staff_salary":
            funding = {"sinopac": "client", "taishin": "subsidy"}.get(scope.bank)
            rows = staff_rows.get(key, ())
            result[scope] = _summary([
                _staff_remaining(row, funding, installments, settlements) for row in rows
                if row["obligation_status"] != "cancelled"
            ], previously_established=bool(rows))
        else:
            kinds = {"subsidy_return"} if scope.purpose == "client_subsidy_return" else {"refund", "adjustment"}
            rows = [row for row in client_rows.get(key, ()) if row["obligation_type"] in kinds]
            result[scope] = _summary([
                int(row["amount_due_ntd"]) for row in rows if row["obligation_status"] != "cancelled"
            ], previously_established=bool(rows))
    return result


def _scope_batches(keys):
    for offset in range(0, len(keys), _SCOPE_LIMIT):
        batch = keys[offset:offset + _SCOPE_LIMIT]
        yield ",".join("(%s,%s)" for _ in batch), tuple(value for key in batch for value in key)


def _staff_rows(cursor, keys):
    result = defaultdict(list)
    for placeholders, params in _scope_batches(keys):
        cursor.execute(
            "SELECT o.case_no,o.staff_id AS person_id,o.obligation_identity,o.status AS obligation_status,"
            + effective_staff_obligation_amount("o") + " AS total_ntd,"
            "p.staff_id AS projected_staff_id,p.net_paid_ntd,p.balance_ntd,p.status AS payout_status,"
            "h.confirmation_kind,h.amount_snapshot_ntd,"
            "EXISTS(SELECT 1 FROM historical_staff_payout_projections hp WHERE hp.obligation_identity=o.obligation_identity) AS has_historical_confirmation,"
            "EXISTS(SELECT 1 FROM staff_payout_obligation_links l WHERE l.obligation_identity=o.obligation_identity) AS has_links,"
            "EXISTS(SELECT 1 FROM staff_obligation_installments i WHERE i.obligation_identity=o.obligation_identity) AS has_installments,"
            "COALESCE((SELECT plan.scheme FROM finance_case_subsidy_plan_events plan WHERE plan.case_no=o.case_no "
            "ORDER BY plan.version DESC LIMIT 1),'')='split' AS requires_split,"
            + staff_obligation_funding_not_held("o") + " AS funding_not_held "
            "FROM staff_obligations o LEFT JOIN staff_payable_projections p ON p.obligation_identity=o.obligation_identity "
            "LEFT JOIN historical_staff_payout_projections h ON h.obligation_identity=o.obligation_identity "
            "AND h.amount_snapshot_ntd=" + effective_staff_obligation_amount("o")
            + " AND h.obligation_payroll_version=o.payroll_version "
            "WHERE o.direction='payable_to_staff' AND o.obligation_kind='service_pay' "
            "AND " + selectable_staff_obligation("o")
            + " AND " + root_obligation_is_open_sql("o.case_no", "o.obligation_identity", include_legacy=True)
            + f" AND (o.case_no,o.staff_id) IN ({placeholders})",
            params,
        )
        for row in cursor.fetchall():
            result[(str(row["case_no"]), int(row["person_id"]))].append(row)
    return result


def _client_rows(cursor, keys):
    result = defaultdict(list)
    for placeholders, params in _scope_batches(keys):
        cursor.execute(
            "SELECT o.case_no,orders.client_id AS person_id,o.obligation_type,o.amount_due_ntd,o.status AS obligation_status "
            "FROM client_obligations o JOIN orders ON orders.case_no=o.case_no "
            "WHERE o.direction='payable_to_client' "
            "AND o.obligation_type IN ('refund','adjustment','subsidy_return') "
            + "AND " + root_obligation_is_open_sql("o.case_no", "o.obligation_identity", include_legacy=True)
            + f" AND (o.case_no,orders.client_id) IN ({placeholders})",
            params,
        )
        for row in cursor.fetchall():
            result[(str(row["case_no"]), int(row["person_id"]))].append(row)
    return result


def _funding_rows(cursor, identities):
    installments, settlements = defaultdict(list), defaultdict(list)
    identities = tuple(dict.fromkeys(identities))
    for offset in range(0, len(identities), _SCOPE_LIMIT):
        batch = identities[offset:offset + _SCOPE_LIMIT]
        placeholders = ",".join("%s" for _ in batch)
        cursor.execute(
            "SELECT obligation_identity,funding_kind,amount_ntd,due_date FROM staff_obligation_installments "
            + f"WHERE obligation_identity IN ({placeholders})", batch,
        )
        for row in cursor.fetchall():
            installments[str(row["obligation_identity"])].append(row)
        cursor.execute(
            "SELECT l.obligation_identity,COALESCE(b.format_id,original_bank.format_id) AS format_id,"
            "SUM(CASE WHEN e.event_type='payout' THEN l.allocated_amount_ntd ELSE -l.allocated_amount_ntd END) AS settled_ntd "
            "FROM staff_payout_obligation_links l JOIN staff_payout_events e ON e.id=l.payout_event_id "
            "LEFT JOIN finance_import_rows b ON b.id=e.finance_import_row_id "
            "LEFT JOIN staff_payout_events original ON original.id=e.reversal_of_event_id "
            "LEFT JOIN finance_import_rows original_bank ON original_bank.id=original.finance_import_row_id "
            + f"WHERE l.obligation_identity IN ({placeholders}) "
            "GROUP BY l.obligation_identity,COALESCE(b.format_id,original_bank.format_id)", batch,
        )
        for row in cursor.fetchall():
            settlements[str(row["obligation_identity"])].append(row)
    return installments, settlements


def _staff_remaining(row, funding, installments, settlements) -> int | None:
    if (funding is None or not row["funding_not_held"] or row["payout_status"] in {"anomaly", "recovery_required"}
            or (row["has_links"] and row["net_paid_ntd"] is None)
            or (row["projected_staff_id"] is not None and row["projected_staff_id"] != row["person_id"])
            or (row["has_historical_confirmation"] and row["confirmation_kind"] is None)):
        return None
    total = int(row["total_ntd"])
    paid = int(row["net_paid_ntd"] or 0)
    balance = row["balance_ntd"]
    if balance is not None and int(balance) != total - paid:
        return None
    if row["confirmation_kind"] == "settled":
        return 0
    if row["confirmation_kind"] == "paid":
        paid += int(row["amount_snapshot_ntd"])
    if not 0 <= paid <= total:
        return None
    if not row["has_installments"]:
        return None if row["requires_split"] and total != paid else total - paid
    identity = str(row["obligation_identity"])
    parts = installments.get(identity, ())
    if not parts or len({part["funding_kind"] for part in parts}) != len(parts):
        return None
    paid_by_funding, unconfirmed = project_staff_funding_settlements(settlements.get(identity, ()))
    # Without a persisted allocation, settlement outside the established
    # funding portions cannot be assigned to this bank's portion.
    if any(amount for kind, amount in paid_by_funding.items()
           if not any(kind == part["funding_kind"] for part in parts)):
        return None
    portions = project_staff_funding_portions(
        parts, paid_by_funding, unconfirmed, settled_total=paid, amount_total=total,
    )
    if any(part.remaining_ntd is None for part in portions):
        return None
    return next((part.remaining_ntd for part in portions if part.funding_kind == funding), 0)


def _summary(values, *, previously_established):
    if not values:
        return {"status": "unknown" if previously_established else "not_established"}
    if any(value is None for value in values):
        return {"status": "unknown"}
    positive = [value for value in values if value is not None and value > 0]
    if len(positive) > 1:
        return {"status": "unknown"}
    return {"status": "known", "amount_ntd": positive[0] if positive else 0}
