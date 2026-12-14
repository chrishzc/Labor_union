"""Detect the published assignment schedule, not imported work-day evidence alone."""

_FORMAL_GENERATION = """
CASE WHEN EXISTS (
  SELECT 1 FROM case_staff_assignments linked
   WHERE linked.case_no=agg.case_no AND linked.generation_id=agg.effective_generation_id
     AND linked.status IN ('planned','active','completed')
) OR EXISTS (
  SELECT 1 FROM scheduling_command_receipts schedule_receipt
   WHERE schedule_receipt.case_no=agg.case_no AND schedule_receipt.resulting_generation_id=agg.effective_generation_id
) THEN agg.effective_generation_id END AS effective_generation_id
"""


def formal_payroll_generation_sql() -> str:
    """SELECT expression on a scheduling_aggregates alias named agg."""
    return _FORMAL_GENERATION


def find_formal_payroll_generation(cursor, case_no: str, *, lock: bool) -> int | None:
    # A receipt with missing/invalid assignments is still a formal source. Its
    # consumer must reject the incomplete facts rather than fall back to history.
    cursor.execute(
        f"SELECT {_FORMAL_GENERATION} FROM scheduling_aggregates agg WHERE agg.case_no=%s"
        + (" FOR UPDATE" if lock else ""), (case_no,),
    )
    row = cursor.fetchone()
    return None if row is None else row["effective_generation_id"]
