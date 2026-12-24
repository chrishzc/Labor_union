"""MySQL writer for typed Payroll impact inside Orders Terms Apply."""

from __future__ import annotations

import json
from dataclasses import replace

from shared_kernel.fingerprints import fingerprint_payload
from subsystems.orders.terms_workflow import PayrollImpactPersistenceCommand
from subsystems.payroll.terms_impact import PayrollTermsActionKind
from infrastructure.mysql.effective_case_service_rate import (
    load_explicit_case_service_rate,
)


def _rebalanced_successor_installments(cursor, candidate, controlled, carry, *, early_end=False):
    unpaid_closures = tuple(
        action for action in candidate.actions
        if action.action is PayrollTermsActionKind.CLOSE_UNPAID
        and action.obligation_identity not in controlled
    )
    if not unpaid_closures:
        return {}

    from infrastructure.mysql.payroll_installments import (
        has_confirmed_payroll_split, validate_unpaid_installments_for_amount,
    )

    if not has_confirmed_payroll_split(cursor, candidate.case_no):
        return {}
    successors = {}
    for action in candidate.actions:
        if action.action is PayrollTermsActionKind.ESTABLISH:
            successors.setdefault((action.source_assignment_id, action.staff_id), []).append(action)
    from domains.payroll.installments import (
        rebalance_early_end_unpaid_installments, rebalance_unpaid_installments,
    )
    rebalance = rebalance_early_end_unpaid_installments if early_end else rebalance_unpaid_installments

    rebalanced = {}
    for action in unpaid_closures:
        matches = successors.get((action.source_assignment_id, action.staff_id), ())
        if not successors:
            continue
        control = carry.get(matches[0].obligation_identity) if len(matches) == 1 else None
        old_total = int(control["effective_ntd"]) if control else action.amount.amount
        portions = validate_unpaid_installments_for_amount(
            cursor, action.obligation_identity, old_total, old_total, for_update=True,
        )
        if not portions:
            continue
        if not matches and not any(p.funding_kind == "subsidy" and p.amount for p in portions):
            continue
        if len(matches) != 1:
            raise ValueError("staff_subsidy_split_schedule_changed")
        successor = matches[0]
        if successor.obligation_identity in rebalanced:
            raise ValueError("staff_subsidy_split_schedule_changed")
        new_total = old_total if control and control["amount_mode"] == "manual" else successor.amount.amount
        rebalanced[successor.obligation_identity] = rebalance(portions, old_total, new_total)
    return rebalanced


