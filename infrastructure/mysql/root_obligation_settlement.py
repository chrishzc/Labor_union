"""MySQL predicate for a formal obligation closed by a Root noncash event."""

def root_obligation_is_open_sql(case_no: str, identity: str, *, include_legacy: bool = False) -> str:
    # The amount is matched by obligation, never by the case marker alone.
    # A settled identity is never exported at its original amount again.
    legacy = "JSON_EXTRACT(m.accounting_snapshot,'$.line_settlement_recorded') IS NULL OR" if include_legacy else ""
    return f"""
NOT EXISTS (
    SELECT 1 FROM finance_case_accounting_markers m
    WHERE m.case_no = {case_no}
      AND (
        {legacy} EXISTS (
          SELECT 1 FROM JSON_TABLE(
            m.accounting_snapshot, '$.amounts[*]' COLUMNS (
              line_identity VARCHAR(255) PATH '$.identity',
              settled_ntd BIGINT PATH '$.root_settled_ntd' DEFAULT '0' ON EMPTY
            )
          ) root_line
          WHERE CAST(root_line.line_identity AS BINARY) = CAST({identity} AS BINARY)
            AND root_line.settled_ntd > 0
        )
      )
)
"""


def root_accounting_is_closed(connection, case_no: str) -> bool:
    """Use the same aggregate closure as the accounting list for a known marker."""
    from infrastructure.mysql.accounting_workspace_repository import build_accounting_workspace

    workspace = build_accounting_workspace(connection, include_staff_availability=False)
    marker = workspace.state.marker(case_no)
    return marker is not None and workspace.root_close_balances_cleared(marker)


def has_root_accounting_marker_sql(case_no: str) -> str:
    return f"EXISTS (SELECT 1 FROM finance_case_accounting_markers m WHERE m.case_no={case_no})"
