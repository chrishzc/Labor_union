from dataclasses import dataclass, field, replace

import pytest

from domains.staff.case_preference_manual import (
    ALL_RELATION_KEYS, READ_ONLY_RELATION_SPECS, RELATION_KEYS, RelationValue,
    normalize_relations, preview_fingerprint, snapshot_fingerprint,
    RELATION_OPTIONS, canonical_service_period, service_period_fields,
)
from shared_kernel.identities import ActorContext, CorrelationId, IdempotencyKey
from shared_kernel.fingerprints import PreviewFingerprint
from subsystems.staff.case_preference_manual_workflow import (
    CasePreferenceManualApplyRequest, StaffCasePreferenceManualWorkflow,
)


def _relations():
    return {
        "service_regions": [{"value": "北區", "detail": "保留區域說明"}],
        "service_periods": [{"value": "8小時", "detail": None}],
        "cooking_skills": [{"value": "葷食", "detail": None}],
        "holiday_availability": [{"value": "端午節", "detail": None}],
        "rest_schedule": [{"value": "週休1日", "detail": None}],
        "baby_types": [{"value": "單胞胎", "detail": None}],
    }


@dataclass
class _Uow:
    committed: bool = False
    def __enter__(self): return self
    def __exit__(self, *_): return False
    def commit(self): self.committed = True


@dataclass
class _Repo:
    relations: dict = field(default_factory=_relations)
    transportation: tuple = (RelationValue("機車"),)
    receipts: dict = field(default_factory=dict)
    events: list[str] = field(default_factory=list)
    writes: int = 0
    def staff_exists(self, staff_id): self.events.append("staff_exists"); return staff_id == 531
    def lock_staff(self, staff_id): self.events.append("lock_staff"); assert staff_id == 531
    def load_relations(self, staff_id, *, for_update):
        self.events.append("load_update" if for_update else "load_read")
        return self.relations
    def find_receipt(self, key, *, for_update):
        self.events.append("receipt_lock" if for_update else "receipt_read")
        return self.receipts.get(key.value)
    def replace_relations(self, staff_id, relations, *, before):
        self.events.append("replace"); self.writes += 1; self.relations = relations
    def save_receipt(self, *, key, request_fingerprint, preview_fingerprint, actor, reason, result):
        self.events.append("save_receipt"); self.receipts[key.value] = {"request_fingerprint": request_fingerprint.value, "result": result, "actor": actor, "reason": reason}


def _workflow(repo): return StaffCasePreferenceManualWorkflow(repo, _Uow)


def _request(preview, key="staff-manual-1", reason="保留既有細節"):
    return CasePreferenceManualApplyRequest(
        preview.snapshot_fingerprint, preview.preview_fingerprint,
        IdempotencyKey(key), ActorContext("admin:test"), reason, CorrelationId("staff-manual-test"),
    )


def test_query_preview_are_zero_write_and_include_details_without_transport_write_scope():
    repo = _Repo(); workflow = _workflow(repo)
    queried = workflow.query(531)
    preview = workflow.preview(531, _relations())
    assert queried.relations["service_regions"][0].detail == "保留區域說明"
    assert preview.before == preview.after
    assert repo.writes == 0
    assert ALL_RELATION_KEYS == (*RELATION_KEYS, "transportation")
    assert READ_ONLY_RELATION_SPECS["transportation"][0] == "staff_transportation"
    assert repo.transportation == (RelationValue("機車"),)


def test_apply_locks_parent_before_relation_rows_and_preserves_detail_and_transportation():
    repo = _Repo(); workflow = _workflow(repo)
    preview = workflow.preview(531, _relations())
    receipt = workflow.apply(531, _relations(), _request(preview))
    assert repo.events[repo.events.index("lock_staff") : repo.events.index("replace")] == ["lock_staff", "receipt_lock", "load_update"]
    assert receipt.relations["service_regions"][0].detail == "保留區域說明"
    assert repo.transportation == (RelationValue("機車"),)


def test_apply_rejects_fresh_stale_snapshot_before_replace():
    repo = _Repo(); workflow = _workflow(repo)
    preview = workflow.preview(531, _relations())
    repo.relations["service_regions"] = ({"value": "東區", "detail": None},)
    with pytest.raises(ValueError, match="stale_snapshot"):
        workflow.apply(531, _relations(), _request(preview))
    assert repo.writes == 0


