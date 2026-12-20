"""
File: test_line_identity_api_routes.py
Description: 驗證 canonical LINE identity API 的 typed payload、驗證身分與單一登記編排。
"""

from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from uuid import UUID

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from pymysql import OperationalError

from api.routes import line_identity
from api.schemas.line_identity import (
    AdminIdentityBindingRequest,
    CanonicalLineReviewDecisionPreviewRequest,
    CanonicalLineReviewDecisionRequest,
    CustomerIdentityApplyRequest,
    CustomerIdentityRequest,
    LineIdentityBindingResultRequest,
    ProvisionalRegistrationRequest,
    ProvisionalRegistrationPreviewRequest,
    StaffIdentityRequest,
)
from domains.line.identities import LineIdentityFlowId, LineReviewRequestId, LineUserId
from domains.line.identity_binding import LineBindingSubjectType, LineIdentityBindingSnapshot, LineIdentityBindingStatus
from domains.line.identity_flow import LineIdentityFlowPurpose, LineIdentityFlowSnapshot, LineIdentityFlowStatus
from domains.line.review import (
    LineReviewDecision,
    LineReviewSnapshot,
    LineReviewStatus,
    LineReviewType,
    build_review_decision_candidate,
)
from infrastructure.mysql.line_identity_review_repository import MySqlLineIdentityReviewRepository
from shared_kernel.identities import CorrelationId, ExpectedVersion
from subsystems.line.identity_application import LineIdentityApplication, LineIdentityAuthenticationError, LineIdentityConflictError
from subsystems.line.identity_contracts import (
    AdminCredentialProof, CustomerIdentityProof, LineIdentityApplyStatus, LineIdentityCandidate,
)
from subsystems.line.identity_review_application import LineIdentityReviewApplication


@pytest.mark.parametrize("blocked_by", [None, "password", "stale", "exclusive_role"])
def test_admin_rebind_has_no_review_and_preserves_binding_on_conflict(blocked_by) -> None:
    now = datetime(2026, 11, 15, tzinfo=timezone.utc)
    old_user, new_user = LineUserId("U-old-admin"), LineUserId("U-new-admin")
    role = LineBindingSubjectType.ADMIN
    flow_id = LineIdentityFlowId("admin-rebind-flow")
    credential = AdminCredentialProof("fixture-operator", "fixture-password")
    durable = {
        "owner": old_user,
        "old_status": LineIdentityBindingStatus.BOUND,
        "new_status": None,
        "consumed": False,
        "attempts": 0,
    }

    @contextmanager
    def unit_of_work():
        staged = durable.copy()

        def get_flow(_):
            status = LineIdentityFlowStatus.CONSUMED if staged["consumed"] else LineIdentityFlowStatus.ACTIVE
            return LineIdentityFlowSnapshot(flow_id, LineIdentityFlowPurpose.ADMIN_BINDING, new_user, status, now + timedelta(minutes=15), "fixture")

        def get_binding(user, subject_type):
            status = staged["old_status"] if user == old_user else staged["new_status"]
            return LineIdentityBindingSnapshot(user, status, ExpectedVersion(3 if user == old_user else 1), subject_type, "42") if status else None

        def revoke(user, version, actor, key, correlation, subject_type):
            assert (user, version, subject_type) == (old_user, ExpectedVersion(3), role)
            staged["old_status"] = LineIdentityBindingStatus.REVOKED

        def bind_admin(subject, user, expected_user):
            assert (subject, user, expected_user) == ("42", new_user, staged["owner"])
            assert staged["old_status"] is LineIdentityBindingStatus.REVOKED
            staged["owner"] = user

        def bind(claim, version, *_):
            assert (claim.line_user_id, claim.subject_type, version) == (new_user, role, ExpectedVersion(0))
            if blocked_by == "exclusive_role":
                raise LineIdentityConflictError("line_identity_admin_role_exclusive")
            staged["new_status"] = LineIdentityBindingStatus.BOUND
            return get_binding(new_user, role)

        yield SimpleNamespace(
            identity_flows=SimpleNamespace(
                get=get_flow,
                consume=lambda *_: staged.update(consumed=True),
                record_failed_attempt=lambda *_: staged.update(attempts=staged["attempts"] + 1),
            ),
            admins=SimpleNamespace(
                authenticate_admin=lambda submitted: LineIdentityCandidate(role, "42", old_user)
                if submitted == credential and blocked_by != "password" else None,
                bind_admin=bind_admin,
            ),
            identities=SimpleNamespace(
                get=get_binding,
                get_by_subject=lambda *_: get_binding(new_user if blocked_by == "stale" else old_user, role),
                revoke=revoke,
                bind=bind,
                list_by_user=lambda user: (get_binding(user, role),),
            ),
            audit=SimpleNamespace(append=lambda _intent: None),
            outbox=SimpleNamespace(append=lambda _intent: None),
            commit=lambda: durable.update(staged),
        )

    application = LineIdentityApplication(unit_of_work, lambda: now)
    preview = application.preview_admin(flow_id, new_user, credential)
    arguments = (flow_id, new_user, credential, preview.expected_version, preview.preview_fingerprint, CorrelationId("admin-rebind"))

    if blocked_by is None:
        result = application.apply_admin(*arguments)
        assert result.status is LineIdentityApplyStatus.BOUND
        assert result.review_request_id is None
        assert durable["owner"] == new_user
        assert durable["old_status"] is LineIdentityBindingStatus.REVOKED
        assert durable["new_status"] is LineIdentityBindingStatus.BOUND
        assert durable["consumed"]
        return

    error_type = LineIdentityAuthenticationError if blocked_by == "password" else LineIdentityConflictError
    with pytest.raises(error_type):
        application.apply_admin(*arguments)
    assert durable["owner"] == old_user
    assert durable["old_status"] is LineIdentityBindingStatus.BOUND
    assert durable["new_status"] is None
    assert not durable["consumed"]
    assert durable["attempts"] == int(blocked_by == "password")


