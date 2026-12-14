"""
File: staging.py
Description: 建立 Finance batch、canonical row、occurrence 與初始分類 staging，不自行 commit。
"""

from __future__ import annotations

from datetime import date, datetime, time
from decimal import Decimal
import json
import unicodedata
from typing import Any, Mapping

from domains.finance_import.cancellation_code import (
    extract_sinopac_account_reference,
    extract_sinopac_memo_case_suffix,
    resolve_finance_cancellation_code,
    sinopac_memo_case_suffixes,
)
from domains.finance_import.transaction_classifier import (
    ORDINARY_REFUND_MEMO_MARKERS,
    TAISHIN_CASE_MEMO_REASON,
    TAISHIN_CLIENT_SUBSIDY_SHARED_NAME_REASON,
    TAISHIN_ORDINARY_REFUND_REASON,
    _is_same_month,
    classify_finance_transaction,
    extract_name_from_row_text,
)
from domains.finance_import.transaction_fingerprint import build_dedup_fingerprint
from subsystems.client_finance.virtual_account_resolution import (
    resolve_client_virtual_account,
    resolve_client_virtual_account_suffix,
)

MANUAL_BANK_CASE_REASON = "bank_case_requires_manual_pairing"
UNKNOWN_BANK_SUFFIX_REASON = "bank_case_suffix_not_found"
MANUAL_BANK_CASE_REASONS = (MANUAL_BANK_CASE_REASON, UNKNOWN_BANK_SUFFIX_REASON)


def bank_case_name_evidence(row, identity_maps, *, filter_recipient=True):
    """Derive the supported purpose and recipient IDs from the original bank name evidence."""
    source = {"memo": row.get("memo"), "format_id": row["format_id"]}
    staff_names = identity_maps.get("staff_name_identities") or {}
    client_names = identity_maps.get("client_name_identities") or {}
    staff = staff_names.get(extract_name_from_row_text(source, tuple(staff_names)), ())
    clients = client_names.get(extract_name_from_row_text(source, tuple(client_names)), ())
    memo = unicodedata.normalize("NFKC", row.get("memo") or "")
    if row["format_id"] == "taishin":
        if any(marker in memo for marker in ORDINARY_REFUND_MEMO_MARKERS):
            return ()
        if staff:
            return (("staff_salary", staff),)
        return (("client_subsidy_return", clients),) if clients else ()
    if filter_recipient and any(marker in memo for marker in ORDINARY_REFUND_MEMO_MARKERS):
        staff = ()
    refs = row.get("bank_references") or {}
    if isinstance(refs, str):
        refs = json.loads(refs)
    reference = extract_sinopac_account_reference(refs.get("交易參考編號") or refs.get("transaction_reference"))
    staff_accounts = (identity_maps.get("staff_accounts") or {}).get(reference, ())
    if filter_recipient and staff_accounts:
        staff = tuple(item for item in staff if item in staff_accounts)
    evidence = []
    if staff:
        evidence.append(("staff_salary", staff))
    if clients:
        evidence.append(("client_refund", clients))
    return tuple(evidence)


def _review_unresolved_outgoing(cursor, row, identity_maps):
    suffixes = sinopac_memo_case_suffixes(row.get("memo"))
    known = identity_maps.get("known_case_suffixes")
    if len(suffixes) == 1 and known is not None and not suffixes <= known:
        resolution = resolve_client_virtual_account_suffix(cursor, next(iter(suffixes)))
        if resolution.get("reason") == "case_not_found":
            if row["format_id"] == "sinopac":
                return "skip"
            names = bank_case_name_evidence(row, identity_maps, filter_recipient=False)
            return UNKNOWN_BANK_SUFFIX_REASON if names else "skip"
        if resolution.get("reason") == "case_not_unique" and bank_case_candidates(cursor, row, identity_maps):
            return MANUAL_BANK_CASE_REASON
    if suffixes:
        return None
    if bank_case_candidates(cursor, row, identity_maps):
        return MANUAL_BANK_CASE_REASON
    return None


