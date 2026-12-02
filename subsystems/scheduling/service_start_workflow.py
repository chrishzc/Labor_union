"""
File: service_start_workflow.py
Description: 協調服務開始、請假順延與代班結果，支援單一外層交易與零推播群組確認。
"""

from dataclasses import dataclass
from datetime import date
from typing import Callable, Literal, Protocol

from domains.scheduling.service_start import ServiceStartConflict, ServiceStartSubmission
from shared_kernel.errors import ErrorCategory, TypedError
from shared_kernel.fingerprints import fingerprint_payload


@dataclass(frozen=True, slots=True)
class ServiceStartView:
    request_id: int
    case_no: str
    staff_id: int
    staff_name: str
    segment_id: int | None
    order_version: int
    version: int
    status: str
    requested_start_date: str | None
    selected_staff_id: int | None = None
    selected_staff_name: str | None = None
    willingness: str | None = None
    invitation_status: str | None = None
    joined: bool = False
    result: dict | None = None
    proposed_start_date: str | None = None
    proposed_end_date: str | None = None
    workflow_kind: str = 'service_start'
    leave_dates: tuple[dict, ...] = ()
    conflict_message: str | None = None
    handover_dates: tuple[str, ...] = ()
    invitation_blocker: str | None = None


@dataclass(frozen=True, slots=True)
class HandoverContext:
    case_no: str
    assignment_id: int
    staff_id: int
    staff_name: str
    order_version: int
    scheduling_version: int
    service_dates: tuple[str, ...]
    request: ServiceStartView | None = None


@dataclass(frozen=True, slots=True)
class ServiceStartCase:
    case_no: str
    staff_id: int
    staff_name: str
    segment_id: int | None
    order_version: int
    service_days: int
    planned_start_date: str
    assignment_id: int | None = None
    segment_start_date: str | None = None
    segment_end_date: str | None = None


@dataclass(frozen=True, slots=True)
class LeaveCase:
    case_no: str
    assignment_id: int
    order_version: int
    scheduling_version: int
    service_dates: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class LeaveCaseAvailability:
    code: Literal['eligible', 'not_assigned', 'not_scheduled', 'order_status', 'service_data_locked', 'no_adjustable_days']
    order_status: str | None = None


class ServiceStartRepository(Protocol):
    def staff_cases(self, staff_id: int) -> tuple[ServiceStartCase, ...]: ...
    def replay_submission(self, submission: ServiceStartSubmission) -> ServiceStartView | None: ...
    def lock_subject(self, submission: ServiceStartSubmission): ...
    def create_submission(self, submission: ServiceStartSubmission, subject): ...
    def mark_group_bilateral_confirmation(self, request_id: int) -> None: ...
    def view(self, request_id: int, *, staff_id: int | None = None) -> ServiceStartView: ...