def test_runtime_config_exposes_only_safe_public_origin(monkeypatch) -> None:
    monkeypatch.setenv("LINE_LIFF_ID", "2000000000-test")
    monkeypatch.setenv("LINE_PUBLIC_BASE_URL", "https://line-test.example.dev/")

    response = line_identity.identity_runtime_config()

    assert response.data.public_base_url == "https://line-test.example.dev"
    monkeypatch.setenv("LINE_PUBLIC_BASE_URL", "https://user:secret@example.dev/path?token=x")
    assert line_identity.identity_runtime_config().data.public_base_url is None
from infrastructure.line.liff_token_verifier import (
    InvalidLiffTokenError,
    LiffVerificationUnavailableError,
)
from shared_kernel.fingerprints import fingerprint_payload
from shared_kernel.identities import ActorContext, ExpectedVersion
from subsystems.case_import.provisional_registration_types import (
    ProvisionalRegistrationReceipt,
)
from subsystems.line.identity_contracts import (
    LineIdentityApplyResult,
    LineIdentityApplyStatus,
    LineIdentityPreview,
    LineIdentityPreviewStatus,
)
from subsystems.line.identity_application import LineIdentityNotFoundError
from subsystems.line.review_contracts import (
    ApplyLineReviewDecisionResult,
    LineReviewCommandOutcome,
    PreviewLineReviewDecisionResult,
)


def test_registration_route_uses_combined_identity_application(monkeypatch) -> None:
    captured = []
    application = SimpleNamespace(
        apply_registration=lambda *arguments: captured.append(arguments)
        or (
            ProvisionalRegistrationReceipt(5, 17, 23, "王小美", False, True),
            LineIdentityApplyResult(
                LineIdentityApplyStatus.BOUND,
                LineUserId("U-registration"),
                LineBindingSubjectType.CUSTOMER,
                "17",
            ),
        )
    )
    monkeypatch.setattr(line_identity, "_verified_line_user_id", lambda _: LineUserId("U-registration"))
    monkeypatch.setattr(line_identity, "publish_line_wakeup_best_effort", lambda: None)

    response = line_identity.apply_provisional_registration(_registration_payload(), application)

    assert response.data.identity_status == "bound"
    assert captured[0][0].line_user_id == "U-registration"
    assert captured[0][1] == LineUserId("U-registration")


def test_registration_preview_returns_zero_write_binding_and_payload_fingerprints(monkeypatch) -> None:
    payload_fingerprint = fingerprint_payload({"registration": "payload"})
    preview_fingerprint = fingerprint_payload({"registration": "preview"})
    application = SimpleNamespace(
        preview_registration=lambda *_: SimpleNamespace(
            status="ready",
            expected_binding_version=ExpectedVersion(3),
            payload_fingerprint=payload_fingerprint,
            preview_fingerprint=preview_fingerprint,
        )
    )
    monkeypatch.setattr(line_identity, "_verified_line_user_id", lambda _: LineUserId("U-registration"))

    response = line_identity.preview_provisional_registration(
        _registration_preview_payload(),
        application,
    )

    assert response.data.status == "ready"
    assert response.data.expected_binding_version == 3
    assert response.data.payload_fingerprint == payload_fingerprint.value
    assert response.data.preview_fingerprint == preview_fingerprint.value


