"""One audited Client Finance transaction for a single unpaid installment date."""
from dataclasses import dataclass
from datetime import date
from typing import Protocol

from domains.client_finance.installment_due_date import (
    InstallmentDueDateCandidate, InstallmentDueDateConflict,
)


@dataclass(frozen=True)
class InstallmentDueDateQuery:
    case_no: str
    account_version: int
    service_start_date: date | None
    candidates: tuple[InstallmentDueDateCandidate, ...]


@dataclass(frozen=True)
class AdjustInstallmentDueDate:
    case_no: str
    obligation_identity: str
    new_due_date: date
    expected_account_version: int
    reason: str
    key: str
    actor: str


@dataclass(frozen=True)
class InstallmentDueDateReceipt:
    case_no: str
    obligation_identity: str
    old_due_date: date | None
    new_due_date: date
    resulting_account_version: int
    changed: bool
    cancelled_reminders: int


class InstallmentDueDateRepository(Protocol):
    def query(self, case_no: str, *, lock: bool = False) -> InstallmentDueDateQuery: ...
    def replay(self, command: AdjustInstallmentDueDate) -> InstallmentDueDateReceipt | None: ...
    def persist(self, command: AdjustInstallmentDueDate, candidate: InstallmentDueDateCandidate) -> InstallmentDueDateReceipt: ...


class InstallmentDueDateApplication:
    def __init__(self, repository: InstallmentDueDateRepository, unit_of_work):
        self.repository = repository
        self.unit_of_work = unit_of_work

    def query(self, case_no: str):
        return self.repository.query(case_no)

    def apply(self, command: AdjustInstallmentDueDate):
        if (not command.reason.strip() or len(command.reason) > 500
                or not command.key.strip() or not command.actor.strip()
                or command.expected_account_version < 0 or command.new_due_date.year < 1000):
            raise InstallmentDueDateConflict("client_due_date_command_invalid")
        with self.unit_of_work() as work:
            previous = self.repository.replay(command)
            if previous is not None:
                work.commit()
                return previous
            fresh = self.repository.query(command.case_no, lock=True)
            if fresh.account_version != command.expected_account_version:
                raise InstallmentDueDateConflict("client_due_date_version_conflict")
            candidate = next((row for row in fresh.candidates
                              if row.obligation_identity == command.obligation_identity), None)
            if candidate is None:
                raise InstallmentDueDateConflict("client_due_date_target_protected")
            result = self.repository.persist(command, candidate)
            work.commit()
            return result