def persist_payroll_terms_impact(cursor, command) -> None:
    early_end = getattr(command, "early_end_unpaid_only", False)
    if early_end:
        if "staff_funding_review_required" in command.candidate.blockers:
            raise ValueError("staff_funding_review_required")
        from infrastructure.mysql.accounting_freeze import classify_staff_obligation_mutability
        mutability = classify_staff_obligation_mutability(cursor, command.candidate.case_no, lock=True)
        if mutability.root_closed:
            raise ValueError("payroll_root_accounting_closed")
        for action in command.candidate.actions:
            identity = action.source_obligation_identity or action.obligation_identity
            if not mutability.decision(identity).mutable:
                raise ValueError("payroll_early_end_protected_obligation")
    # Started-service shortening changes the dates and payable entitlement,
    # not the immutable assignment rate provenance. Scheduling has already
    # carried its exact source snapshot (including explicit rate overrides).
    # The calculation can separately use the effective bound pricing tiers.
    if not command.reuse_existing_assignments and not early_end:
        persist_payroll_rate_snapshots(cursor, command)
    from infrastructure.mysql.payroll_amount_correction_repository import controlled_payroll_terms,carry_payroll_amount_control
    controlled,carry=controlled_payroll_terms(cursor,command)
    split_pairs = getattr(command.candidate, "early_end_split_amounts", ()) if early_end else ()
    split_amounts = dict(split_pairs)
    funding_deferred = early_end and command.candidate.early_end_funding_deferred
    verified_installments = {}
    if split_amounts:
        from domains.payroll.installments import confirmed_subsidy_installments
        from infrastructure.mysql.accounting_due_date import select_effective_end_date

        establishments = tuple(action for action in command.candidate.actions
                               if action.action is PayrollTermsActionKind.ESTABLISH and action.amount.amount > 0)
        established = {action.candidate_assignment_key: action for action in establishments}
        if (len(establishments) != len(established) or len(split_pairs) != len(split_amounts)
                or set(split_amounts) != set(established)
                or funding_deferred or None in established):
            raise ValueError("staff_funding_review_required")
        end = select_effective_end_date(cursor, command.candidate.case_no)
        if end is None:
            raise ValueError("payroll_early_end_service_end_missing")
        for key, action in established.items():
            verified_installments[action.obligation_identity] = confirmed_subsidy_installments(
                action.amount.amount, split_amounts[key], action.due_date, end,
            )
    rebalanced = {} if split_amounts or funding_deferred else _rebalanced_successor_installments(
        cursor, command.candidate, controlled, carry, early_end=early_end,
    )
    from infrastructure.mysql.payroll_installments import carry_rebalanced_installments
    for ordinal, action in enumerate(command.candidate.actions, start=1):
        if (action.source_obligation_identity or action.obligation_identity) in controlled:
            continue
        if not _action_requires_event(action):
            continue
        event_id = _append_obligation_event(cursor, command, action, ordinal)
        _persist_projection(cursor, command, action, event_id)
        if action.obligation_identity in carry:
            carry_payroll_amount_control(cursor,command,action,carry[action.obligation_identity])
        if action.obligation_identity in verified_installments:
            carry_rebalanced_installments(cursor, action.obligation_identity, verified_installments[action.obligation_identity])
        if action.obligation_identity in rebalanced:
            installments = rebalanced[action.obligation_identity]
            effective = sum(portion.amount for portion in installments)
            if effective != action.amount.amount:
                from infrastructure.mysql.staff_payable_refresh_writer import set_unpaid_staff_projection_amount

                set_unpaid_staff_projection_amount(cursor, action.obligation_identity, effective)
            carry_rebalanced_installments(cursor, action.obligation_identity, installments)
    _advance_payroll_version(cursor, command)
    _append_outbox(cursor, command)
    if command.candidate.frozen_settlements:
        from infrastructure.mysql.staff_payable_payroll_correction import persist_staff_payable_payroll_corrections
        filtered=replace(command.candidate,frozen_settlements=tuple(i for i in command.candidate.frozen_settlements if i.obligation_identity not in controlled))
        persist_staff_payable_payroll_corrections(cursor.connection,replace(command,candidate=filtered))
    from infrastructure.mysql.payroll_installments import persist_payroll_installments
    resolution = command.assignment_resolution.assignment_id_by_candidate_key if command.assignment_resolution is not None else None
    if command.reuse_existing_assignments:
        resolution = dict(command.candidate.rate_source_assignments)
    from domains.payroll.historical_calculation import HistoricalCasePayrollCandidate
    if not isinstance(command.candidate.payroll, HistoricalCasePayrollCandidate):
        # Paid roots and their source schedules remain on the original assignment.
        # Entitlement corrections have separate identities, including when the
        # replacement generation changes the amount.
        frozen_assignments = {item.candidate_assignment_key for item in command.candidate.frozen_settlements
                              if item.candidate_assignment_key is not None}
        if early_end:
            frozen_assignments.update(command.candidate.early_end_protected_assignment_keys)
        if not funding_deferred:
            persist_payroll_installments(cursor, command.candidate.case_no, command.candidate.payroll, resolution,
                                         unchanged_paid=frozen_assignments, staff_ids=command.installment_staff_ids)
        projected_due = getattr(command.candidate, "projected_order_due_date", None)
        if projected_due is not None and not command.candidate.frozen_settlements:
            from infrastructure.mysql.accounting_due_date import sync_unpaid_case_due_dates

            sync_unpaid_case_due_dates(cursor, command.candidate.case_no, projected_root_due=projected_due, include_refunds=False)


