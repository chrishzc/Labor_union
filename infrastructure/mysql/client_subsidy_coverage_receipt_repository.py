"""Inactive persistence adapter for Client Finance's existing immutable Apply receipts."""

import hashlib
import json
import re
from dataclasses import asdict, dataclass
from typing import Any, Iterator, Literal, TypeAlias


class SubsidyCoverageReceiptConflict(ValueError):
    """A typed refusal to write or misinterpret subsidy coverage lineage."""


def _positive_bigint(value: object) -> bool:
    return type(value) is int and 0 < value < 2**63


def _text(value: object, limit: int) -> bool:
    return isinstance(value, str) and bool(value) and len(value) <= limit and value == value.strip()


@dataclass(frozen=True, slots=True)
class CoverageReceiptTarget:
    obligation_identity: str
    amount_ntd: int


@dataclass(frozen=True, slots=True)
class CoverageReceiptReversal:
    original_receipt_id: int
    source_event_identity: str


@dataclass(frozen=True, slots=True)
class CoverageTargetProof:
    obligation_identity: str
    original_event_id: int


@dataclass(frozen=True, slots=True)
class CoverageReceiptLineage:
    case_no: str
    customer_receipt_ids: tuple[int, ...]
    review_preview_fingerprint: str
    target_proofs: tuple[CoverageTargetProof, ...]
    general_refund_ledger_id: int | None = None
    general_refund_ntd: int | None = None

    def __post_init__(self) -> None:
        ids, proofs = self.customer_receipt_ids, self.target_proofs
        if not (
            _text(self.case_no, 50)
            and isinstance(ids, tuple) and 1 <= len(ids) <= 100
            and all(_positive_bigint(i) for i in ids)
            and len(set(ids)) == len(ids)
            and isinstance(self.review_preview_fingerprint, str)
            and re.fullmatch(r"[0-9a-f]{64}", self.review_preview_fingerprint)
            and isinstance(proofs, tuple) and 1 <= len(proofs) <= 3
            and all(isinstance(p, CoverageTargetProof) and _text(p.obligation_identity, 191)
                    and _positive_bigint(p.original_event_id) for p in proofs)
            and len({p.obligation_identity for p in proofs}) == len(proofs)
            and len({p.original_event_id for p in proofs}) == len(proofs)
            and (
                (self.general_refund_ledger_id is None and self.general_refund_ntd is None)
                or (_positive_bigint(self.general_refund_ledger_id) and _positive_bigint(self.general_refund_ntd)
                    and self.general_refund_ledger_id not in ids)
            )
        ):
            raise SubsidyCoverageReceiptConflict("invalid_subsidy_coverage_source_lineage")
        object.__setattr__(self, "customer_receipt_ids", tuple(sorted(ids)))
        object.__setattr__(self, "target_proofs", tuple(sorted(proofs, key=lambda p: p.obligation_identity)))


@dataclass(frozen=True, slots=True)
class CoverageReceiptPayload:
    case_no: str
    payout_allocation_id: int
    targets: tuple[CoverageReceiptTarget, ...]
    actor: str
    reason: str
    reversal: CoverageReceiptReversal | None = None
    lineage: CoverageReceiptLineage | None = None
    government_period_receipt_id: int | None = None

    def __post_init__(self) -> None:
        if not (
            _text(self.case_no, 50)
            and _positive_bigint(self.payout_allocation_id)
            and (self.government_period_receipt_id is None or _positive_bigint(self.government_period_receipt_id))
            and _text(self.actor, 100)
            and isinstance(self.reason, str)
            and len(self.reason) <= 500
            and (self.reversal is None or (
                isinstance(self.reversal, CoverageReceiptReversal)
                and _positive_bigint(self.reversal.original_receipt_id)
                and _text(self.reversal.source_event_identity, 191)
                and _text(self.reason, 500)
            ))
            and isinstance(self.targets, tuple)
            and bool(self.targets)
            and all(isinstance(target, CoverageReceiptTarget)
                    and _text(target.obligation_identity, 191)
                    and _positive_bigint(target.amount_ntd)
                    for target in self.targets)
            and _positive_bigint(sum(target.amount_ntd for target in self.targets))
            and len({target.obligation_identity for target in self.targets}) == len(self.targets)
            and (self.lineage is None or (
                isinstance(self.lineage, CoverageReceiptLineage)
                and self.lineage.case_no == self.case_no
                and {p.obligation_identity for p in self.lineage.target_proofs}
                    == {t.obligation_identity for t in self.targets}
            ))
        ):
            raise SubsidyCoverageReceiptConflict("invalid_subsidy_coverage_receipt")
        object.__setattr__(self, "targets", tuple(sorted(self.targets, key=lambda target: target.obligation_identity)))


