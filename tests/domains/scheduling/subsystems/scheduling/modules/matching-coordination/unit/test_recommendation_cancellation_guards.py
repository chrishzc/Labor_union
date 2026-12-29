import pytest

from subsystems.scheduling.matching_communication_workflow import _cancel_matching_plan_in_transaction


class Cursor:
    def __init__(self, *, assigned=False, locked=False, version=4, signing=None, started=False, existing=False):
        self.assigned, self.locked, self.version = assigned, locked, version
        self.signing, self.started, self.existing = signing, started, existing
        self.row = None
        self.rowcount = 1
        self.lastrowid = 19
        self.writes = []

    def execute(self, sql, args):
        if 'SELECT p.status' in sql:
            self.row = {'status': 'proposed', 'is_active': 1, 'communication_version': self.version, 'order_status': '訂單成立'}
        elif 'FROM caregiver_matching_plan_events' in sql:
            self.row = {'id': 19, 'plan_id': 8, 'segment_id': None, 'event_type': 'plan_cancelled', 'actor': 'operator', 'payload': {'reason': '客戶要求換人', 'expected_version': 4}} if self.existing else None
        elif 'FROM precontract_service_commitments' in sql or 'FROM contract_external_signing_sessions' in sql or 'FROM contract_signing_events' in sql:
            self.row = {'id': 1} if self.signing and self.signing in sql else None
        elif 'actual_start_date' in sql:
            self.row = {'case_no': 'CASE-UI'} if self.started else None
        elif 'SELECT assignment.id' in sql:
            self.row = {'id': 1} if self.assigned else None
        elif 'SELECT id FROM caregiver_availability_locks' in sql:
            self.row = {'id': 1} if self.locked else None
        else:
            self.writes.append((sql, args))

    def fetchone(self):
        return self.row


@pytest.mark.parametrize('values,code', [
    ({'assigned': True}, 'recommendation_has_assignment'),
    ({'locked': True}, 'recommendation_lock_release_required'),
    ({'version': 5}, 'recommendation_stale'),
])
def test_recommendation_cancellation_rejects_fresh_assignment_lock_or_version_change(values, code):
    cursor = Cursor(**values)
    with pytest.raises(ValueError, match=code):
        _cancel_matching_plan_in_transaction(object(), cursor, 'CASE-UI', 8, 'original-key', 'operator', '客戶要求換人', 4)
    assert cursor.writes == []


def test_unassigned_restarted_order_can_cancel_recommendation_with_original_reason():
    cursor = Cursor()
    result = _cancel_matching_plan_in_transaction(object(), cursor, 'CASE-UI', 8, 'original-key', 'operator', '客戶要求換人', 4)
    assert result == {'status': 'cancelled', 'event_id': 19}
    assert len(cursor.writes) == 3
    assert "interaction_status='active'" in cursor.writes[1][0]
    assert cursor.writes[1][1] == (8,)
    assert cursor.writes[2][1][2] == 'operator'
    assert '客戶要求換人' in cursor.writes[2][1][3]


@pytest.mark.parametrize('signing', ['contract_signing_events', 'contract_external_signing_sessions', 'precontract_service_commitments'])
def test_true_contract_protection_blocks_ordinary_cancellation(signing):
    cursor = Cursor(signing=signing)
    with pytest.raises(ValueError, match='recommendation_signing_or_commitment_locked'):
        _cancel_matching_plan_in_transaction(object(), cursor, 'CASE-UI', 8, 'original-key', 'operator', '客戶要求換人', 4)
    assert not cursor.writes


def test_actual_service_blocks_ordinary_cancellation():
    cursor = Cursor(started=True)
    with pytest.raises(ValueError, match='recommendation_service_started'):
        _cancel_matching_plan_in_transaction(object(), cursor, 'CASE-UI', 8, 'original-key', 'operator', '客戶要求換人', 4)
    assert not cursor.writes


def test_successful_cancel_replays_without_new_writes_even_after_later_signing():
    cursor = Cursor(existing=True, signing='contract_signing_events')
    assert _cancel_matching_plan_in_transaction(object(), cursor, 'CASE-UI', 8, 'original-key', 'operator', '客戶要求換人', 4) == {'status': 'idempotent_replay', 'event_id': 19}
    assert not cursor.writes


def test_cancel_signing_protection_maps_to_a_clear_typed_domain_blocker(monkeypatch):
    from fastapi import HTTPException
    from api.routes import matches
    from subsystems.access.authentication_session import AdminPrincipal

    def reject(*args):
        raise ValueError("recommendation_signing_or_commitment_locked")

    monkeypatch.setattr(matches, "cancel_matching_plan", reject)
    principal = AdminPrincipal(None, "operator", "UI acceptance", "system_admin")
    request = matches.MatchingPlanCancellationRequest(
        actor="operator", event_key="cancel-1", expected_version=4, reason="cancel"
    )
    with pytest.raises(HTTPException) as raised:
        matches.cancel_matching_plan_route(request, "CASE-UI", 8, principal)
    assert raised.value.status_code == 409
    assert raised.value.detail["error"]["code"] == "recommendation_signing_or_commitment_locked"
    assert "簽回契約" in raised.value.detail["error"]["message"]