def persist_scheduling_assignment_rate_snapshots(cursor, scheduling_command, result) -> None:
    """Freeze Payroll rates for assignments created by a Scheduling replacement."""

    cursor.execute(
        "SELECT policy_version,policy_kind,hourly_rate_ntd,source_identity_status "
        "FROM case_payroll_rate_policy_snapshots WHERE case_no=%s",
        (scheduling_command.candidate.case_no,),
    )
    case_policy = cursor.fetchone()
    rate_override = load_explicit_case_service_rate(
        cursor, scheduling_command.candidate.case_no
    )
    if rate_override is not None:
        case_policy = {
            "policy_version": rate_override.policy_version,
            "policy_kind": rate_override.policy_kind,
            "hourly_rate_ntd": rate_override.hourly_rate_ntd,
            "source_identity_status": "beclass-effective-correction",
        }
    rows = []
    for assignment in scheduling_command.candidate.assignments:
        source_policy = None
        source_id = assignment.source_assignment_id
        if source_id is not None:
            cursor.execute(
                "SELECT source.staff_id,rate.policy_version,rate.policy_kind,rate.hourly_rate_ntd "
                "FROM case_staff_assignments source LEFT JOIN assignment_payroll_rate_snapshots rate "
                "ON rate.assignment_id=source.id WHERE source.id=%s AND source.case_no=%s",
                (source_id, scheduling_command.candidate.case_no),
            )
            source = cursor.fetchone()
            if source is None:
                raise ValueError("payroll_assignment_lineage_invalid")
            if int(source["staff_id"]) == assignment.staff_id and source["policy_version"] is not None:
                source_policy = source
        # A formal BeClass effective correction keeps its existing precedence.
        # Ordinary replacements keep an exact same-person source before the case policy.
        policy = case_policy if rate_override is not None else source_policy or case_policy
        if policy is None:
            raise ValueError("payroll_case_policy_bootstrap_required")
        source_identity = (
            "beclass-effective-correction" if rate_override is not None
            else f"carried-from:{source_id}" if source_policy is not None
            else "case-policy"
        )
        assignment_id = result.assignment_resolution.assignment_id_by_candidate_key.get(
            assignment.candidate_key
        )
        if assignment_id is None:
            raise ValueError("assignment identity resolution is incomplete")
        rows.append(
            (
                assignment_id,
                policy["policy_version"],
                policy["policy_kind"],
                policy["hourly_rate_ntd"],
                source_identity,
            )
        )
    insert_assignment_rate_snapshots(cursor, rows)


def insert_assignment_rate_snapshots(cursor, rows) -> None:
    """Persist pre-resolved assignment rates without overwriting immutable snapshots."""
    rows = tuple(rows)
    if rows:
        cursor.executemany(
            "INSERT INTO assignment_payroll_rate_snapshots "
            "(assignment_id,policy_version,policy_kind,hourly_rate_ntd,"
            "source_identity_status) VALUES (%s,%s,%s,%s,%s)",
            rows,
        )

def load_actual_start_source_rate_snapshots(
    cursor, assignments, *, lock, case_no: str | None = None,
):
    """Require one immutable Payroll snapshot or valid case rate for each assignment."""

    snapshots = {}
    resolved = resolve_actual_start_rate_snapshots(
        cursor, assignments, lock=lock, case_no=case_no,
    )
    for assignment in assignments:
        source_id = assignment.source_assignment_id
        if source_id is not None:
            key = getattr(assignment, "candidate_key", None) or f"source:{source_id}"
            snapshots[source_id] = resolved[key][0]
    return snapshots