def bank_case_candidates(cursor, row, identity_maps, *, recipient_evidence=None):
    from infrastructure.mysql.root_obligation_settlement import has_root_accounting_marker_sql, root_accounting_is_closed

    if row["direction"] != "outgoing":
        return ()
    suffixes = sinopac_memo_case_suffixes(row.get("memo"))
    if len(suffixes) > 1:
        return ()
    resolution = resolve_client_virtual_account_suffix(cursor, next(iter(suffixes))) if suffixes else None
    scoped_cases = ()
    if resolution:
        if resolution["result"] == "resolved":
            scoped_cases = (resolution["case_no"],)
        elif resolution.get("reason") == "case_not_unique":
            scoped_cases = resolve_client_virtual_account_suffix(cursor, next(iter(suffixes)), include_candidates=True).get("candidate_cases", ())
            if not scoped_cases:
                return ()
        elif resolution.get("reason") != "case_not_found":
            return ()
    candidates = []
    closed_by_root: dict[str, bool] = {}
    marker = has_root_accounting_marker_sql("candidate.case_no")
    if recipient_evidence is None:
        recipient_evidence = bank_case_name_evidence(row, identity_maps)
    for kind, ids in recipient_evidence:
        placeholders = ",".join("%s" for _ in ids)
        if kind == "staff_salary":
            sql = (
                "SELECT case_no,staff_id AS person_id FROM orders WHERE staff_id IN (" + placeholders + ") "
                "UNION SELECT case_no,staff_id FROM case_staff_assignments WHERE staff_id IN (" + placeholders + ") "
                "AND status IN ('planned','active','completed') "
                "UNION SELECT case_no,staff_id FROM staff_obligations WHERE staff_id IN (" + placeholders + ") "
                "AND direction='payable_to_staff' AND status<>'cancelled'"
            )
            cursor.execute(f"SELECT candidate.*, {marker} AS has_root_marker FROM ({sql}) candidate", (*ids, *ids, *ids))
        else:
            cursor.execute(
                f"SELECT case_no,client_id AS person_id,{has_root_accounting_marker_sql('orders.case_no')} AS has_root_marker "
                "FROM orders WHERE client_id IN (" + placeholders + ")", ids,
            )
        for candidate in cursor.fetchall():
            case_no = str(candidate["case_no"])
            if scoped_cases and case_no not in scoped_cases:
                continue
            if candidate.get("has_root_marker"):
                if case_no not in closed_by_root:
                    closed_by_root[case_no] = root_accounting_is_closed(cursor.connection, case_no)
                if closed_by_root[case_no]:
                    continue
            candidates.append({"case_no": case_no, "purpose": kind, "person_id": int(candidate["person_id"])})
    return tuple(sorted(candidates, key=lambda item: (item["case_no"], item["purpose"], item["person_id"])))


def dated_subsidy_refund_candidates(cursor, candidates, transaction_date):
    """Rank open, dated subsidy refunds for manual pairing, never for auto-dispatch."""
    from infrastructure.mysql.root_obligation_settlement import root_obligation_is_open_sql

    if not transaction_date or not candidates:
        return ()
    cases = tuple(dict.fromkeys(candidate['case_no'] for candidate in candidates))
    placeholders = ','.join('%s' for _ in cases)
    cursor.execute(
        "SELECT o.case_no,o.due_date FROM client_obligations o "
        f"WHERE o.case_no IN ({placeholders}) AND o.direction='payable_to_client' "
        "AND o.obligation_type='subsidy_return' AND o.status='open' AND o.amount_due_ntd>0 "
        "AND o.due_date IS NOT NULL AND "
        + root_obligation_is_open_sql("o.case_no", "o.obligation_identity", include_legacy=True), cases,
    )
    distance_by_case = {}
    for item in cursor.fetchall():
        distance = abs((_bank_due_date(item['due_date']) - _bank_due_date(transaction_date)).days)
        case_no = str(item['case_no'])
        distance_by_case[case_no] = min(distance, distance_by_case.get(case_no, distance))
    return tuple(sorted((candidate for candidate in candidates if candidate['case_no'] in distance_by_case),
        key=lambda candidate: (distance_by_case[candidate['case_no']], candidate['case_no'], candidate['person_id'])))


def _bank_due_date(value):
    return date.fromisoformat(value) if isinstance(value, str) else value