def test_customer_apply_wakes_worker_after_committed_application(monkeypatch) -> None:
    calls = []
    wakes = []
    application = SimpleNamespace(
        apply_customer=lambda *arguments: calls.append(arguments) or LineIdentityApplyResult(
            LineIdentityApplyStatus.BOUND,
            LineUserId("U-customer"),
            LineBindingSubjectType.CUSTOMER,
            "17",
            receipt_identity="line-binding:U-customer:1",
        )
    )
    monkeypatch.setattr(line_identity, "get_line_identity_application", lambda: application)
    monkeypatch.setattr(line_identity, "_verified_line_user_id", lambda _: LineUserId("U-customer"))
    monkeypatch.setattr(line_identity, "publish_line_wakeup_best_effort", lambda: wakes.append(True))

    response = line_identity.apply_customer(
        CustomerIdentityApplyRequest(
            flow_id="flow-1",
            name="王小美",
            phone="0912345678",
            expected_version=0,
            preview_fingerprint="a" * 64,
        )
    )

    assert response.data.status == "bound"
    assert len(calls) == 1
    assert wakes == [True]


def test_staff_mismatch_returns_actionable_typed_message(monkeypatch) -> None:
    message = "找不到匹配資訊，請檢查輸入內容是否正確或聯繫工會人員"
    application = SimpleNamespace(
        preview_staff=lambda *_: (_ for _ in ()).throw(LineIdentityNotFoundError(message))
    )
    monkeypatch.setattr(line_identity, "get_line_identity_application", lambda: application)
    monkeypatch.setattr(line_identity, "_verified_line_user_id", lambda _: LineUserId("U-staff"))

    with pytest.raises(HTTPException) as captured:
        line_identity.preview_staff(
            StaffIdentityRequest(
                flow_id="flow-staff",
                name="王月嫂",
                identity_card="A123456789",
                birthday="1980-01-02",
            )
        )

    assert captured.value.status_code == 404
    assert captured.value.detail["error"]["code"] == "line_identity_match_not_found"
    assert captured.value.detail["error"]["message"] == message


@pytest.mark.parametrize(
    ("failure", "status_code", "code", "retryable"),
    [
        (InvalidLiffTokenError("raw provider detail"), 401, "liff_token_invalid", False),
        (
            LiffVerificationUnavailableError("raw provider detail"),
            503,
            "liff_verification_unavailable",
            True,
        ),
    ],
)
def test_verified_liff_errors_are_typed_and_do_not_leak_provider_detail(
    monkeypatch,
    failure,
    status_code,
    code,
    retryable,
) -> None:
    verifier = SimpleNamespace(verify=lambda _: (_ for _ in ()).throw(failure))
    monkeypatch.setattr(line_identity, "get_liff_token_verifier", lambda: verifier)

    with pytest.raises(HTTPException) as captured:
        line_identity._verified_line_user_id(
            CustomerIdentityRequest(
                flow_id="flow-1",
                line_id_token="signed-token",
                name="王小美",
                phone="0912345678",
            )
        )

    error = captured.value.detail["error"]
    assert captured.value.status_code == status_code
    assert error["code"] == code
    assert error["retryable"] is retryable
    assert "raw provider detail" not in error["message"]


def test_admin_preview_is_zero_write_intent_and_defers_password_authentication(monkeypatch) -> None:
    captured = []
    application = SimpleNamespace(
        preview_admin=lambda *arguments: captured.append(arguments)
        or LineIdentityPreview(
            LineIdentityPreviewStatus.AUTHENTICATION_PENDING,
            LineUserId("U-admin"),
            None,
            ExpectedVersion(0),
            fingerprint_payload({"admin": "preview"}),
        )
    )
    monkeypatch.setattr(line_identity, "get_line_admin_identity_application", lambda: application)
    monkeypatch.setattr(line_identity, "_verified_line_user_id", lambda _: LineUserId("U-admin"))

    response = line_identity.preview_admin(
        AdminIdentityBindingRequest(
            flow_id="flow-admin",
            username="operator",
            password="secret-value",
        )
    )

    assert response.data.status == "authentication_pending"
    assert response.data.candidate is None
    assert captured[0][2].username == "operator"