def persist_missing_generation_rate_snapshots(cursor, generation_id: int) -> int:
    """Ensure every assignment in a new Scheduling generation has a rate snapshot."""

    cursor.execute(
        "SELECT a.id,a.case_no,a.staff_id "
        "FROM case_staff_assignments a "
        "LEFT JOIN assignment_payroll_rate_snapshots r ON r.assignment_id=a.id "
        "WHERE a.generation_id=%s AND r.assignment_id IS NULL "
        "ORDER BY a.assignment_sequence,a.id FOR UPDATE",
        (generation_id,),
    )
    missing = tuple(cursor.fetchall())
    if not missing:
        return 0
    case_no = str(missing[0]["case_no"])
    rate_override = _safe_explicit_case_service_rate(cursor, case_no, lock=True)
    override_policy = (
        {
            "policy_version": rate_override.policy_version,
            "policy_kind": rate_override.policy_kind,
            "hourly_rate_ntd": rate_override.hourly_rate_ntd,
        }
        if rate_override is not None
        else None
    )
    case_policy = None
    if override_policy is None:
        cursor.execute(
            "SELECT policy_version,policy_kind,hourly_rate_ntd "
            "FROM case_payroll_rate_policy_snapshots WHERE case_no=%s FOR UPDATE",
            (case_no,),
        )
        policy_rows = tuple(cursor.fetchall())
        if len(policy_rows) == 1:
            case_policy = policy_rows[0]
    rows = []
    for assignment in missing:
        assignment_id = int(assignment["id"])
        staff_id = int(assignment["staff_id"])
        if override_policy is not None:
            policy = override_policy
            source_identity = "beclass-effective-correction"
        else:
            cursor.execute(
                "SELECT old_assignment_identity "
                "FROM scheduling_rebuild_lineage "
                "WHERE new_assignment_id=%s AND new_generation_id=%s "
                "ORDER BY lineage_ordinal,id FOR UPDATE",
                (assignment_id, generation_id),
            )
            source_ids = [
                source_id
                for row in cursor.fetchall()
                if (source_id := _parse_lineage_assignment_id(row.get("old_assignment_identity"))) is not None
            ]
            lineage_sources: tuple[dict[str, object], ...] = ()
            if source_ids:
                unique_ids = tuple(dict.fromkeys(source_ids))
                placeholders = ",".join(["%s"] * len(unique_ids))
                cursor.execute(
                    "SELECT source.id AS source_id,source.staff_id,"
                    "rate.policy_version,rate.policy_kind,rate.hourly_rate_ntd "
                    "FROM case_staff_assignments source "
                    "LEFT JOIN assignment_payroll_rate_snapshots rate ON rate.assignment_id=source.id "
                    f"WHERE source.id IN ({placeholders}) FOR UPDATE",
                    unique_ids,
                )
                by_id = {int(row["source_id"]): row for row in cursor.fetchall()}
                lineage_sources = tuple(by_id[sid] for sid in source_ids if sid in by_id)
            same_staff = next(
                (
                    src
                    for src in lineage_sources
                    if int(src["staff_id"]) == staff_id
                    and src.get("policy_version") is not None
                ),
                None,
            )
            if same_staff is not None:
                policy = same_staff
                source_identity = f"carried-from:{int(same_staff['source_id'])}"
            elif case_policy is not None:
                policy = case_policy
                source_identity = "case-policy"
            else:
                rate_sources = tuple(
                    src
                    for src in lineage_sources
                    if src.get("policy_version") is not None
                )
                distinct = {
                    (
                        src["policy_version"],
                        src["policy_kind"],
                        src["hourly_rate_ntd"],
                    )
                    for src in rate_sources
                }
                if len(distinct) != 1:
                    raise ValueError("payroll_case_policy_bootstrap_required")
                policy = rate_sources[0]
                source_identity = f"carried-from:{int(policy['source_id'])}"
        rows.append((
            assignment_id,
            policy["policy_version"],
            policy["policy_kind"],
            policy["hourly_rate_ntd"],
            source_identity,
        ))
    insert_assignment_rate_snapshots(cursor, rows)
    return len(rows)


def _parse_lineage_assignment_id(raw: object) -> int | None:
    if isinstance(raw, bool):
        return None
    if isinstance(raw, int):
        return raw if raw > 0 else None
    if isinstance(raw, str):
        text = raw.strip()
        if text.startswith("assignment:"):
            text = text[len("assignment:"):]
        if text.isdigit():
            parsed = int(text)
            return parsed if parsed > 0 else None
    return None


def _safe_explicit_case_service_rate(cursor, case_no: str, *, lock: bool):
    try:
        return load_explicit_case_service_rate(cursor, case_no, lock=lock)
    except ValueError as error:
        if str(error) == "order_not_found":
            return None
        raise


def _infer_case_no(assignment, case_no: str | None) -> str | None:
    if case_no is not None:
        return case_no
    raw_key = getattr(assignment, "candidate_key", None)
    if isinstance(raw_key, str) and ":g" in raw_key:
        return raw_key.split(":g", 1)[0]
    return None