def sinopac_purpose_candidates(cursor, row, classification_type, evidence, target_identities, *, case_no=None):
    from infrastructure.mysql.root_obligation_settlement import has_root_accounting_marker_sql, root_accounting_is_closed

    if row["format_id"] not in {"sinopac", "taishin"} or row["direction"] != "outgoing":
        return ()
    is_subsidy_return = classification_type == "client_subsidy_return"
    if is_subsidy_return and row["format_id"] != "taishin":
        return ()
    if not is_subsidy_return and classification_type not in {"staff_payout", "staff_salary", "client_refund", "non_business_review"}:
        return ()
    committed_case = next((item.removeprefix("bank-paired-case:") for item in evidence
                          if item.startswith("bank-paired-case:")), None)
    if committed_case is not None:
        case_no = committed_case
    elif case_no is None:
        suffixes = sinopac_memo_case_suffixes(row.get("memo"))
        if suffixes:
            if len(suffixes) != 1:
                return ()
            resolution = resolve_client_virtual_account_suffix(cursor, next(iter(suffixes)))
            if resolution["result"] != "resolved":
                return ()
            case_no = resolution["case_no"]
        else:
            recipient_evidence = None
            if len(target_identities) == 1:
                target = target_identities[0]
                if classification_type in {"staff_payout", "staff_salary"} and target.startswith("staff:"):
                    recipient_evidence = (("staff_salary", (int(target[6:]),)),)
                elif classification_type in {"client_refund", "client_subsidy_return"} and target.startswith("client:"):
                    recipient_evidence = ((classification_type, (int(target[7:]),)),)
            if is_subsidy_return and recipient_evidence is None:
                return ()
            identity_maps = {}
            if recipient_evidence is None:
                from subsystems.finance_import.identity_maps import load_finance_identity_maps
                identity_maps = load_finance_identity_maps(cursor)
            cases = {candidate["case_no"] for candidate in bank_case_candidates(
                cursor, row, identity_maps, recipient_evidence=recipient_evidence,
            )}
            if len(cases) != 1:
                return ()
            case_no = cases.pop()
    marker = has_root_accounting_marker_sql("orders.case_no")
    cursor.execute(f"SELECT client_id,staff_id,{marker} AS has_root_marker FROM orders WHERE case_no=%s", (case_no,))
    order = cursor.fetchone()
    if order is None or (order.get("has_root_marker") and root_accounting_is_closed(cursor.connection, case_no)):
        return ()
    if is_subsidy_return and f"client:{order.get('client_id')}" not in target_identities:
        return ()
    candidates = []
    if classification_type != "client_refund" and order.get("client_id") is not None:
        candidates.append({"case_no": case_no, "purpose": "client_refund", "person_id": int(order["client_id"])})
    if classification_type not in {"staff_payout", "staff_salary"}:
        cursor.execute(
            "SELECT staff.id AS staff_id,staff.name FROM staff JOIN ("
            "SELECT staff_id FROM orders WHERE case_no=%s AND staff_id IS NOT NULL "
            "UNION SELECT staff_id FROM case_staff_assignments WHERE case_no=%s "
            "AND status IN ('planned','active','completed') "
            "UNION SELECT staff_id FROM staff_obligations WHERE case_no=%s "
            "AND direction='payable_to_staff' AND status<>'cancelled'"
            ") recipients ON recipients.staff_id=staff.id ORDER BY staff.id",
            (case_no, case_no, case_no),
        )
        staff_rows = cursor.fetchall()
        if not staff_rows and order.get("staff_id") is not None:
            cursor.execute("SELECT id AS staff_id, name FROM staff WHERE id=%s", (order["staff_id"],))
            staff_rows = cursor.fetchall()
        if not staff_rows:
            staff_ids = [int(t[6:]) for t in target_identities if t.startswith("staff:") and t[6:].isdigit()]
            if staff_ids:
                cursor.execute(
                    "SELECT id AS staff_id, name FROM staff WHERE id IN (" + ",".join("%s" for _ in staff_ids) + ")",
                    staff_ids,
                )
                staff_rows = cursor.fetchall()
        if is_subsidy_return and staff_rows:
            names = tuple(dict.fromkeys(item["name"] for item in staff_rows if item["name"]))
            name = extract_name_from_row_text({"memo": row.get("memo")}, names)
            verified = [item for item in staff_rows if item["name"] == name]
            staff_rows = verified if len(verified) == 1 else ()
        candidates.extend({"case_no": case_no, "purpose": "staff_salary", "person_id": int(item["staff_id"]),
                           "person_name": item["name"]}
                          for item in staff_rows)
    return tuple(candidates)