def test_apply_replay_is_idempotent_and_changed_payload_conflicts():
    repo = _Repo(); workflow = _workflow(repo)
    proposed = _relations(); preview = workflow.preview(531, proposed); request = _request(preview)
    first = workflow.apply(531, proposed, request)
    replay = workflow.apply(531, proposed, request)
    assert first.replayed is False and replay.replayed is True and repo.writes == 1
    with pytest.raises(ValueError, match="idempotency_conflict"):
        workflow.apply(531, proposed, replace(request, reason="不同原因"))


def test_domain_contract_is_strict_and_fingerprints_bind_before_after():
    before = normalize_relations(_relations())
    after = normalize_relations({**_relations(), "service_regions": [{"value": "東區", "detail": None}]})
    snapshot = snapshot_fingerprint(531, before)
    assert snapshot != snapshot_fingerprint(532, before)
    assert preview_fingerprint(531, before, after, snapshot) != preview_fingerprint(531, before, before, snapshot)
    with pytest.raises(ValueError, match="keys_invalid"):
        normalize_relations({**_relations(), "transportation": []})
    with pytest.raises(ValueError, match="duplicate"):
        normalize_relations({**_relations(), "service_regions": [
            {"value": "其他", "detail": "第一筆"},
            {"value": "其他", "detail": "第二筆"},
        ]})


def test_manual_options_prevent_new_free_text_but_keep_existing_legacy_facts():
    repo = _Repo()
    repo.relations["cooking_skills"] = [{"value": "可下廚", "detail": None}]
    workflow = _workflow(repo)
    assert workflow.preview(531, repo.relations).after["cooking_skills"][0].value == "可下廚"
    assert set(RELATION_OPTIONS["service_regions"]) == {
        "東區", "北區", "香山區", "竹北市", "竹東鎮", "新埔鎮", "關西鎮",
        "湖口鄉", "新豐鄉", "芎林鄉", "橫山鄉", "北埔鄉", "寶山鄉", "峨眉鄉", "尖石鄉", "五峰鄉",
    }
    for region in ("台北市", "新竹市", "新竹縣"):
        with pytest.raises(ValueError, match="option_invalid"):
            workflow.preview(531, {**repo.relations, "service_regions": [{"value": region, "detail": None}]})
    assert workflow.preview(531, {**repo.relations, "service_regions": [{"value": "竹北市", "detail": None}]}).after["service_regions"][0].value == "竹北市"
    assert RELATION_OPTIONS["rest_schedule"] == ("週休一日", "週休二日", "連續服務")
    for value in RELATION_OPTIONS["rest_schedule"]:
        assert workflow.preview(531, {**repo.relations, "rest_schedule": [{"value": value, "detail": None}]}).after["rest_schedule"][0].value == value
    for value in ("週一至週五", "休周六", "休周日"):
        with pytest.raises(ValueError, match="option_invalid"):
            workflow.preview(531, {**repo.relations, "rest_schedule": [{"value": value, "detail": None}]})
    with pytest.raises(ValueError, match="time_required"):
        workflow.preview(531, {**_relations(), "service_periods": [{"value": "8 小時", "detail": None}]})
    with pytest.raises(ValueError, match="option_invalid"):
        workflow.preview(531, {**_relations(), "cooking_skills": [{"value": "其他", "detail": None}]})
    assert repo.writes == 0


def test_retired_region_value_and_all_imported_facts_survive_weekly_service_save():
    repo = _Repo()
    repo.relations["service_regions"] = [{"value": "台北市", "detail": "原匯入區域說明"}]
    workflow = _workflow(repo)
    before = workflow.query(531)
    proposed = {**repo.relations, "rest_schedule": [{"value": "週休二日", "detail": None}]}
    preview = workflow.preview(531, proposed)
    workflow.apply(531, proposed, _request(preview))
    after = workflow.query(531)
    for key in RELATION_KEYS:
        if key != "rest_schedule":
            assert after.relations[key] == before.relations[key]
    assert after.relations["rest_schedule"] == (RelationValue("週休二日"),)


def test_legacy_weekly_service_stays_unchanged_when_saving_an_allowed_region():
    repo = _Repo()
    repo.relations["rest_schedule"] = [{"value": "週一至週五", "detail": "保留原排休說明"}]
    workflow = _workflow(repo)
    before = workflow.query(531)
    proposed = {**repo.relations, "service_regions": [{"value": "竹北市", "detail": None}]}
    preview = workflow.preview(531, proposed)
    workflow.apply(531, proposed, _request(preview))
    after = workflow.query(531)
    for key in RELATION_KEYS:
        if key != "service_regions":
            assert after.relations[key] == before.relations[key]