@dataclass(frozen=True, slots=True)
class StoredCoverageReceipt:
    id: int
    idempotency_key: str
    resulting_account_version: int
    payload: CoverageReceiptPayload


@dataclass(frozen=True, slots=True)
class CoverageReceiptPage:
    receipts: tuple[StoredCoverageReceipt, ...]
    next_key: str | None


CoverageReceipts: TypeAlias = tuple[StoredCoverageReceipt, ...] | SubsidyCoverageReceiptConflict


def _prefix(case_no: str) -> str:
    if not _text(case_no, 50):
        raise SubsidyCoverageReceiptConflict("invalid_subsidy_coverage_case")
    return f"subsidy-coverage:v1:{hashlib.sha256(case_no.encode()).hexdigest()}:"


def _key(case_no: str, allocation_id: int, reversal: bool) -> str:
    if not _positive_bigint(allocation_id):
        raise SubsidyCoverageReceiptConflict("invalid_subsidy_coverage_allocation")
    return f"{_prefix(case_no)}{allocation_id}:{'reverse' if reversal else 'apply'}"


def _snapshot_version(payload: CoverageReceiptPayload) -> int:
    if payload.lineage is None:
        return 1
    return 3 if payload.lineage.general_refund_ledger_id is not None else 2


def _snapshot(payload: CoverageReceiptPayload, *, omit_absent_government_receipt: bool = False) -> str:
    operation = "reverse" if payload.reversal else "apply"
    data = asdict(payload)
    if omit_absent_government_receipt and payload.government_period_receipt_id is None:
        del data["government_period_receipt_id"]
    version = _snapshot_version(payload)
    # Preserve the immutable bytes/fingerprints of preceding versions.
    if version == 1:
        del data["lineage"]
    elif version == 2:
        del data["lineage"]["general_refund_ledger_id"]
        del data["lineage"]["general_refund_ntd"]
    return json.dumps(
        {"operation": f"subsidy_coverage_{operation}.v{version}", **data},
        ensure_ascii=False, sort_keys=True, separators=(",", ":"),
    )


def _fingerprint(snapshot: str) -> str:
    return hashlib.sha256(snapshot.encode()).hexdigest()


_SELECT = (
    "SELECT id, idempotency_key, case_no, command_fingerprint, resulting_account_version, result_snapshot "
    "FROM client_finance_apply_receipts "
)
_INDEX = "FORCE INDEX (uq_client_finance_receipt_key) "