def _json_default(value: Any) -> str:
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, (datetime, date, time)):
        return value.isoformat()
    item = getattr(value, "item", None)
    if callable(item):
        converted = item()
        if isinstance(converted, Decimal):
            return str(converted)
        if isinstance(converted, (datetime, date, time)):
            return converted.isoformat()
        if isinstance(converted, (str, int, float, bool)) or converted is None:
            return converted
    raise TypeError(f"unsupported JSON value: {type(value).__name__}")


def _json(value: Any) -> str:
    return json.dumps(
        value,
        ensure_ascii=False,
        separators=(",", ":"),
        sort_keys=True,
        default=_json_default,
    )


def _matched_identity_ids(value: Any) -> list[Any]:
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except json.JSONDecodeError as exc:
            raise ValueError("stored matched_identity_ids must be valid JSON") from exc
    if not isinstance(value, list):
        raise ValueError("matched_identity_ids must be a JSON array")
    return value


def _append_occurrence(cursor: Any, batch_id: int, row_id: int, row: Mapping[str, Any]) -> None:
    cursor.execute(
        """INSERT INTO finance_import_occurrences (
               batch_id, finance_import_row_id, source_file,
               sheet_name, source_row, warnings
           ) VALUES (%s,%s,%s,%s,%s,%s)""",
        (
            batch_id,
            row_id,
            row.get("source_file"),
            row.get("sheet_name"),
            row.get("source_row"),
            _json(row.get("warnings")),
        ),
    )


def _identity_maps(
    identity_maps: Mapping[str, Any],
) -> tuple[
    Mapping[str, Any],
    Mapping[str, Any],
    Mapping[str, Any] | None,
    tuple[Any, ...],
    Mapping[str, Any],
    Mapping[str, Any],
    tuple[str, ...],
    tuple[Any, ...],
    tuple[str, ...],
    tuple[Any, ...],
    set[str] | frozenset[str] | None,
    set[str] | frozenset[str] | None,
]:
    if not isinstance(identity_maps, Mapping):
        raise ValueError("identity_maps must be a mapping")
    client_accounts = identity_maps.get("client_refund_accounts", {})
    staff_accounts = identity_maps.get("staff_accounts", {})
    subsidy_return_accounts = identity_maps.get("client_subsidy_return_accounts")
    receipt_candidates = identity_maps.get("client_receipt_candidates", ())
    staff_case_suffixes = identity_maps.get("staff_case_suffixes", {})
    client_refund_case_suffixes = identity_maps.get("client_refund_case_suffixes", {})
    all_client_names = tuple(identity_maps.get("all_client_names", ()))
    taishin_candidates = tuple(identity_maps.get("taishin_client_refund_candidates", ()))
    all_staff_names = tuple(identity_maps.get("all_staff_names", ()))
    staff_payout_candidates = tuple(identity_maps.get("staff_payout_candidates", ()))
    known_virtual_accounts = identity_maps.get("known_virtual_accounts")
    known_case_suffixes = identity_maps.get("known_case_suffixes")
    if not isinstance(client_accounts, Mapping) or not isinstance(
        staff_accounts, Mapping
    ):
        raise ValueError("identity account maps must be mappings")
    if subsidy_return_accounts is not None and not isinstance(
        subsidy_return_accounts, Mapping
    ):
        raise ValueError("identity account maps must be mappings")
    if not isinstance(receipt_candidates, tuple):
        raise ValueError("client receipt candidates must be a tuple")
    if not isinstance(staff_case_suffixes, Mapping) or not isinstance(
        client_refund_case_suffixes, Mapping
    ):
        raise ValueError("case suffix maps must be mappings")
    return (
        client_accounts,
        staff_accounts,
        subsidy_return_accounts,
        receipt_candidates,
        staff_case_suffixes,
        client_refund_case_suffixes,
        all_client_names,
        taishin_candidates,
        all_staff_names,
        staff_payout_candidates,
        known_virtual_accounts,
        known_case_suffixes,
    )