def resolve_actual_start_rate_snapshots(
    cursor, assignments, *, lock, case_no: str | None = None,
):
    """Resolve immutable Payroll rate snapshots for same-staff and split segments."""

    suffix = " FOR UPDATE" if lock else ""
    source_snapshots = {}
    case_policy_loaded = False
    case_policy = None
    case_source_identity = None
    resolved = {}

    def _load_source_snapshot(source_id: int):
        if source_id in source_snapshots:
            return source_snapshots[source_id]
        cursor.execute(
            "SELECT policy_version,policy_kind,hourly_rate_ntd "
            "FROM assignment_payroll_rate_snapshots WHERE assignment_id=%s"
            + suffix,
            (source_id,),
        )
        rows = tuple(cursor.fetchall())
        if len(rows) > 1:
            raise ValueError("actual_start_rate_snapshot_missing_or_ambiguous")
        snapshot = rows[0] if len(rows) == 1 else None
        source_snapshots[source_id] = snapshot
        return snapshot

    def _load_case_fallback(target_case_no: str | None):
        nonlocal case_policy_loaded, case_policy, case_source_identity
        if case_policy_loaded:
            return case_policy, case_source_identity
        case_policy_loaded = True
        if not target_case_no:
            return None, None
        rate_override = _safe_explicit_case_service_rate(
            cursor, target_case_no, lock=lock
        )
        if rate_override is not None:
            case_policy = {
                "policy_version": rate_override.policy_version,
                "policy_kind": rate_override.policy_kind,
                "hourly_rate_ntd": rate_override.hourly_rate_ntd,
            }
            case_source_identity = "beclass-effective-correction"
            return case_policy, case_source_identity
        cursor.execute(
            "SELECT policy_version,policy_kind,hourly_rate_ntd "
            "FROM case_payroll_rate_policy_snapshots WHERE case_no=%s" + suffix,
            (target_case_no,),
        )
        rows = tuple(cursor.fetchall())
        if len(rows) == 1:
            case_policy = rows[0]
            case_source_identity = "case-policy"
        return case_policy, case_source_identity

    for index, assignment in enumerate(assignments):
        source_id = assignment.source_assignment_id
        candidate_key = getattr(assignment, "candidate_key", None) or (
            f"source:{source_id}" if source_id is not None else f"idx:{index}"
        )
        if source_id is not None:
            if assignment.lineage_source_assignment_ids != (source_id,):
                raise ValueError("actual_start_rate_snapshot_lineage_invalid")
            snapshot = _load_source_snapshot(source_id)
            if snapshot is not None:
                resolved[candidate_key] = (snapshot, f"carried-from:{source_id}")
                continue
            policy, identity = _load_case_fallback(_infer_case_no(assignment, case_no))
            if policy is None or identity is None:
                raise ValueError("actual_start_rate_snapshot_missing_or_ambiguous")
            resolved[candidate_key] = (policy, identity)
            continue

        lineage_ids = assignment.lineage_source_assignment_ids
        if not lineage_ids:
            raise ValueError("actual_start_rate_snapshot_lineage_invalid")
        policy, identity = _load_case_fallback(_infer_case_no(assignment, case_no))
        if policy is not None and identity is not None:
            resolved[candidate_key] = (policy, identity)
            continue
        lineage_policies = [_load_source_snapshot(item_id) for item_id in lineage_ids]
        if any(item is None for item in lineage_policies):
            raise ValueError("actual_start_rate_snapshot_missing_or_ambiguous")
        distinct = {
            (
                item["policy_version"],
                item["policy_kind"],
                item["hourly_rate_ntd"],
            )
            for item in lineage_policies
        }
        if len(distinct) != 1:
            raise ValueError("actual_start_rate_snapshot_missing_or_ambiguous")
        resolved[candidate_key] = (
            lineage_policies[0],
            f"carried-from:{lineage_ids[0]}",
        )
    return resolved


def persist_actual_start_rate_snapshot_carry(cursor, scheduling_command, result) -> None:
    """Copy exact source rates or case rate policy to replacement identities."""

    assignments = scheduling_command.candidate.assignments
    snapshots = resolve_actual_start_rate_snapshots(
        cursor,
        assignments,
        lock=True,
        case_no=getattr(scheduling_command.candidate, "case_no", None),
    )
    rows = []
    resolved = result.assignment_resolution.assignment_id_by_candidate_key
    for assignment in assignments:
        assignment_id = resolved.get(assignment.candidate_key)
        if assignment_id is None:
            raise ValueError("actual_start_assignment_identity_missing")
        policy, source_identity = snapshots[assignment.candidate_key]
        rows.append((
            assignment_id,
            policy["policy_version"],
            policy["policy_kind"],
            policy["hourly_rate_ntd"],
            source_identity,
        ))
    insert_assignment_rate_snapshots(cursor, rows)