def test_registration_uses_verified_line_identity_and_wakes_new_task(monkeypatch) -> None:
    captured = []
    wakes = []
    application = SimpleNamespace(
        apply_registration=lambda *arguments: captured.append(arguments)
        or (
            ProvisionalRegistrationReceipt(5, 17, 23, "王小美", False, True),
            LineIdentityApplyResult(
                LineIdentityApplyStatus.BOUND,
                LineUserId("U-registration"),
                LineBindingSubjectType.CUSTOMER,
                "17",
            ),
        )
    )
    monkeypatch.setattr(line_identity, "_verified_line_user_id", lambda _: LineUserId("U-registration"))
    monkeypatch.setattr(line_identity, "publish_line_wakeup_best_effort", lambda: wakes.append(True))

    response = line_identity.apply_provisional_registration(
        _registration_payload(), application
    )

    assert captured[0][0].line_user_id == "U-registration"
    assert response.data.beclass_record_id == 23
    assert wakes == [True]


def test_registration_maps_customer_owner_conflict_to_typed_409(monkeypatch) -> None:
    application = SimpleNamespace(
        apply_registration=lambda *_: (_ for _ in ()).throw(
            RuntimeError("customer_identity_binding_conflict")
        )
    )
    monkeypatch.setattr(line_identity, "_verified_line_user_id", lambda _: LineUserId("U-registration"))

    with pytest.raises(HTTPException) as captured:
        line_identity.apply_provisional_registration(_registration_payload(), application)

    assert captured.value.status_code == 409
    assert captured.value.detail["code"] == "customer_identity_binding_conflict"


def test_review_route_requires_preview_fingerprint_before_apply(monkeypatch) -> None:
    actor = ActorContext("admin:7", ("line.identity.review",))
    snapshot = LineReviewSnapshot(
        LineReviewRequestId(41),
        LineReviewType.STAFF_VERIFICATION,
        LineReviewStatus.PENDING,
        ExpectedVersion(0),
        LineUserId("U-staff-review"),
        LineBindingSubjectType.STAFF,
        "12",
        fingerprint_payload({"review": 41}),
    )
    candidate = build_review_decision_candidate(
        snapshot,
        LineReviewDecision.APPROVE,
        expected_version=ExpectedVersion(0),
        actor=actor,
        reason="資料核對完成",
    )
    captured = []
    application = SimpleNamespace(
        preview=lambda command: captured.append(command)
        or PreviewLineReviewDecisionResult(snapshot, candidate),
        decide=lambda command: captured.append(command)
        or ApplyLineReviewDecisionResult(LineReviewCommandOutcome.CREATED, snapshot),
    )
    monkeypatch.setattr(line_identity, "get_line_identity_review_application", lambda: application)
    monkeypatch.setattr(line_identity, "admin_actor_context", lambda _: actor)
    monkeypatch.setattr(line_identity, "publish_line_wakeup_best_effort", lambda: None)

    preview = line_identity.preview_review_decision(
        41,
        LineReviewDecision.APPROVE,
        CanonicalLineReviewDecisionPreviewRequest(
            expected_version=0,
            reason="資料核對完成",
        ),
        SimpleNamespace(),
    )
    applied = line_identity.decide_review(
        41,
        LineReviewDecision.APPROVE,
        CanonicalLineReviewDecisionRequest(
            expected_version=0,
            reason="資料核對完成",
            preview_fingerprint=preview.data.preview_fingerprint,
            idempotency_key="review-apply:41",
        ),
        SimpleNamespace(state=SimpleNamespace()),
        SimpleNamespace(),
    )

    assert preview.data.before_status == "pending"
    assert preview.data.after_status == "approved"
    assert captured[1].preview_fingerprint == candidate.fingerprint
    assert applied.data.request_id == 41
    assert applied.data.outcome == "created"
    assert applied.data.receipt_identity == "line-review:41:pending"


@pytest.mark.parametrize("decision", ["approve", "reject"])
def test_removed_direct_review_decision_returns_404(decision, monkeypatch) -> None:
    from api.main import app
    from api.nas_apps import line_app

    path = f"/api/v1/line/identity/reviews/41/{decision}"
    monkeypatch.setitem(app.dependency_overrides, line_identity.require_line_identity_reviewer, lambda: object())
    # Use the real router and middleware without launching a service or app lifespan.
    assert TestClient(app).post(path).status_code == 404
    assert TestClient(line_app()).post(path).status_code == 404

    def unexpected_authentication():
        pytest.fail("The removed route must not resolve a reviewer session")

    monkeypatch.setitem(app.dependency_overrides, line_identity.require_line_identity_reviewer, unexpected_authentication)
    assert TestClient(app).post(path).status_code == 404