def classify_row_with_identity_maps(
    row: Mapping[str, Any],
    identity_maps: Mapping[str, Any],
) -> dict[str, Any]:
    (
        client_accounts,
        staff_accounts,
        subsidy_return_accounts,
        receipt_candidates,
        staff_case_suffixes,
        client_refund_case_suffixes,
        all_client_names,
        taishin_candidates,
        all_staff_names,
        staff_payout_candidates,
        known_virtual_accounts,
        known_case_suffixes,
    ) = _identity_maps(identity_maps)
    try:
        return classify_finance_transaction(
            row,
            client_accounts,
            staff_accounts,
            subsidy_return_accounts,
            receipt_candidates,
            staff_case_suffixes,
            client_refund_case_suffixes,
            all_client_names,
            taishin_candidates,
            all_staff_names,
            staff_payout_candidates,
            known_virtual_accounts,
            known_case_suffixes,
            staff_name_identities=identity_maps.get("staff_name_identities"),
            client_name_identities=identity_maps.get("client_name_identities"),
            client_case_suffixes=identity_maps.get("client_case_suffixes"),
        )
    except TypeError:
        return classify_finance_transaction(
            row,
            client_accounts,
            staff_accounts,
            subsidy_return_accounts,
            receipt_candidates,
        )


def _has_unique_import_case(cursor, row, classification, identity_maps):
    from domains.finance_import.transaction_classifier import TAISHIN_CLIENT_SUBSIDY_SHARED_NAME_REASON

    kind = classification["classification_type"]
    if kind == 'client_subsidy_return' and classification['reason'] == TAISHIN_CLIENT_SUBSIDY_SHARED_NAME_REASON:
        return True  # Preserve the bank row until the refund month resolves the case.
    if kind == "non_business_review":
        if (row["format_id"] in {"sinopac", "legacy"} and row["direction"] == "incoming"
                and classification["reason"] == "sinopac_staff_return_requires_matching"):
            cursor.execute(
                "SELECT DISTINCT staff_id FROM staff_bank_accounts WHERE account_no=%s AND is_primary=1",
                (classification["resolved_counterparty_account"],),
            )
            return tuple(item["staff_id"] for item in cursor.fetchall()) == tuple(classification["matched_identity_ids"])
        if (row["format_id"] == "taishin" and row["direction"] == "outgoing"
                and classification["reason"] == TAISHIN_CASE_MEMO_REASON):
            suffix = extract_sinopac_memo_case_suffix(row.get("memo"))
            return resolve_client_virtual_account_suffix(cursor, suffix)["result"] == "resolved"
        return False
    if kind == "government_subsidy":
        return True
    if kind == "client_receipt":
        code = resolve_finance_cancellation_code(row)["cancellation_code"]
        if code:
            known_accounts = identity_maps.get("known_virtual_accounts")
            if known_accounts is not None:
                return code in known_accounts
            return resolve_client_virtual_account(cursor, code)["result"] == "resolved"
    elif (row["direction"] == "outgoing" and sinopac_memo_case_suffixes(row.get("memo"))
          and kind not in {"staff_salary", "staff_legacy_subsidy"}):
        suffix = extract_sinopac_memo_case_suffix(row.get("memo"))
        resolved = resolve_client_virtual_account_suffix(cursor, suffix)
        if resolved['result'] != 'resolved':
            return False
        if kind in {'client_refund','client_subsidy_return'}:
            owners = classification['matched_identity_ids']
            cursor.execute('SELECT client_id FROM orders WHERE case_no=%s', (resolved['case_no'],))
            case = cursor.fetchone()
            return len(owners) == 1 and case is not None and int(case['client_id']) == owners[0]
        return True

    owner_ids = classification["matched_identity_ids"]
    if len(owner_ids) != 1:
        return False
    if (kind in {"staff_legacy_subsidy", "client_subsidy_return"} and row["format_id"] == "taishin"
            and row["direction"] == "outgoing" and not sinopac_memo_case_suffixes(row.get("memo"))):
        # A verified recipient does not imply a case. Preserve the classification
        # and let the owner prefer a unique due month or leave the row pending.
        return True
    owner_id = owner_ids[0]
    owner_column = "client_id"
    if kind in {"staff_salary", "staff_legacy_subsidy"}:
        owner_column = "staff_id"
        obligations = [item for item in identity_maps.get("staff_payout_candidates", ()) if item["staff_id"] == owner_id]
    elif kind == "client_receipt":
        cursor.execute(
            "SELECT o.case_no,o.due_date,o.amount_due_ntd FROM client_obligations o "
            "JOIN orders ord ON ord.case_no=o.case_no WHERE ord.client_id=%s "
            "AND o.direction='receivable_from_client' AND o.status='open' AND o.amount_due_ntd>0",
            (owner_id,),
        )
        obligations = cursor.fetchall()
        exact = [item for item in obligations if int(item["amount_due_ntd"]) == int(row["credit"])]
        if len(exact) == 1:
            return bool(exact[0]["case_no"])
    else:
        obligation_types = {"subsidy_return"} if kind == "client_subsidy_return" else {"refund", "adjustment"}
        obligations = [item for item in identity_maps.get("taishin_client_refund_candidates", ())
                       if item["client_id"] == owner_id and item["obligation_type"] in obligation_types]

    cases = {item["case_no"] for item in obligations if item.get("case_no")}
    cursor.execute(
        f"SELECT DISTINCT case_no FROM orders WHERE {owner_column}=%s",
        (owner_id,),
    )
    cases.update(str(item['case_no']) for item in cursor.fetchall())
    if owner_column == 'staff_id':
        cursor.execute("SELECT DISTINCT case_no FROM case_staff_assignments WHERE staff_id=%s "
                       "AND status IN ('planned','active','completed')", (owner_id,))
        cases.update(str(item['case_no']) for item in cursor.fetchall())
    suffixes = sinopac_memo_case_suffixes(row.get('memo'))
    if suffixes:
        if len(suffixes) != 1:
            return False
        resolved = resolve_client_virtual_account_suffix(cursor, next(iter(suffixes)))
        return resolved['result'] == 'resolved' and resolved['case_no'] in cases
    return len(cases) == 1