def load_historical_restart_arrangement_rates(cursor, case_no, assignments, *, lock):
    """Resolve source snapshots, or the existing case policy for first assignments."""

    suffix = " FOR UPDATE" if lock else ""
    policies = []
    case_override = None
    case_override_loaded = False
    for assignment in assignments:
        source_id = assignment.source_assignment_id
        source_rows = ()
        if source_id is not None:
            cursor.execute(
                "SELECT case_no,staff_id FROM case_staff_assignments "
                "WHERE id=%s" + suffix,
                (source_id,),
            )
            source_assignment = cursor.fetchone()
            if (
                source_assignment is None
                or str(source_assignment["case_no"]) != case_no
                or int(source_assignment["staff_id"]) != assignment.staff_id
            ):
                raise ValueError("historical_arrangement_source_lineage_invalid_blocked")
            cursor.execute(
                "SELECT policy_version,policy_kind,hourly_rate_ntd "
                "FROM assignment_payroll_rate_snapshots WHERE assignment_id=%s" + suffix,
                (source_id,),
            )
            source_rows = tuple(cursor.fetchall())
        if len(source_rows) > 1:
            raise ValueError("historical_arrangement_rate_snapshot_ambiguous_blocked")
        if source_rows:
            policy = source_rows[0]
            source_identity = f"carried-from:{source_id}"
        else:
            if not case_override_loaded:
                case_override = load_explicit_case_service_rate(
                    cursor, case_no, lock=lock,
                )
                case_override_loaded = True
            if case_override is not None:
                policy = {
                    "policy_version": case_override.policy_version,
                    "policy_kind": case_override.policy_kind,
                    "hourly_rate_ntd": case_override.hourly_rate_ntd,
                }
                source_identity = "beclass-effective-correction"
            else:
                cursor.execute(
                    "SELECT policy_version,policy_kind,hourly_rate_ntd "
                    "FROM case_payroll_rate_policy_snapshots WHERE case_no=%s" + suffix,
                    (case_no,),
                )
                rows = tuple(cursor.fetchall())
                if len(rows) != 1:
                    raise ValueError("historical_arrangement_case_policy_missing_blocked")
                policy = rows[0]
                source_identity = "case-policy"
        policies.append((
            assignment.candidate_key,
            policy["policy_version"],
            policy["policy_kind"],
            policy["hourly_rate_ntd"],
            source_identity,
        ))
    return tuple(policies)


def persist_historical_restart_arrangement_rates(cursor, policies, result):
    resolved = result.assignment_resolution.assignment_id_by_candidate_key
    rows = []
    for key, version, kind, hourly_rate, source_identity in policies:
        assignment_id = resolved.get(key)
        if assignment_id is None:
            raise ValueError("historical_arrangement_assignment_identity_missing")
        rows.append((assignment_id, version, kind, hourly_rate, source_identity))
    insert_assignment_rate_snapshots(cursor, rows)


def _action_requires_event(action) -> bool:
    return (
        action.action is not PayrollTermsActionKind.KEEP_FROZEN
        and action.amount.amount != 0
    )


def persist_payroll_rate_snapshots(cursor, command):
    insert_assignment_rate_snapshots(
        cursor, (_rate_row(command, item) for item in command.candidate.carried_rate_snapshots),
    )


def _rate_row(command, rate):
    assignment_id = _resolved_assignment_id(
        command,
        rate.assignment_identity,
    )
    return (
        assignment_id,
        rate.policy_version,
        rate.policy_kind.value,
        rate.hourly_rate.amount,
        _rate_source_identity(command, rate),
    )


def _append_obligation_event(cursor, command, action, ordinal):
    cursor.execute(
        _EVENT_INSERT_SQL,
        _event_values(command, action, ordinal),
    )
    return int(cursor.lastrowid)


# Kept cohesive because these columns form one immutable obligation event.
def _event_values(command, action, ordinal):
    assignment_id = _event_assignment_id(command, action)
    before_amount, after_amount = _event_amounts(action)
    return (
        action.obligation_identity,
        assignment_id,
        command.candidate.case_no,
        action.staff_id,
        action.obligation_kind.value,
        action.direction.value,
        action.source_obligation_identity,
        _event_type(action),
        before_amount,
        after_amount,
        action.due_date,
        command.candidate.payroll.fingerprint.value,
        command.candidate.expected_payroll_version,
        command.candidate.resulting_payroll_version,
        _child_identity(command, "event", ordinal),
        command.actor.actor_id,
        command.reason,
    )


def _event_assignment_id(command, action):
    if action.candidate_assignment_key is not None:
        return _resolved_assignment_id(command, action.candidate_assignment_key)
    return action.source_assignment_id