class MySqlClientSubsidyCoverageReceipts:
    """Storage only: the caller owns the canonical case lock, account CAS and transaction."""

    def __init__(self, connection: Any) -> None:
        self._connection = connection

    def load(self, case_no: str, payout_allocation_id: int, *, reversal: bool = False,
             lock: bool = False) -> StoredCoverageReceipt | None:
        key = _key(case_no, payout_allocation_id, reversal)
        with self._connection.cursor() as cursor:
            cursor.execute(
                _SELECT + _INDEX + "WHERE idempotency_key=%s" + (" FOR UPDATE" if lock else ""),
                (key,),
            )
            row = cursor.fetchone()
        if row is None:
            return None
        receipt = _decode(row, case_no)
        if receipt.idempotency_key != key:
            raise SubsidyCoverageReceiptConflict("invalid_subsidy_coverage_receipt")
        self._verify_lineage(receipt.payload, lock=lock)
        return receipt

    def list_for_case(self, case_no: str, *, after_key: str | None = None,
                      limit: int = 100, lock: bool = False) -> CoverageReceiptPage:
        prefix = _prefix(case_no)
        if type(limit) is not int or not 1 <= limit <= 100:
            raise SubsidyCoverageReceiptConflict("invalid_subsidy_coverage_page")
        if after_key is not None and (
            not isinstance(after_key, str)
            or not re.fullmatch(re.escape(prefix) + r"[1-9][0-9]{0,18}:(apply|reverse)", after_key)
        ):
            raise SubsidyCoverageReceiptConflict("invalid_subsidy_coverage_page")
        # Scan the exact case namespace on the unique receipt key, not on JSON.
        # Do not filter on the row's case_no: a forged row in that namespace must fail closed.
        with self._connection.cursor() as cursor:
            cursor.execute(
                _SELECT + _INDEX + "WHERE idempotency_key LIKE %s AND idempotency_key>%s "
                "ORDER BY idempotency_key LIMIT %s" + (" FOR UPDATE" if lock else ""), (prefix + "%", after_key or prefix, limit + 1),
            )
            rows = cursor.fetchall()
        decoded = tuple(_decode(row, case_no) for row in rows)
        for receipt in decoded[:limit]:
            if receipt.payload.reversal is not None:
                self._verify_lineage(receipt.payload, lock=lock)
        page = decoded[:limit]
        return CoverageReceiptPage(page, page[-1].idempotency_key if len(decoded) > limit else None)

    def iter_for_case(self, case_no: str, *, lock: bool = False) -> Iterator[StoredCoverageReceipt]:
        after_key = None
        while True:
            page = self.list_for_case(case_no, after_key=after_key, lock=lock)
            yield from page.receipts
            if page.next_key is None:
                return
            after_key = page.next_key

    def list_for_cases(self, case_nos: tuple[str, ...]) -> dict[str, CoverageReceipts]:
        """Preload verified receipts for one bounded case-list chunk."""
        result: dict[str, CoverageReceipts] = {}
        rows_by_case: dict[str, list[dict[str, Any]]] = {}
        params: list[str] = []
        for case_no in dict.fromkeys(case_nos):
            try:
                prefix = _prefix(case_no)
            except SubsidyCoverageReceiptConflict as error:
                result[case_no] = error
                continue
            rows_by_case[case_no] = []
            params.extend((case_no, prefix + "%", prefix))
        if not rows_by_case:
            return result

        # Use the indexed key namespace and the requested case label so even a
        # receipt stored under a different row case number reaches validation.
        branch = (
            _SELECT.replace("SELECT ", "SELECT %s AS requested_case_no, ", 1)
            + _INDEX + "WHERE idempotency_key LIKE %s AND idempotency_key>%s"
        )
        with self._connection.cursor() as cursor:
            cursor.execute(" UNION ALL ".join([branch] * len(rows_by_case))
                           + " ORDER BY idempotency_key", tuple(params))
            for row in cursor.fetchall():
                rows_by_case[row["requested_case_no"]].append(row)
        for case_no, rows in rows_by_case.items():
            try:
                receipts = tuple(_decode(row, case_no) for row in rows)
                originals = {r.payload.payout_allocation_id: r for r in receipts if r.payload.reversal is None}
                for receipt in receipts:
                    if receipt.payload.reversal is not None:
                        _verify_reversal_lineage(receipt.payload, originals.get(receipt.payload.payout_allocation_id))
                result[case_no] = receipts
            except SubsidyCoverageReceiptConflict as error:
                result[case_no] = error
        return result

    def list_active_for_source(
        self,
        case_no: str,
        *,
        source_kind: Literal["staff_allocation", "government_receipt", "customer_receipt", "general_refund"],
        source_id: int,
        lock: bool = False,
    ) -> tuple[StoredCoverageReceipt, ...]:
        """Resolve only this source's unreversed credits under the caller's case snapshot/lock."""
        if not _positive_bigint(source_id) or source_kind not in (
            "staff_allocation", "government_receipt", "customer_receipt", "general_refund",
        ):
            raise SubsidyCoverageReceiptConflict("invalid_subsidy_coverage_source")
        originals: list[StoredCoverageReceipt] = []
        reversed_ids: set[int] = set()
        after_key = None
        while True:
            page = self.list_for_case(case_no, after_key=after_key, lock=lock)
            for receipt in page.receipts:
                reversal = receipt.payload.reversal
                if reversal is None:
                    originals.append(receipt)
                else:
                    reversed_ids.add(reversal.original_receipt_id)
            if page.next_key is None:
                break
            after_key = page.next_key

        matched = []
        for original in originals:
            if original.id in reversed_ids:
                continue
            payload = original.payload
            if source_kind == "staff_allocation":
                matches = payload.payout_allocation_id == source_id
            elif source_kind == "government_receipt":
                matches = payload.government_period_receipt_id == source_id
            elif source_kind == "general_refund":
                matches = payload.lineage is not None and payload.lineage.general_refund_ledger_id == source_id
            else:
                if payload.lineage is None:
                    # Legacy unproven coverage cannot tell us which cash receipt funded it.
                    raise SubsidyCoverageReceiptConflict("subsidy_coverage_source_lineage_required")
                matches = source_id in payload.lineage.customer_receipt_ids
            if matches:
                matched.append(original)
        return tuple(matched)

    def record(self, payload: CoverageReceiptPayload, *, preview_fingerprint: str,
               resulting_account_version: int) -> StoredCoverageReceipt:
        if (not isinstance(preview_fingerprint, str)
                or not re.fullmatch(r"[0-9a-f]{64}", preview_fingerprint)
                or type(resulting_account_version) is not int
                or not 0 <= resulting_account_version < 2**64):
            raise SubsidyCoverageReceiptConflict("invalid_subsidy_coverage_receipt_metadata")
        current = self.load(payload.case_no, payload.payout_allocation_id,
                            reversal=payload.reversal is not None, lock=True)
        if current is not None:
            if current.payload != payload:
                raise SubsidyCoverageReceiptConflict("subsidy_coverage_receipt_conflict")
            return current
        self._verify_lineage(payload, lock=True)
        if payload.lineage is None:
            raise SubsidyCoverageReceiptConflict("subsidy_coverage_source_lineage_required")
        if payload.reversal is None:
            self._verify_source_rows(payload.lineage)
        key = _key(payload.case_no, payload.payout_allocation_id, payload.reversal is not None)
        snapshot = _snapshot(payload)
        with self._connection.cursor() as cursor:
            cursor.execute(
                "INSERT INTO client_finance_apply_receipts "
                "(idempotency_key, command_fingerprint, preview_fingerprint, case_no, "
                "resulting_account_version, result_snapshot) VALUES (%s,%s,%s,%s,%s,%s)",
                (key, _fingerprint(snapshot), preview_fingerprint, payload.case_no,
                 resulting_account_version, snapshot),
            )
            receipt_id = cursor.lastrowid
        return StoredCoverageReceipt(receipt_id, key, resulting_account_version, payload)

    def _verify_lineage(self, payload: CoverageReceiptPayload, *, lock: bool) -> None:
        if payload.reversal is None:
            return
        original = self.load(payload.case_no, payload.payout_allocation_id, lock=lock)
        _verify_reversal_lineage(payload, original)

    def _verify_source_rows(self, lineage: CoverageReceiptLineage) -> None:
        cash_ids = lineage.customer_receipt_ids
        events = {p.original_event_id: p.obligation_identity for p in lineage.target_proofs}
        with self._connection.cursor() as cursor:
            marks = ",".join("%s" for _ in cash_ids)
            cursor.execute(
                "SELECT id,case_no,entry_type,reversal_of_entry_id FROM client_ledger_entries "
                f"WHERE id IN ({marks}) ORDER BY id FOR UPDATE", cash_ids,
            )
            rows = tuple(cursor.fetchall())
            if (tuple(row["id"] for row in rows) != cash_ids
                    or any((row["case_no"], row["entry_type"], row["reversal_of_entry_id"])
                           != (lineage.case_no, "receipt", None) for row in rows)):
                raise SubsidyCoverageReceiptConflict("subsidy_coverage_customer_receipt_scope_mismatch")
            if lineage.general_refund_ledger_id is not None:
                cursor.execute(
                    "SELECT id,case_no,entry_type,amount_ntd,reversal_of_entry_id FROM client_ledger_entries "
                    "WHERE id=%s FOR UPDATE", (lineage.general_refund_ledger_id,),
                )
                refund = cursor.fetchone()
                if (refund is None or (refund["case_no"], refund["entry_type"], refund["amount_ntd"],
                        refund["reversal_of_entry_id"]) != (lineage.case_no, "refund", lineage.general_refund_ntd, None)):
                    raise SubsidyCoverageReceiptConflict("subsidy_coverage_general_refund_scope_mismatch")
            marks = ",".join("%s" for _ in events)
            cursor.execute(
                "SELECT id,case_no,obligation_identity FROM client_obligation_events "
                f"WHERE id IN ({marks}) ORDER BY id FOR UPDATE", tuple(sorted(events)),
            )
            rows = tuple(cursor.fetchall())
            if (len(rows) != len(events)
                    or any(row["case_no"] != lineage.case_no
                           or events.get(row["id"]) != row["obligation_identity"] for row in rows)):
                raise SubsidyCoverageReceiptConflict("subsidy_coverage_target_proof_scope_mismatch")