def _registration_payload():
    return ProvisionalRegistrationRequest(
        **_registration_preview_payload().model_dump(),
        expected_binding_version=0,
        preview_fingerprint="a" * 64,
    )


def _registration_preview_payload():
    return ProvisionalRegistrationPreviewRequest(
        name="王小美",
        phone="0912345678",
        expected_date="2026-10-01",
        service_days=26,
        address="台北市中山區",
        passbook_image_id="test-passbook-image",
    )


def test_binding_result_readback_requires_exact_verified_original_operation(monkeypatch):
    now = datetime(2026, 11, 15, tzinfo=timezone.utc)
    flow = LineIdentityFlowId("original-flow")
    owner = LineUserId("U-receipt-owner")
    role = LineBindingSubjectType.CUSTOMER
    purpose = LineIdentityFlowPurpose.CUSTOMER_BINDING
    operation = UUID("065a0b1e-2005-470b-a6d4-83159d3f22f7")
    proof = CustomerIdentityProof("合成資料", "0912345678")
    durable = {"consumed": False, "binding": None, "receipts": {}}
    commits = []

    @contextmanager
    def unit_of_work():
        staged = {**durable, "receipts": dict(durable["receipts"])}

        def bind(_claim, _version, *_):
            binding = LineIdentityBindingSnapshot(owner, LineIdentityBindingStatus.BOUND,
                                                  ExpectedVersion(1), role, "17")
            staged["binding"] = binding
            return binding

        def commit():
            durable.update(staged)
            commits.append(True)

        yield SimpleNamespace(
            identity_flows=SimpleNamespace(
                get=lambda _: LineIdentityFlowSnapshot(
                    flow, purpose, owner,
                    LineIdentityFlowStatus.USED if staged["consumed"] else LineIdentityFlowStatus.ACTIVE,
                    now + timedelta(minutes=15), "fixture",
                ),
                consume=lambda *_: staged.update(consumed=True),
            ),
            customers=SimpleNamespace(
                resolve_customer=lambda _: LineIdentityCandidate(role, "17", None),
                bind_customer=lambda *_: None,
            ),
            identities=SimpleNamespace(
                get=lambda *_: staged["binding"],
                bind=bind,
                list_by_user=lambda _: (staged["binding"],),
                reset_failure_streak=lambda *_: None,
            ),
            receipts=SimpleNamespace(
                append=lambda item: staged["receipts"].update({item.key: item}),
                get=staged["receipts"].get,
            ),
            audit=SimpleNamespace(append=lambda _: None),
            outbox=SimpleNamespace(append=lambda _: None),
            commit=commit,
        )

    application = LineIdentityApplication(unit_of_work, lambda: now)
    monkeypatch.setattr(line_identity, "get_line_identity_application", lambda: application)
    monkeypatch.setattr(line_identity, "_verified_line_user_id",
                        lambda body: owner if body.line_id_token == "owner-token" else LineUserId("U-other"))
    request = {
        "line_id_token": "owner-token", "flow_id": flow.value, "purpose": purpose.value,
        "attempt_id": operation,
    }

    def query(**overrides):
        payload = LineIdentityBindingResultRequest(**{**request, **overrides})
        return line_identity.read_identity_binding_result(payload).data

    assert query().status == "unconfirmed"
    preview = application.preview_customer(flow, owner, proof)
    result = application.apply_customer(
        flow, owner, proof, preview.expected_version, preview.preview_fingerprint,
        CorrelationId("receipt-readback"), operation,
    )
    assert durable["consumed"] and len(durable["receipts"]) == 1
    assert query().status == "bound"
    assert query().receipt_identity == result.receipt_identity
    for overrides in (
        {"line_id_token": "other-token"}, {"flow_id": "other-flow"},
        {"purpose": "staff_verification"}, {"attempt_id": "653fff63-80bf-4c4a-9e07-ed99cc4ea2e1"},
    ):
        missing = query(**overrides)
        assert missing.status == "unconfirmed" and missing.receipt_identity is None
    assert len(commits) == 1