@pytest.mark.parametrize("key", ["service_regions", "service_periods", "cooking_skills", "holiday_availability", "rest_schedule", "baby_types"])
def test_new_supplemental_notes_cannot_be_saved(key):
    workflow = _workflow(_Repo())
    with pytest.raises(ValueError, match="detail_not_editable"):
        workflow.preview(531, {**_relations(), key: [{"value": _relations()[key][0]['value'], "detail": "新增的說明"}]})


def test_custom_service_period_is_saved_without_a_note_and_read_back():
    repo = _Repo()
    workflow = _workflow(repo)
    proposed = {**_relations(), "service_periods": [{"value": "8小時", "detail": None, "service_hours": 8, "start_time": "08:30", "end_time": "17:00", "end_day_offset": 0}]}
    preview = workflow.preview(531, proposed)
    receipt = workflow.apply(531, proposed, _request(preview))
    assert receipt.relations == workflow.query(531).relations
    assert receipt.relations["service_periods"][0] == RelationValue("8小時(08:30-17:00)", None)
    assert service_period_fields(receipt.relations["service_periods"][0].value)['service_hours'] == 8


@pytest.mark.parametrize("hours,start,end,offset", [(4,"09:00","13:00",0),(8,"08:30","17:00",0),(24,"09:00","09:00",1),(4,"22:00","02:00",1)])
def test_service_window_duration_and_explicit_next_day(hours,start,end,offset):
    slot = canonical_service_period(hours,start,end,offset)
    assert service_period_fields(slot) == {'service_hours':hours,'start_time':start,'end_time':end,'end_day_offset':offset}


@pytest.mark.parametrize("hours,start,end,offset", [(4,"09:00","12:30",0),(8,"09:00","17:00",0),(8,"08:30","17:30",0),(24,"09:00","09:00",0),(4,"22:00","02:00",0)])
def test_service_window_rejects_wrong_span_before_any_write(hours,start,end,offset):
    with pytest.raises(ValueError, match="duration_mismatch"):
        canonical_service_period(hours,start,end,offset)


def test_projected_legacy_four_hour_window_is_not_rewritten_when_unchanged():
    value='4小時(上午8:30-12:30)'
    raw={**_relations(),'service_periods':[{'value':value,'detail':None,**service_period_fields(value)}]}
    assert normalize_relations(raw)['service_periods'][0].value == value


def test_new_window_cannot_duplicate_an_existing_legacy_window_identity():
    repo=_Repo()
    repo.relations['service_periods']=[{'value':'4小時(上午8:30-12:30)','detail':None}]
    proposed={**repo.relations,'service_periods':[{'value':'4小時(上午8:30-12:30)','detail':None},
      {'value':'4小時','detail':None,'service_hours':4,'start_time':'08:30','end_time':'12:30','end_day_offset':0}]}
    with pytest.raises(ValueError,match='relation_duplicate'):
        _workflow(repo).preview(531,proposed)
    assert repo.writes==0


@pytest.mark.parametrize("note", ["", "   ", "補充接案說明"])
def test_optional_notes_preserve_actor_and_exact_replay(note):
    repo = _Repo()
    workflow = _workflow(repo)
    proposed = _relations()
    preview = workflow.preview(531, proposed)
    request = _request(preview, reason=note)
    first = workflow.apply(531, proposed, request)
    saved = repo.receipts[request.idempotency_key.value]
    assert saved["reason"] == note.strip()
    assert saved["actor"] == "admin:test"
    assert first.relations == workflow.query(531).relations
    assert workflow.apply(531, proposed, request).replayed
    assert repo.writes == 1


def test_legacy_holiday_can_stay_but_cannot_be_added_as_new_choice():
    from domains.staff.case_preference_manual import (
        RELATION_KEYS,
        CasePreferenceManualError,
        RelationValue,
        validate_proposed_relations,
    )

    empty = {key: () for key in RELATION_KEYS}
    old = {**empty, "holiday_availability": (RelationValue("端午節"), RelationValue("年節農曆過年初一"))}
    validate_proposed_relations(old, {**old, "service_regions": (RelationValue("北區"),)})
    validate_proposed_relations(old, {**old, "holiday_availability": (RelationValue("端午"),)})
    with pytest.raises(CasePreferenceManualError, match="staff_case_preference_option_invalid"):
        validate_proposed_relations(empty, old)