def _event_amounts(action):
    if action.action is PayrollTermsActionKind.CLOSE_UNPAID:
        return action.amount.amount, 0
    return 0, action.amount.amount


def _event_type(action):
    if action.action is PayrollTermsActionKind.ESTABLISH:
        return "established"
    if action.action is PayrollTermsActionKind.CLOSE_UNPAID:
        return "rebuilt"
    if action.obligation_kind.value == "reversal":
        return "reversal"
    return "adjustment"


def _persist_projection(cursor, command, action, event_id):
    if action.action is PayrollTermsActionKind.CLOSE_UNPAID:
        _close_projection(cursor, command, action, event_id)
        return
    _insert_projection(cursor, command, action, event_id)


def _close_projection(cursor, command, action, event_id):
    from infrastructure.mysql.staff_payable_refresh_writer import SettlementReviewRequired, close_unpaid_staff_projection

    try:
        close_unpaid_staff_projection(
            cursor, action.obligation_identity, command.candidate.case_no,
            event_id, command.candidate.resulting_payroll_version,
        )
    except SettlementReviewRequired as error:
        raise RuntimeError("staff_obligation_frozen") from error


def _insert_projection(cursor, command, action, event_id):
    from infrastructure.mysql.staff_payable_refresh_writer import insert_open_staff_obligation

    insert_open_staff_obligation(
        cursor,
        action.obligation_identity,
        _event_assignment_id(command, action),
        command.candidate.case_no,
        action.staff_id,
        action.obligation_kind.value,
        action.direction.value,
        action.source_obligation_identity,
        action.amount.amount,
        action.due_date,
        event_id,
        command.candidate.resulting_payroll_version,
    )


def _advance_payroll_version(cursor, command):
    cursor.execute(
        "UPDATE payroll_case_accounts SET aggregate_version=%s "
        "WHERE case_no=%s AND aggregate_version=%s",
        (
            command.candidate.resulting_payroll_version,
            command.candidate.case_no,
            command.candidate.expected_payroll_version,
        ),
    )
    if cursor.rowcount != 1:
        raise RuntimeError("payroll_candidate_stale")


def _append_outbox(cursor, command):
    payload = {
        "case_no": command.candidate.case_no,
        "impact_fingerprint": command.candidate.fingerprint.value,
        "payroll_version": command.candidate.resulting_payroll_version,
    }
    cursor.execute(
        "INSERT INTO payroll_outbox "
        "(case_no,intent_key,intent_type,payload_snapshot) "
        "VALUES (%s,%s,'staff_obligation_changed',%s)",
        (
            command.candidate.case_no,
            _child_identity(command, "outbox", 1),
            _canonical_json(payload),
        ),
    )


def _resolved_assignment_id(command, candidate_key):
    if candidate_key is None:
        raise ValueError("candidate assignment key is required")
    assignment_id = command.assignment_resolution.assignment_id_by_candidate_key.get(
        candidate_key
    )
    if assignment_id is None:
        raise ValueError("assignment identity resolution is incomplete")
    return assignment_id


def _source_assignment_id(command, candidate_key):
    sources = dict(command.candidate.rate_source_assignments)
    if candidate_key not in sources:
        raise ValueError("payroll_rate_snapshot_lineage_missing")
    return sources[candidate_key]


def _rate_source_identity(command, rate):
    source_assignment_id = _source_assignment_id(
        command, rate.assignment_identity
    )
    if source_assignment_id is not None:
        return f"carried-from:{source_assignment_id}"
    return "case-policy"


def _child_identity(command, purpose, ordinal):
    return "child:" + fingerprint_payload(
        {
            "outer_key": command.idempotency_key.value,
            "domain": "payroll",
            "purpose": purpose,
            "ordinal": ordinal,
        }
    ).value


def _canonical_json(payload):
    return json.dumps(
        payload,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )


_EVENT_INSERT_SQL = (
    "INSERT INTO staff_obligation_events "
    "(obligation_identity,assignment_id,case_no,staff_id,obligation_kind,"
    "direction,source_obligation_identity,event_type,before_amount_ntd,"
    "after_amount_ntd,due_date,payroll_fingerprint,"
    "expected_payroll_version,resulting_payroll_version,idempotency_key,"
    "actor,reason) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,"
    "%s,%s,%s,%s)"
)