def stage_finance_rows(
    cursor: Any,
    normalized_result: Mapping[str, Any],
    identity_maps: Mapping[str, Any],
    *,
    business_only: bool = False,
) -> dict[str, Any]:
    """Keep source positions for new batch facts; count earlier-batch repeats in the receipt."""
    assert callable(getattr(cursor, "execute", None)), "cursor must provide execute()"
    if not isinstance(normalized_result, Mapping):
        raise ValueError("normalized_result must be a mapping")
    rows = normalized_result.get("normalized_rows")
    if not isinstance(rows, list):
        raise ValueError("normalized_rows must be a list")
    format_id = normalized_result.get("format_id")
    sheet_name = normalized_result.get("sheet_name")
    header_row = normalized_result.get("header_row")
    source_row_count = normalized_result.get("source_row_count", len(rows))
    if format_id not in {"legacy", "taishin", "sinopac"}:
        raise ValueError("normalized_result has an unsupported format_id")
    if not isinstance(sheet_name, str) or not sheet_name:
        raise ValueError("normalized_result must include sheet_name")
    if not isinstance(header_row, int) or isinstance(header_row, bool) or header_row < 1:
        raise ValueError("normalized_result must include a positive header_row")
    if (
        isinstance(source_row_count, bool)
        or not isinstance(source_row_count, int)
        or source_row_count < len(rows)
    ):
        raise ValueError("normalized_result source_row_count is invalid")
    _identity_maps(identity_maps)

    source_files = {row.get("source_file") for row in rows if isinstance(row, Mapping)}
    source_file = normalized_result.get("source_file")
    if source_file is None and len(source_files) == 1:
        source_file = next(iter(source_files))
    cursor.execute(
        """INSERT INTO finance_import_batches
           (format_id, source_file, sheet_name, header_row, row_count, status)
           VALUES (%s,%s,%s,%s,%s,'staged')""",
        (format_id, source_file, sheet_name, header_row, source_row_count),
    )
    batch_id = cursor.lastrowid
    if not batch_id:
        raise RuntimeError("finance import batch id was not generated")

    staged_rows = []
    inserted_fingerprints = set()
    columns = "id" if business_only else (
        "id, classification_type, matched_identity_ids, "
        "resolved_counterparty_account, reconciliation_status"
    )
    for row in rows:
        if not isinstance(row, Mapping):
            raise ValueError("each normalized row must be a mapping")
        if row.get("format_id") != format_id or row.get("sheet_name") != sheet_name:
            raise ValueError("normalized row metadata does not match its batch")

        dedup_fingerprint = build_dedup_fingerprint(row)
        cursor.execute(
            f"SELECT {columns} FROM finance_import_rows WHERE dedup_fingerprint=%s FOR UPDATE",
            (dedup_fingerprint,),
        )
        existing = cursor.fetchone()
        if existing is not None:
            if not isinstance(existing, Mapping):
                raise TypeError("cursor must return mapping rows")
            if dedup_fingerprint in inserted_fingerprints:
                _append_occurrence(cursor, batch_id, existing["id"], row)
            skipped = {
                "row_id": existing["id"],
                "dedup_fingerprint": dedup_fingerprint,
                "result": "skipped_existing",
            }
            if not business_only:
                skipped.update(
                    classification_type=existing["classification_type"],
                    matched_identity_ids=_matched_identity_ids(existing["matched_identity_ids"]),
                    resolved_counterparty_account=existing["resolved_counterparty_account"],
                    reconciliation_status=existing["reconciliation_status"],
                )
            staged_rows.append(skipped)
            continue

        if business_only:
            classification = classify_row_with_identity_maps(row, identity_maps)
            if classification["reason"] == TAISHIN_ORDINARY_REFUND_REASON:
                continue
            admitted = _has_unique_import_case(cursor, row, classification, identity_maps)
            reason = _review_unresolved_outgoing(cursor, row, identity_maps) if (
                row["direction"] == "outgoing"
                and classification["classification_type"] != "government_subsidy"
                and (not admitted or sinopac_memo_case_suffixes(row.get("memo")))
            ) else None
            if (not admitted and reason is None and row["format_id"] == "sinopac"
                    and row["direction"] == "outgoing"):
                suffix = extract_sinopac_memo_case_suffix(row.get("memo"))
                if suffix and resolve_client_virtual_account_suffix(cursor, suffix)["result"] == "resolved":
                    reason = MANUAL_BANK_CASE_REASON
            if reason == "skip" or (not admitted and reason is None):
                continue
            if reason:
                classification = {"classification_type": "non_business_review", "matched_identity_ids": [], "reason": reason}

        cursor.execute(
            """INSERT INTO finance_import_rows (
                   dedup_fingerprint, batch_id, format_id, source_file, source_bank_account,
                   sheet_name, source_row, source_reference,
                   transaction_date, transaction_time, posting_date, value_date,
                   debit, credit, direction, balance, currency,
                   summary, memo, counterparty_name, counterparty_account,
                   cancellation_code, bank_references, warnings, raw_payload,
                   reconciliation_status
                ) VALUES (
                   %s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,
                   %s,%s,%s,%s,%s,%s,%s,%s,%s,'pending'
                )""",
            (
                dedup_fingerprint,
                batch_id,
                row.get("format_id"),
                row.get("source_file"),
                row.get("source_bank_account"),
                row.get("sheet_name"),
                row.get("source_row"),
                row.get("source_reference"),
                row.get("transaction_date"),
                row.get("transaction_time"),
                row.get("posting_date"),
                row.get("value_date"),
                row.get("debit"),
                row.get("credit"),
                row.get("direction"),
                row.get("balance"),
                row.get("currency"),
                row.get("summary"),
                row.get("memo"),
                row.get("counterparty_name"),
                row.get("counterparty_account"),
                row.get("cancellation_code"),
                _json(row.get("bank_references")),
                _json(row.get("warnings")),
                _json(row.get("raw_payload")),
            ),
        )
        staged_row_id = cursor.lastrowid
        if not staged_row_id:
            raise RuntimeError("finance import row id was not generated")

        _append_occurrence(cursor, batch_id, staged_row_id, row)
        inserted_fingerprints.add(dedup_fingerprint)

        if not business_only:
            classification = classify_row_with_identity_maps(row, identity_maps)
        classification_type = classification["classification_type"]
        matched_identity_ids = classification.get("matched_identity_ids", [])
        resolved_counterparty_account = classification.get("resolved_counterparty_account")
        reason = classification.get("reason")
        cursor.execute(
            """UPDATE finance_import_rows
               SET classification_type=%s,
                   matched_identity_ids=%s,
                   resolved_counterparty_account=%s,
                   classification_reason=%s,
                   classified_at=CURRENT_TIMESTAMP
               WHERE id=%s""",
            (
                classification_type,
                _json(matched_identity_ids),
                resolved_counterparty_account,
                reason,
                staged_row_id,
            ),
        )
        staged_rows.append(
            {
                "row_id": staged_row_id,
                "dedup_fingerprint": dedup_fingerprint,
                "classification_type": classification_type,
                "matched_identity_ids": matched_identity_ids,
                "resolved_counterparty_account": resolved_counterparty_account,
                "reconciliation_status": "pending",
                "result": "inserted",
            }
        )

    if len(staged_rows) != source_row_count:
        cursor.execute(
            "UPDATE finance_import_batches SET row_count = %s WHERE id = %s",
            (len(staged_rows), batch_id),
        )

    return {"batch_id": batch_id, "staged_rows": staged_rows}