class ServiceStartWorkflow:
    def __init__(self, repository, arrangement, unit_of_work_factory: Callable):
        self.repository, self.arrangement, self.units = repository, arrangement, unit_of_work_factory

    def staff_cases(self, staff_id):
        return self.repository.staff_cases(staff_id)

    def submit(self, submission: ServiceStartSubmission):
        with self.units() as unit:
            view = self.submit_in_current_unit_of_work(submission)
            if view is not None:
                unit.commit()
            return self.repository.view(view.request_id, staff_id=submission.staff_id)

    def submit_in_current_unit_of_work(
        self,
        submission: ServiceStartSubmission,
        *,
        enqueue_group_schedule: bool = True,
        group_bilateral_confirmation: bool = False,
    ):
        replay = self.repository.replay_submission(submission)
        if replay is not None:
            return replay
        self.repository.lock_submission(submission)
        replay = self.repository.replay_submission(submission, lock=True)
        if replay is not None:
            return replay
        if submission.decision.value != 'accepted':
            raise self._coordination_retired()
        subject = self.repository.lock_subject(submission)
        self.repository.arrangement_savepoint()
        try:
            request_id = self.repository.create_submission(submission, subject)
            if group_bilateral_confirmation:
                self.repository.mark_group_bilateral_confirmation(request_id)
            self._arrange(
                request_id,
                submission.start_date,
                f'staff:{submission.staff_id}',
                submission.key,
                enqueue_group_schedule=enqueue_group_schedule,
            )
        except ServiceStartConflict:
            self.repository.rollback_arrangement()
            raise
        except Exception as error:
            if group_bilateral_confirmation and (conflict := _group_arrangement_conflict(error)) is not None:
                self.repository.rollback_arrangement()
                raise conflict from error
            raise
        return self.repository.view(request_id, staff_id=submission.staff_id, lock=True)

    def leave_cases(self, staff_id):
        return self.repository.leave_cases(staff_id)

    def selected_leave_case(self, staff_id: int, case_no: str, *, lock: bool = False) -> tuple[tuple[LeaveCase, ...], LeaveCaseAvailability]:
        return self.repository.selected_leave_case(staff_id, case_no, lock=lock)

    def submit_leave(self, submission):
        with self.units() as unit:
            view = self.submit_leave_in_current_unit_of_work(submission)
            unit.commit()
            return self.repository.view(view.request_id, staff_id=submission.staff_id)

    def submit_leave_in_current_unit_of_work(
        self,
        submission,
        *,
        enqueue_group_schedule: bool = True,
    ):
        self.repository.lock_case(submission.case_no, (submission.staff_id,))
        replay = self.repository.replay_leave(submission)
        if replay is not None:
            return replay
        if submission.decision != 'defer':
            raise self._coordination_retired()
        self.repository.arrangement_savepoint()
        try:
            request_id = self.repository.create_leave(submission)
            self._arrange(
                request_id,
                submission.dates[0].new_date,
                f'staff:{submission.staff_id}',
                submission.key,
                enqueue_group_schedule=enqueue_group_schedule,
            )
        except ServiceStartConflict:
            self.repository.rollback_arrangement()
            raise
        return self.repository.view(request_id, staff_id=submission.staff_id, lock=True)

    def todos(self, page=1, page_size=25, case_no=None):
        return self.repository.todos(page, page_size, case_no)

    def handover_context(self, case_no, assignment_id=None):
        return self.repository.handover_context(case_no, assignment_id)

    def inquire_handover(self, case_no, assignment_id, staff_id, order_version, scheduling_version, actor, key):
        payload = (case_no, assignment_id, staff_id, order_version, scheduling_version, actor)
        with self.units() as unit:
            self.repository.lock_case(case_no, (staff_id,))
            replay = self.repository.command_replay('handover', key, payload)
            if replay is not None:
                return self.repository.view(replay,lock=True)
            request_id, dates = self.repository.create_handover(case_no, assignment_id,
                order_version, scheduling_version, key, payload)
            self.repository.inquire(request_id, staff_id, date.fromisoformat(dates[0]),
                date.fromisoformat(dates[-1]), 1, actor, key)
            self.repository.save_command('handover', key, request_id, payload)
            result = self.repository.view(request_id,lock=True)
            unit.commit()
            return result

    def inquire(self, request_id, staff_id, start_date, end_date, version, actor, key):
        payload = (request_id, staff_id, str(start_date), str(end_date), version, actor)
        with self.units() as unit:
            self.repository.lock_command(request_id, (staff_id,))
            replay = self.repository.command_replay('inquire', key, payload)
            if replay is not None:
                return self.repository.view(request_id, lock=True)
            self.repository.require_handover_command(request_id)
            self.repository.inquire(request_id, staff_id, start_date, end_date, version, actor, key)
            self.repository.save_command('inquire', key, request_id, payload)
            result = self.repository.view(request_id,lock=True)
            unit.commit()
            return result

    def invite(self, request_id, version, actor, key):
        payload = (request_id, version, actor)
        with self.units() as unit:
            self.repository.lock_command(request_id)
            replay = self.repository.command_replay('invite', key, payload)
            if replay is not None:
                return self.repository.view(request_id, lock=True)
            self.repository.require_handover_command(request_id)
            self.repository.invite(request_id, version, actor, key)
            self.repository.save_command('invite', key, request_id, payload)
            result = self.repository.view(request_id,lock=True)
            unit.commit()
            return result

    def save_dates(self, request_id, start_date, version, actor, key, date_changes=None):
        payload = (request_id, str(start_date), version, actor)
        if date_changes is not None:
            payload = (request_id, str(start_date), version,
                       tuple((str(d.original_date), str(d.new_date)) for d in date_changes), actor)
        with self.units() as unit:
            self.repository.lock_command(request_id)
            replay = self.repository.command_replay('dates', key, payload)
            if replay is not None:
                return self.repository.view(request_id, lock=True)
            self.repository.require_handover_command(request_id, dates=True)
            self.repository.require_joined_candidate(request_id, version)
            if date_changes is not None:
                raise ServiceStartConflict('leave_result_required', '交接只接受交接日。')
            self.repository.record_candidate_date(request_id,start_date)
            self.repository.arrangement_savepoint()
            self._arrange(request_id, start_date, actor, key, handover=True)
            self.repository.save_command('dates', key, request_id, payload)
            result = self.repository.view(request_id,lock=True)
            unit.commit()
            return result

    def save_defer_dates(self, request_id, dates, version, actor, key):
        payload = (request_id, tuple((str(d.original_date), str(d.new_date)) for d in dates), version, actor)
        with self.units():
            self.repository.lock_command(request_id)
            replay = self.repository.command_replay('defer', key, payload)
            if replay is not None:
                return self.repository.view(request_id, lock=True)
            raise self._coordination_retired()

    def record_willingness_in_current_unit_of_work(self, token, line_user_id, willingness, event_key):
        return self.repository.record_willingness(token, line_user_id, willingness, event_key)

    @staticmethod
    def _coordination_retired():
        return ServiceStartConflict('service_start_coordination_retired', '請從原案件的多月嫂排班調整。')

    def _arrange(self, request_id, start_date, actor, key, *, enqueue_group_schedule: bool = True, handover: bool = False):
        try:
            result = self.arrangement.apply(request_id, start_date, actor, key)
        except Exception as error:
            if not self.arrangement.is_occupancy_conflict(error):
                raise
            if handover:
                self.repository.rollback_arrangement()
                self.repository.mark_handover_conflict(request_id)
                return
            if isinstance(error, ServiceStartConflict):
                raise
            detail = getattr(error, 'error', None)
            raise ServiceStartConflict(
                getattr(detail, 'code', None) or 'staff_occupancy_conflict',
                getattr(detail, 'message', None) or '月嫂檔期衝突，請聯繫工會調整本案排班。',
            ) from error
        if result is not None:
            self.repository.complete(
                request_id,
                result,
                actor,
                key,
                enqueue_group_schedule=enqueue_group_schedule,
            )


def _group_arrangement_conflict(error: Exception) -> ServiceStartConflict | None:
    typed = getattr(error, 'error', None)
    code = typed.code if isinstance(typed, TypedError) else str(error)
    if code in {'commitment_execution_mismatch', 'commitment_not_effective', 'service_start_execution_mismatch'}:
        return ServiceStartConflict(code, '本案的確認結果與簽約承諾不符，請聯繫工會。')
    if code == 'service_date_confirmation_date_outside_selectable_range':
        return ServiceStartConflict(code, '區段日期超出可排班範圍，請與工會核對日期。')
    if (isinstance(typed, TypedError) and typed.category is ErrorCategory.CONFLICT) or code in {
        'service_date_confirmation_stale_version', 'service_date_confirmation_preview_stale',
    }:
        return ServiceStartConflict(code, '本案資料已更新，請重新確認開工日。')
    if isinstance(typed, TypedError) and typed.category in {ErrorCategory.DOMAIN_BLOCKED, ErrorCategory.VALIDATION}:
        return ServiceStartConflict(code, '本案的日期或排班條件有誤，請聯繫工會核對。')
    return None
