"""Coordinate Redis intake with the formal, replayable Staff approval."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime
from hashlib import sha256
from typing import Literal, Protocol

from domains.staff.onboarding_application import (
    StaffOnboardingApplication,
    normalize_staff_onboarding_application,
)


class StaffApprovalConflict(ValueError):
    """Formal rejection known to have rolled back this approval transaction."""

    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(code)


class StaffApplicationConflict(ValueError):
    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(code)


class ApplicationRecord(Protocol):
    @property
    def id(self) -> str: ...
    @property
    def status(self) -> str: ...
    @property
    def version(self) -> int: ...
    @property
    def submitted_at(self) -> datetime: ...
    @property
    def name(self) -> str | None: ...
    @property
    def bank_account_masked(self) -> str | None: ...
    @property
    def reason(self) -> str | None: ...
    @property
    def approved_union_no(self) -> str | None: ...
    @property
    def payload(self) -> dict[str, object] | None: ...
    @property
    def line_user_id(self) -> str | None: ...
    @property
    def claim_id(self) -> str | None: ...


class ApplicationStaging(Protocol):
    def current(self, line_user_id: str, submission_id: str | None = None) -> ApplicationRecord | None: ...
    def submit(self, line_user_id: str, submission_id: str, payload: dict[str, object]) -> ApplicationRecord: ...
    def list(self, status: Literal["pending", "processed"]) -> tuple[ApplicationRecord, ...]: ...
    def get(self, application_id: str, *, include_payload: bool = True) -> ApplicationRecord | None: ...
    def count_pending(self) -> int: ...
    def expire_due(self, *, limit: int = 200) -> int: ...
    def processing_ids(self, *, limit: int = 100) -> tuple[str, ...]: ...
    def claim(self, application_id: str, expected_version: int, claim_id: str) -> ApplicationRecord: ...
    def complete(self, application_id: str, claim_id: str, approved_union_no: str) -> ApplicationRecord: ...
    def release(self, application_id: str, claim_id: str) -> ApplicationRecord: ...
    def reject(self, application_id: str, expected_version: int, reason: str) -> ApplicationRecord: ...


class FormalStaffOwner(Protocol):
    def is_staff_bound(self, line_user_id: str) -> bool: ...
    def union_no_available(self, union_no: str) -> bool: ...
    def completed_approval(self, application_id: str, claim_id: str) -> str | None: ...
    def suggest_union_no(self) -> str | None: ...
    def approve(
        self, application_id: str, claim_id: str, line_user_id: str, union_no: str,
        application: StaffOnboardingApplication, actor: str, correlation_id: str,
    ) -> str: ...


def normalize_union_no(raw: str) -> str:
    union_no = raw.strip()
    if not union_no or len(union_no) > 50 or not union_no.isprintable():
        raise StaffApplicationConflict("staff_application_union_no_invalid")
    return union_no


class StaffOnboardingApplicationWorkflow:
    def __init__(self, staging: ApplicationStaging, formal: FormalStaffOwner) -> None:
        self.staging = staging
        self.formal = formal

    def preflight(self, line_user_id: str, submission_id: str | None) -> tuple[str, str | None]:
        previous = self.staging.current(line_user_id, submission_id)
        if previous is not None:
            return previous.status, previous.id
        return ("already_bound" if self.formal.is_staff_bound(line_user_id) else "eligible", None)

    def submit(
        self, line_user_id: str, submission_id: str, payload: Mapping[str, object],
    ) -> tuple[str, str | None]:
        application = normalize_staff_onboarding_application(payload)
        previous = self.staging.current(line_user_id, submission_id)
        if previous is None and self.formal.is_staff_bound(line_user_id):
            return "already_bound", None
        # Staging owns exact-key and active-application semantics. Do not replay
        # based on a client-supplied LINE user or a preflight snapshot.
        record = self.staging.submit(line_user_id, submission_id, application.canonical_payload())
        return record.status, record.id

    def approve(
        self, application_id: str, expected_version: int, raw_union_no: str, actor: str, correlation_id: str,
    ) -> ApplicationRecord:
        union_no = normalize_union_no(raw_union_no)
        # Include the submitted version: a claim released after a known rollback
        # cannot be reused by a stale form. A retry while approving can use either
        # the original version or the current approving version.
        current = self.staging.get(application_id, include_payload=False)
        if current is None:
            raise StaffApplicationConflict("staff_application_not_found")
        if current.status == "approved" and current.approved_union_no == union_no:
            return current
        base_version = current.version - 1 if current.status == "approving" else expected_version
        claim_id = sha256(f"{application_id}:{base_version}:{union_no}".encode()).hexdigest()
        claimed = self.staging.claim(application_id, expected_version, claim_id)
        if claimed.status == "approved" and claimed.approved_union_no == union_no:
            return claimed
        if claimed.payload is None or claimed.line_user_id is None:
            raise StaffApplicationConflict("staff_application_content_missing")
        application = normalize_staff_onboarding_application(claimed.payload)
        try:
            approved = self.formal.approve(
                application_id, claim_id, claimed.line_user_id, union_no, application, actor, correlation_id,
            )
        except StaffApprovalConflict as error:
            if error.code != "staff_application_approval_conflict":
                self.staging.release(application_id, claim_id)
            raise
        # Retain the approval claim on unknown database/Redis outcomes.
        # Formal approval replays its durable receipt before completing Redis.
        return self.staging.complete(application_id, claim_id, approved)


    def maintain(self) -> int:
        self.staging.expire_due()
        recovered = 0
        for application_id in self.staging.processing_ids():
            pending = self.staging.get(application_id, include_payload=False)
            if pending is None or pending.status != "approving" or pending.claim_id is None:
                continue
            approved = self.formal.completed_approval(application_id, pending.claim_id)
            if approved is not None:
                self.staging.complete(application_id, pending.claim_id, approved)
                recovered += 1
        return recovered
