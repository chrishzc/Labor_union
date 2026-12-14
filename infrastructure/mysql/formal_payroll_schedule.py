"""Detect the published assignment schedule, not imported work-day evidence alone."""

def formal_payroll_evidence_sql(aggregate: str = "agg") -> str:
    """Publication evidence is distinct from the validity of the selected generation."""
    return f"""(EXISTS (
      SELECT 1 FROM case_staff_assignments linked
       WHERE linked.case_no={aggregate}.case_no AND linked.generation_id={aggregate}.effective_generation_id
         AND linked.status IN ('planned','active','completed')
    ) OR EXISTS (
      SELECT 1 FROM scheduling_command_receipts schedule_receipt
       WHERE schedule_receipt.case_no={aggregate}.case_no
         AND schedule_receipt.resulting_generation_id={aggregate}.effective_generation_id
    ))"""


def formal_payroll_generation_sql(aggregate: str = "agg") -> str:
    """Return the published ID even if the assignment source is invalid."""
    return (
        f"CASE WHEN {formal_payroll_evidence_sql(aggregate)} "
        f"THEN {aggregate}.effective_generation_id END AS effective_generation_id"
    )


def find_formal_payroll_generation(cursor, case_no: str, *, lock: bool) -> int | None:
    # A receipt with missing/invalid assignments is still a formal source. Its
    # consumer must reject the incomplete facts rather than fall back to history.
    cursor.execute(
        f"SELECT {formal_payroll_generation_sql()} FROM scheduling_aggregates agg WHERE agg.case_no=%s"
        + (" FOR UPDATE" if lock else ""), (case_no,),
    )
    row = cursor.fetchone()
    return None if row is None else row["effective_generation_id"]