def test_own_review_status_uses_verified_user_and_requested_role(monkeypatch):
    class Cursor:
        unavailable = False

        def execute(self, sql, parameters):
            if self.unavailable:
                raise OperationalError(2003, "fixture database detail")
            assert "SELECT review_status" in sql
            assert "BINARY line_user_id" in sql
            assert "ORDER BY id DESC LIMIT 1" in sql
            user_id, exact_user_id, role = parameters
            assert user_id == exact_user_id
            self.row = rows.get((exact_user_id, role))

        def fetchone(self):
            return None if self.row is None else {"review_status": self.row}

    cursor = Cursor()
    rows = {("U-owner", "staff"): "pending", ("U-owner", "customer"): "approved"}

    @contextmanager
    def open_cursor():
        yield cursor

    repository = MySqlLineIdentityReviewRepository(SimpleNamespace(cursor=open_cursor))

    @contextmanager
    def unit_of_work():
        yield SimpleNamespace(reviews=repository)

    def verify(token):
        if token == "owner-token":
            return SimpleNamespace(line_user_id=LineUserId("U-owner"))
        if token == "other-token":
            return SimpleNamespace(line_user_id=LineUserId("U-OWNER"))
        raise InvalidLiffTokenError("fixture token detail")

    monkeypatch.setattr(line_identity, "get_liff_token_verifier", lambda: SimpleNamespace(verify=verify))
    monkeypatch.setattr(
        line_identity, "get_line_identity_review_application",
        lambda: LineIdentityReviewApplication(unit_of_work, lambda: None),
    )
    app = FastAPI()
    app.include_router(line_identity.public_router)
    client = TestClient(app)

    def query(token="owner-token", **overrides):
        return client.post(
            "/api/v1/line/identity/review/status",
            json={"subject_type": "staff", **overrides},
            headers={"Authorization": f"Bearer {token}"} if token else {},
        )

    pending = query()
    assert pending.status_code == 200
    assert pending.json()["data"] == {"status": "pending"}
    assert "no-store" in pending.headers["Cache-Control"]
    assert query(subject_type="customer").json()["data"] == {"status": "approved"}
    assert query(subject_type="admin").json()["data"] == {"status": "none"}
    assert query("other-token").json()["data"] == {"status": "none"}
    assert query("other-token", line_user_id="U-owner").status_code == 422
    assert query("other-token", review_request_id=17).status_code == 422
    assert query(subject_type="invalid").status_code == 422
    assert query(None).status_code == 401
    invalid = query("invalid-token")
    assert invalid.status_code == 401
    assert "fixture token detail" not in invalid.text

    rows[("U-owner", "staff")] = "rejected"
    assert query().json()["data"] == {"status": "rejected"}
    cursor.unavailable = True
    unavailable = query()
    assert unavailable.status_code == 503
    assert "line_identity_review_status_unavailable" in unavailable.text
    assert "fixture database detail" not in unavailable.text


def test_identity_binding_pages_serve_the_shared_review_status_script():
    app = FastAPI()
    app.include_router(line_identity.page_router)
    client = TestClient(app)

    for path in ("/line-identity", "/line-bind"):
        page = client.get(path)
        assert page.status_code == 200
        assert "no-store" in page.headers["Cache-Control"]
        assert 'id="identity-review-status"' in page.text
        assert "function startIdentityReviewStatus(" in page.text
        assert 'src="/static/identity_review_status.js"' not in page.text


@pytest.mark.parametrize("error,detail", [
    (LineIdentityConflictError("此月嫂已綁定其他 LINE 帳號"), "line_identity_binding_conflict"),
    (RuntimeError("unknown_storage_outcome"), "unknown_storage_outcome"),
])
def test_binding_known_conflict_stays_definitive_without_masking_unknown(monkeypatch, error, detail):
    def fail(*_):
        raise error

    monkeypatch.setattr(line_identity, "get_line_identity_application",
                        lambda: SimpleNamespace(apply_customer=fail))
    monkeypatch.setattr(line_identity, "_verified_line_user_id", lambda _: LineUserId("U-known-conflict"))
    payload = CustomerIdentityApplyRequest(
        flow_id="flow-known-conflict", name="合成資料", phone="0912345678",
        expected_version=0, preview_fingerprint="a" * 64,
        attempt_id="065a0b1e-2005-470b-a6d4-83159d3f22f7",
    )
    with pytest.raises(HTTPException) as outcome:
        line_identity.apply_customer(payload)
    assert outcome.value.status_code == 409
    if isinstance(error, LineIdentityConflictError):
        assert outcome.value.detail["error"]["code"] == detail
    else:
        assert outcome.value.detail == detail