def _verify_reversal_lineage(payload: CoverageReceiptPayload, original: StoredCoverageReceipt | None) -> None:
    if (payload.reversal is None or original is None or original.id != payload.reversal.original_receipt_id
            or original.payload.government_period_receipt_id != payload.government_period_receipt_id
            or original.payload.targets != payload.targets
            or original.payload.lineage != payload.lineage):
        raise SubsidyCoverageReceiptConflict("subsidy_coverage_reversal_lineage_mismatch")


def _decode(row: dict[str, Any], case_no: str) -> StoredCoverageReceipt:
    try:
        body = row["result_snapshot"]
        snapshot = json.loads(body) if isinstance(body, (str, bytes)) else dict(body)
        operation = snapshot.pop("operation")
        snapshot["targets"] = tuple(CoverageReceiptTarget(**target) for target in snapshot["targets"])
        if snapshot["reversal"] is not None:
            snapshot["reversal"] = CoverageReceiptReversal(**snapshot["reversal"])
        if "lineage" in snapshot:
            lineage = snapshot["lineage"]
            if not isinstance(lineage, dict) or not isinstance(lineage["customer_receipt_ids"], (list, tuple)):
                raise ValueError
            lineage["customer_receipt_ids"] = tuple(lineage["customer_receipt_ids"])
            lineage["target_proofs"] = tuple(CoverageTargetProof(**p) for p in lineage["target_proofs"])
            snapshot["lineage"] = CoverageReceiptLineage(**lineage)
        government_receipt_omitted = "government_period_receipt_id" not in snapshot
        payload = CoverageReceiptPayload(**snapshot)
        operation_expected = "reverse" if payload.reversal else "apply"
        version = _snapshot_version(payload)
        key = _key(case_no, payload.payout_allocation_id, payload.reversal is not None)
        if (row["case_no"] != case_no or payload.case_no != case_no
                or row["idempotency_key"] != key
                or operation != f"subsidy_coverage_{operation_expected}.v{version}"
                or row["command_fingerprint"] != _fingerprint(_snapshot(
                    payload, omit_absent_government_receipt=government_receipt_omitted,
                ))):
            raise ValueError
        return StoredCoverageReceipt(row["id"], key, row["resulting_account_version"], payload)
    except (KeyError, TypeError, ValueError) as exc:
        raise SubsidyCoverageReceiptConflict("invalid_subsidy_coverage_receipt") from exc
