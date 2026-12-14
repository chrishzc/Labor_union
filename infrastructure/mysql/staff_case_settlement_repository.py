"""Bounded, read-only staff settlement evidence shared by list and case detail."""
import json
from collections import defaultdict

from infrastructure.mysql.order_terms_read_model import (
    resolve_payroll_assignment_ancestry,
)
from infrastructure.mysql.staff_payable_correction_sql import (
    effective_staff_obligation_amount,
    selectable_staff_obligation,
    staff_obligation_funding_not_held,
)
from subsystems.finance_import.staff_case_settlement import (
    StaffSettlementFacts,
    StaffSettlementLine,
)

_ROSTERS = (
    "SELECT o.case_no,o.status,o.actual_start_date,agg.effective_generation_id,"
    "g.status='effective' AS generation_valid,("
    "EXISTS(SELECT 1 FROM case_staff_assignments a WHERE a.case_no=o.case_no "
    "AND a.generation_id=agg.effective_generation_id AND a.status IN ('planned','active','completed')) OR "
    "EXISTS(SELECT 1 FROM scheduling_command_receipts r WHERE r.case_no=o.case_no "
    "AND r.resulting_generation_id=agg.effective_generation_id)"
    ") AS formal "
    "FROM orders o LEFT JOIN scheduling_aggregates agg ON agg.case_no=o.case_no "
    "LEFT JOIN scheduling_generations g ON g.case_no=o.case_no AND g.id=agg.effective_generation_id "
    "WHERE o.case_no IN ({cases})"
)
_ASSIGNMENTS = (
    "SELECT agg.case_no,a.id,a.staff_id FROM scheduling_aggregates agg "
    "JOIN case_staff_assignments a ON a.case_no=agg.case_no AND a.generation_id=agg.effective_generation_id "
    "WHERE agg.case_no IN ({cases}) AND a.status IN ('planned','active','completed') AND EXISTS("
    "SELECT 1 FROM staff_schedule d WHERE d.case_no=a.case_no AND d.generation_id=a.generation_id "
    "AND d.assignment_id=a.id AND d.staff_id=a.staff_id AND d.effective_marker=1 AND d.is_work_day=1)"
)
_LEGACY = (
    "SELECT p.case_no,i.assignment_id AS id,i.staff_id FROM historical_service_day_projections p "
    "JOIN historical_service_day_events e ON e.case_no=p.case_no AND e.id=p.current_event_id "
    "JOIN historical_service_day_items i ON i.event_id=e.id "
    "JOIN case_staff_assignments a ON a.id=i.assignment_id AND a.case_no=p.case_no AND a.staff_id=i.staff_id "
    "WHERE p.case_no IN ({cases}) AND i.actual_service_hours>0"
)
_LINEAGE = (
    "SELECT child.case_no,l.new_assignment_id,l.old_assignment_identity,old.staff_id AS old_staff_id "
    "FROM scheduling_rebuild_lineage l JOIN case_staff_assignments child ON child.id=l.new_assignment_id "
    "JOIN case_staff_assignments old ON l.old_assignment_identity=CONCAT('assignment:',old.id) "
    "WHERE child.case_no IN ({cases}) AND old.case_no=child.case_no ORDER BY l.new_assignment_id,l.lineage_ordinal"
)
_EXPECTED = effective_staff_obligation_amount("o")
_ROOTS = (
    "SELECT o.case_no,o.obligation_identity,o.assignment_id,o.staff_id,o.obligation_kind,"
    f"{_EXPECTED} AS expected_ntd,"
    "COALESCE((SELECT SUM(CASE WHEN p.event_type='payout' THEN l.allocated_amount_ntd ELSE -l.allocated_amount_ntd END) "
    "FROM staff_payout_obligation_links l JOIN staff_payout_events p ON p.id=l.payout_event_id AND p.staff_id=o.staff_id "
    "WHERE l.obligation_identity=o.obligation_identity),0) AS actual_ntd,"
    "EXISTS(SELECT 1 FROM staff_payout_obligation_links l JOIN staff_payout_events p ON p.id=l.payout_event_id "
    "WHERE l.obligation_identity=o.obligation_identity AND p.staff_id<>o.staff_id) AS foreign_payout,"
    "p.net_paid_ntd AS projected_ntd,p.status AS payout_status,"
    "COALESCE((SELECT CASE WHEN COUNT(*)=1 THEN MAX(r.original_amount_ntd) END FROM staff_overpayment_recoveries r "
    "WHERE r.staff_id=o.staff_id AND r.remaining_amount_ntd=0 AND JSON_LENGTH(r.source_obligation_identities)=1 "
    "AND JSON_CONTAINS(r.source_obligation_identities,JSON_QUOTE(o.obligation_identity))),0) AS disposed_overpayment_ntd,"
    "h.confirmation_kind,h.amount_snapshot_ntd,old.obligation_identity IS NOT NULL AS stale_history,"
    "EXISTS(SELECT 1 FROM staff_obligation_installments i WHERE i.obligation_identity=o.obligation_identity) AS has_installments,"
    "COALESCE((SELECT SUM(i.amount_ntd) FROM staff_obligation_installments i "
    "WHERE i.obligation_identity=o.obligation_identity),0) AS funding_total,"
    f"{staff_obligation_funding_not_held('o')} AS funding_not_held "
    "FROM staff_obligations o "
    "LEFT JOIN staff_payable_projections p ON p.obligation_identity=o.obligation_identity "
    "LEFT JOIN historical_staff_payout_projections h ON h.obligation_identity=o.obligation_identity "
    "AND h.case_no=o.case_no AND h.staff_id=o.staff_id "
    f"AND h.amount_snapshot_ntd={_EXPECTED} AND h.obligation_payroll_version=o.payroll_version "
    "LEFT JOIN historical_staff_payout_projections old ON old.obligation_identity=o.obligation_identity "
    "AND h.obligation_identity IS NULL "
    "WHERE o.case_no IN ({cases}) AND o.direction='payable_to_staff' AND o.status<>'cancelled' AND "
    + selectable_staff_obligation("o")
)
_RECOVERIES = (
    "SELECT DISTINCT o.case_no FROM staff_obligations o JOIN staff_overpayment_recoveries r "
    "ON JSON_CONTAINS(r.source_obligation_identities,JSON_QUOTE(o.obligation_identity)) "
    "WHERE o.case_no IN ({cases}) AND r.remaining_amount_ntd>0"
)


