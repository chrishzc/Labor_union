"""Orders alignment only records successful writes (current 02A §3.2)."""

from copy import deepcopy
import json

import pytest

from api.dependencies.order_terms import OrderTermsApplication
from infrastructure.mysql import precontract_matching_plan_sync as sync
from subsystems.scheduling.precontract_matching_plan_sync_contracts import MatchingPlanSyncResult


class _TransactionalConnection:
    """Model commit/rollback for the real claims and receipts SQL."""

    def __init__(self):
        self.claims = {}
        self.receipts = {}
        self.pending_claims = None
        self.pending_receipts = None
        self.commits = 0
        self.rollbacks = 0

    def begin(self):
        assert self.pending_claims is None
        self.pending_claims = deepcopy(self.claims)
        self.pending_receipts = deepcopy(self.receipts)

    def commit(self):
        self.claims = self.pending_claims
        self.receipts = self.pending_receipts
        self.pending_claims = self.pending_receipts = None
        self.commits += 1

    def rollback(self):
        self.pending_claims = self.pending_receipts = None
        self.rollbacks += 1

    def cursor(self):
        return _ReceiptCursor(self)


class _ReceiptCursor:
    def __init__(self, connection):
        self.connection = connection
        self.rowcount = 0
        self.row = None

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False

    def execute(self, sql, args):
        claims = self.connection.pending_claims
        receipts = self.connection.pending_receipts
        assert claims is not None and receipts is not None
        if sql.startswith("INSERT IGNORE INTO application_command_claims "):
            key, family, _, fingerprint, _ = args
            if key in claims:
                self.rowcount = 0
            else:
                claims[key] = {"command_family": family, "command_fingerprint": fingerprint}
                self.rowcount = 1
        elif sql.startswith("SELECT command_family,command_fingerprint FROM application_command_claims "):
            self.row = claims.get(args[0])
        elif sql.startswith("SELECT request_fingerprint, result_snapshot FROM admin_command_receipts "):
            self.row = receipts.get(args)
        elif sql.startswith("INSERT INTO admin_command_receipts "):
            family, key, fingerprint, _, _, _, result = args
            assert (family, key) not in receipts
            receipts[(family, key)] = {"request_fingerprint": fingerprint, "result_snapshot": result}
            self.rowcount = 1
        else:
            raise AssertionError(f"Unexpected SQL: {sql}")

    def fetchone(self):
        return self.row


@pytest.mark.parametrize("blocked", ["manual_required", "conflict", "unchanged", None])
@pytest.mark.parametrize("retry_actor", ["first-admin", "other-admin"])
def test_alignment_nonwrite_does_not_consume_key_and_success_replays(monkeypatch, blocked, retry_actor):
    connection = _TransactionalConnection()
    application = OrderTermsApplication(connection, repository=None, workflow=None)
    expected = {"expected_order_version": 3, "expected_plan_id": 12, "expected_plan_version": 1}
    calls = []
    result = None if blocked is None else MatchingPlanSyncResult(blocked, plan_id=12, plan_version=1)

    def align(conn, case, *, actor, **versions):
        assert conn is connection and case == "SYN-ALIGN-KEY" and versions == expected
        calls.append(actor)
        return result

    monkeypatch.setattr(sync, "sync_precontract_matching_plan_on_order_dates_change", align)
    key = "synthetic-alignment-key"
    initial = application.align_matching_plan("SYN-ALIGN-KEY", actor="first-admin", key=key, **expected)
    assert initial["status"] == (blocked or "unchanged")
    assert connection.claims == connection.receipts == {}
    assert (connection.commits, connection.rollbacks) == (0, 1)

    result = MatchingPlanSyncResult("synced", plan_id=45, plan_version=2, matching_segment_id=91)
    success = application.align_matching_plan("SYN-ALIGN-KEY", actor=retry_actor, key=key, **expected)
    assert success["status"] == "synced" and success["plan_id"] == 45
    assert len(connection.claims) == len(connection.receipts) == connection.commits == 1
    replay = application.align_matching_plan("SYN-ALIGN-KEY", actor=retry_actor, key=key, **expected)
    assert replay == json.loads(json.dumps(success))
    assert calls == ["first-admin", retry_actor]
    assert connection.commits == 1
    with pytest.raises(ValueError, match="matching_plan_sync_idempotency_conflict"):
        application.align_matching_plan("SYN-ALIGN-KEY", actor="unrelated-admin", key=key, **expected)
    assert calls == ["first-admin", retry_actor] and len(connection.receipts) == 1


def test_alignment_exception_rolls_back_claim(monkeypatch):
    connection = _TransactionalConnection()
    application = OrderTermsApplication(connection, repository=None, workflow=None)

    def reject(*_args, **_kwargs):
        raise ValueError("matching_plan_sync_version_conflict")

    monkeypatch.setattr(sync, "sync_precontract_matching_plan_on_order_dates_change", reject)
    with pytest.raises(ValueError, match="matching_plan_sync_version_conflict"):
        application.align_matching_plan(
            "SYN-ALIGN-KEY", actor="first-admin", key="outdated",
            expected_order_version=3, expected_plan_id=12, expected_plan_version=1,
        )
    assert connection.claims == connection.receipts == {}
    assert (connection.commits, connection.rollbacks) == (0, 1)