_READS = (
    ("roster", _ROSTERS, ("status", "actual_start_date", "formal", "generation_valid")),
    ("formal", _ASSIGNMENTS, ("id", "staff_id")),
    ("legacy", _LEGACY, ("id", "staff_id")),
    ("lineage", _LINEAGE, ("new_assignment_id", "old_assignment_identity", "old_staff_id")),
    ("root", _ROOTS, ("obligation_identity", "assignment_id", "staff_id", "obligation_kind", "expected_ntd",
                      "actual_ntd", "foreign_payout", "projected_ntd", "payout_status", "disposed_overpayment_ntd",
                      "confirmation_kind", "amount_snapshot_ntd", "stale_history", "has_installments",
                      "funding_total", "funding_not_held")),
    ("recovery", _RECOVERIES, ()),
)


def _fetch_evidence(cursor, cases):
    grouped = defaultdict(lambda: defaultdict(list))
    if not cases:
        return grouped
    marks = ",".join("%s" for _ in cases)
    # All subqueries are restricted to one bounded case batch. One roundtrip
    # avoids paying six extra network exchanges on each list page.
    sql = " UNION ALL ".join(
        f"SELECT fact.case_no,'{kind}' AS staff_settlement_kind,JSON_OBJECT(" +
        ",".join(f"'{field}',fact.{field}" for field in fields) +
        f") AS payload FROM ({query.format(cases=marks)}) fact"
        for kind, query, fields in _READS
    )
    cursor.execute(sql, cases * len(_READS))
    for row in cursor.fetchall():
        grouped[row["staff_settlement_kind"]][row["case_no"]].append(json.loads(row["payload"]))
    return grouped


def _line(row):
    expected = int(row["expected_ntd"])
    actual = int(row["actual_ntd"])
    historical = row["confirmation_kind"]
    recognized = int(row["amount_snapshot_ntd"]) if historical == "settled" else 0
    return StaffSettlementLine(
        str(row["obligation_identity"]), int(row["assignment_id"]), int(row["staff_id"]), expected,
        actual + (int(row["amount_snapshot_ntd"]) if historical == "paid" else 0), recognized,
        funding_unverified=bool(row["foreign_payout"] or row["stale_history"]
                                or row["payout_status"] == "anomaly" or not row["funding_not_held"]
                                or (row["projected_ntd"] is not None and int(row["projected_ntd"]) != actual)
                                or (row["has_installments"] and int(row["funding_total"]) != expected)),
        service_principal=row["obligation_kind"] == "service_pay",
        disposed_overpayment_ntd=int(row["disposed_overpayment_ntd"]),
    )


def query_staff_case_settlement_batch(connection, cases):
    with connection.cursor() as cursor:
        grouped = _fetch_evidence(cursor, cases)
    roster = grouped["roster"]
    assignments, adopted = grouped["formal"], grouped["legacy"]
    lineage, roots, recoveries = grouped["lineage"], grouped["root"], grouped["recovery"]

    facts = {}
    for case in cases:
        row = roster[case][0] if roster[case] else {}
        if row.get("formal"):
            # An explicitly published but invalid generation is not a legacy case.
            work = assignments[case] if row.get("generation_valid") else ()
        else:
            work = adopted[case] if str(row.get("status", "")).startswith("歷史") else ()
        known = bool(work or (not row.get("formal") and row.get("status") == "成立後未服務"
                              and row.get("actual_start_date") is None))
        try:
            ancestry = resolve_payroll_assignment_ancestry(work, lineage[case])
        except ValueError:
            # Invalid owner lineage is not proof of payment coverage.
            known, ancestry = False, {}
        facts[case] = StaffSettlementFacts(
            tuple(_line(line) for line in roots[case]),
            tuple((int(item["id"]), int(item["staff_id"]), ancestry.get(int(item["id"]), ())) for item in work),
            known, bool(recoveries[case]), order_status=row.get("status"),
        )
    return facts


def query_staff_case_settlement(connection, case_no):
    return query_staff_case_settlement_batch(connection, (case_no,))[case_no]
