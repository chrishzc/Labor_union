"""Project candidate matching eligibility from the current Orders and Scheduling facts."""

from datetime import date

from domains.scheduling.matching_communication import CandidateMatchingError
from shared_kernel.clock import SystemBusinessClock


# Continuation is a case-local lineage, not merely a newer global generation id.
# The anchor's immutable generation/version is verified by each receipt path.
def _generation_continuation_sql(
    anchor_id: str, anchor_number: str, anchor_version: str, event_time: str,
    *, order_alias: str = "orders", aggregate_alias: str = "aggregate",
    generation_alias: str = "generation",
) -> str:
    return f"""
        ({generation_alias}.id IS NOT NULL
          AND {generation_alias}.resulting_aggregate_version={aggregate_alias}.aggregate_version
          AND {generation_alias}.id>={anchor_id}
          AND {generation_alias}.generation_number>={anchor_number}
          AND {aggregate_alias}.aggregate_version>={anchor_version})
        AND NOT EXISTS (
            SELECT 1 FROM case_staff_assignments AS history
            WHERE history.case_no={order_alias}.case_no
              AND (
                  history.generation_id>={anchor_id}
                  OR (history.generation_id IS NULL AND
                      (history.created_at IS NULL OR
                       SUBSTR(CAST(history.created_at AS CHAR),1,19)>=SUBSTR(CAST({event_time} AS CHAR),1,19)))
              )
              AND history.status IN ('planned','active','completed')
        )
        AND NOT EXISTS (
            SELECT 1 FROM order_lifecycle_control_events AS later_control
            WHERE later_control.case_no={order_alias}.case_no
              AND later_control.control_type='cancellation'
              AND later_control.control_key='order_cancelled' AND later_control.action='activate'
              AND later_control.created_at>={event_time}
        )
        AND NOT EXISTS (
            SELECT 1 FROM order_lifecycle_state_events AS later_state
            WHERE later_state.case_no={order_alias}.case_no
              AND later_state.created_at>={event_time}
              AND later_state.after_status NOT IN ('待補件','洽談中','訂單成立')
        )
    """


def _empty_anchor_continuation_sql(event_time: str, anchor_version: str = "0") -> str:
    # No effective generation existed at the event. Historical assignments
    # from earlier generations do not invalidate it, but newly created ones do.
    # Assignment timestamps have only second precision; equal seconds are
    # conservatively treated as potentially new assignments.
    return f"""
        ((generation.id IS NULL AND COALESCE(aggregate.aggregate_version,0)={anchor_version})
         OR (generation.id IS NOT NULL
             AND generation.resulting_aggregate_version=aggregate.aggregate_version
             AND aggregate.aggregate_version>={anchor_version}))
        AND NOT EXISTS (
            SELECT 1 FROM case_staff_assignments AS history
            WHERE history.case_no=orders.case_no
              AND history.status IN ('planned','active','completed')
              AND (history.created_at IS NULL OR
                   SUBSTR(CAST(history.created_at AS CHAR),1,19)>=SUBSTR(CAST({event_time} AS CHAR),1,19))
        )
        AND NOT EXISTS (
            SELECT 1 FROM order_lifecycle_control_events AS later_control
            WHERE later_control.case_no=orders.case_no
              AND later_control.control_type='cancellation'
              AND later_control.control_key='order_cancelled' AND later_control.action='activate'
              AND later_control.created_at>={event_time}
        )
        AND NOT EXISTS (
            SELECT 1 FROM order_lifecycle_state_events AS later_state
            WHERE later_state.case_no=orders.case_no
              AND later_state.created_at>={event_time}
              AND later_state.after_status NOT IN ('待補件','洽談中','訂單成立')
        )
    """


def r04_successor_continuation_sql(
    *, order_alias: str, aggregate_alias: str, generation_alias: str,
    anchor_id: str, anchor_number: str, anchor_version: str, event_time: str,
    event_id: str, as_of_date: str,
) -> str:
    """An R-04 successor still owns the pre-service matching continuation.

    Callers bind the immutable event/anchor and effective generation by case.
    Both read models use the same history predicate as the candidate gate.
    """
    lineage = _generation_continuation_sql(
        anchor_id, anchor_number, anchor_version, event_time,
        order_alias=order_alias, aggregate_alias=aggregate_alias,
        generation_alias=generation_alias,
    )
    return f"""
        ({order_alias}.status IN ('待補件','洽談中','訂單成立')
         AND ({order_alias}.actual_start_date IS NULL OR {order_alias}.actual_start_date>{as_of_date})
         AND {order_alias}.actual_end_date IS NULL
         AND {generation_alias}.case_no={order_alias}.case_no
         AND {generation_alias}.status='effective' AND {generation_alias}.effective_marker=1
         AND NOT EXISTS (
             SELECT 1 FROM order_service_data_locks AS service_lock
             WHERE service_lock.case_no={order_alias}.case_no
         )
         AND NOT EXISTS (
             SELECT 1 FROM order_lifecycle_control_state AS current_control
             WHERE current_control.case_no={order_alias}.case_no
               AND current_control.control_type='cancellation'
               AND current_control.control_key='order_cancelled' AND current_control.state='active'
         )
         AND NOT EXISTS (
             SELECT 1 FROM case_staff_assignments AS current_assignment
             WHERE current_assignment.case_no={order_alias}.case_no
               AND current_assignment.generation_id={generation_alias}.id
         )
         AND NOT EXISTS (
             SELECT 1 FROM scheduling_service_before_replacement_events AS later_replacement
             WHERE later_replacement.case_no={order_alias}.case_no
               AND later_replacement.id>{event_id}
         )
         AND {lineage})
    """


_CURRENT_R04_MATCHING_SQL = f"""
    EXISTS (
        SELECT 1 FROM scheduling_service_before_replacement_events AS event
        JOIN scheduling_service_before_replacement_receipts AS receipt
          ON receipt.replacement_event_id=event.id
        JOIN scheduling_generations AS anchor
          ON anchor.id=event.replacement_generation_id AND anchor.case_no=event.case_no
          AND anchor.resulting_aggregate_version=event.resulting_aggregate_version
        WHERE event.case_no=orders.case_no AND event.scenario='R-04'
          AND NOT EXISTS (
              SELECT 1 FROM scheduling_service_before_replacement_events AS later_replacement
              WHERE later_replacement.case_no=event.case_no AND later_replacement.id>event.id
          )
          AND {_generation_continuation_sql("anchor.id", "anchor.generation_number", "anchor.resulting_aggregate_version", "event.created_at")}
    )
"""

_REMATCH_GENERATION = "JSON_UNQUOTE(JSON_EXTRACT(rematch.facts_snapshot,'$.scheduling_generation_id'))"
_REMATCH_VERSION = "JSON_UNQUOTE(JSON_EXTRACT(rematch.facts_snapshot,'$.scheduling_version'))"
_REMATCH_EMPTY_VERSION = f"COALESCE(NULLIF(NULLIF(CAST({_REMATCH_VERSION} AS CHAR),'null'),''),'0')"
_CURRENT_REMATCH_MATCHING_SQL = f"""
    EXISTS (
        SELECT 1 FROM order_lifecycle_state_events AS rematch
        WHERE rematch.case_no=orders.case_no
          AND rematch.trigger_event='service_before_rematch_started'
          AND rematch.after_status IN ('待補件','洽談中','訂單成立')
          AND rematch.id=(
              SELECT MAX(later.id) FROM order_lifecycle_state_events AS later
              WHERE later.case_no=orders.case_no AND later.trigger_event='service_before_rematch_started'
          )
          AND NOT EXISTS (
              SELECT 1 FROM order_lifecycle_state_events AS later
              WHERE later.case_no=rematch.case_no AND later.id>rematch.id
                AND later.after_status NOT IN ('待補件','洽談中','訂單成立')
          )
          AND (
              (
                  COALESCE(NULLIF(CAST({_REMATCH_GENERATION} AS CHAR),'null'),'')=''
                  AND SUBSTR({_REMATCH_EMPTY_VERSION},1,1)<>'-'
                  AND CAST(CAST({_REMATCH_EMPTY_VERSION} AS UNSIGNED) AS CHAR)={_REMATCH_EMPTY_VERSION}
                  AND {_empty_anchor_continuation_sql("rematch.created_at", f"CAST({_REMATCH_EMPTY_VERSION} AS UNSIGNED)")}
              )
              OR EXISTS (
                  SELECT 1 FROM scheduling_generations AS anchor
                  WHERE anchor.case_no=rematch.case_no
                    AND CAST(anchor.id AS CHAR)=CAST({_REMATCH_GENERATION} AS CHAR)
                    AND CAST(anchor.resulting_aggregate_version AS CHAR)=CAST({_REMATCH_VERSION} AS CHAR)
                    AND {_generation_continuation_sql("anchor.id", "anchor.generation_number", "anchor.resulting_aggregate_version", "rematch.created_at")}
              )
          )
          AND NOT EXISTS (
              SELECT 1 FROM case_staff_assignments AS legacy
              WHERE legacy.case_no=orders.case_no AND legacy.generation_id IS NULL
                AND legacy.status IN ('planned','active')
          )
    )
"""

_CURRENT_REOPEN_MATCHING_SQL = f"""
    EXISTS (
        SELECT 1 FROM order_reopen_apply_receipts AS reopen
        JOIN order_lifecycle_state_events AS reopened
          ON reopened.id=reopen.lifecycle_event_id AND reopened.case_no=reopen.case_no
        JOIN order_lifecycle_control_events AS cleared
          ON cleared.id=reopen.cancellation_control_event_id
          AND cleared.case_no=reopen.case_no AND cleared.control_type='cancellation'
          AND cleared.control_key='order_cancelled' AND cleared.action='clear'
        JOIN order_cancellation_apply_receipts AS cancellation
          ON cancellation.cancellation_event_id=reopen.cancellation_event_id
          AND cancellation.case_no=reopen.case_no
        JOIN order_lifecycle_control_events AS activated
          ON activated.id=cancellation.cancellation_control_event_id
          AND activated.case_no=reopen.case_no AND activated.control_type='cancellation'
          AND activated.control_key='order_cancelled' AND activated.action='activate'
        LEFT JOIN scheduling_command_receipts AS schedule_receipt
          ON schedule_receipt.id=cancellation.scheduling_command_receipt_id
          AND schedule_receipt.case_no=reopen.case_no
        WHERE reopen.case_no=orders.case_no AND reopen.lifecycle_status IN ('洽談中','訂單成立')
          AND control.state='cleared' AND control.current_event_id=cleared.id
          AND activated.id<cleared.id
          AND NOT EXISTS (
              SELECT 1 FROM order_lifecycle_control_events AS later
              WHERE later.case_no=reopen.case_no AND later.control_type='cancellation'
                AND later.control_key='order_cancelled'
                AND later.id>activated.id AND later.id<cleared.id
          )
          AND cancellation.official_service_day_count=0
          AND NOT EXISTS (
              SELECT 1 FROM order_lifecycle_state_events AS later
              WHERE later.case_no=reopened.case_no AND later.id>reopened.id
                AND later.after_status NOT IN ('待補件','洽談中','訂單成立')
          )
          AND (
              (
                  cancellation.scheduling_version IS NULL
                  AND cancellation.scheduling_generation IS NULL
                  AND cancellation.scheduling_command_receipt_id IS NULL
                  AND {_empty_anchor_continuation_sql("reopened.created_at")}
              )
              OR EXISTS (
                  SELECT 1 FROM scheduling_generations AS anchor
                  WHERE anchor.case_no=reopen.case_no
                    AND anchor.id=schedule_receipt.resulting_generation_id
                    AND anchor.generation_number=cancellation.scheduling_generation
                    AND anchor.resulting_aggregate_version=cancellation.scheduling_version
                    AND schedule_receipt.resulting_scheduling_version=cancellation.scheduling_version
                    AND {_generation_continuation_sql("anchor.id", "anchor.generation_number", "anchor.resulting_aggregate_version", "reopened.created_at")}
              )
          )
    )
"""

_MATCHING_BLOCKER_SQL = """
    SELECT CASE
        WHEN (orders.actual_start_date IS NOT NULL AND orders.actual_start_date<=%s)
          OR orders.actual_end_date IS NOT NULL
          OR orders.status IN ('服務中','訂單完成')
          OR EXISTS (
              SELECT 1 FROM order_service_data_locks AS service_lock
              WHERE service_lock.case_no=orders.case_no
          )
          THEN 'candidate_matching_service_started'
        WHEN orders.status NOT IN ('待補件','洽談中','訂單成立') OR control.state='active'
          THEN 'candidate_contact_order_not_negotiating'
        WHEN (aggregate.effective_generation_id IS NOT NULL AND generation.id IS NULL)
          OR EXISTS (
              SELECT 1 FROM case_staff_assignments AS assignment
              WHERE assignment.case_no=orders.case_no AND assignment.generation_id=generation.id
                AND (assignment.status IS NULL OR assignment.status NOT IN ('planned','active','completed'))
          )
          THEN 'candidate_matching_data_needs_review'
        WHEN EXISTS (
            SELECT 1 FROM case_staff_assignments AS assignment
            WHERE assignment.case_no=orders.case_no AND assignment.generation_id=generation.id
              AND assignment.status IN ('planned','active','completed')
        )
          THEN 'candidate_matching_assignment_present'
        WHEN orders.status='洽談中' OR {rematch}
          OR (orders.status='訂單成立' AND ({r04} OR {reopen})) THEN NULL
        ELSE 'candidate_contact_order_not_negotiating'
    END
    FROM orders AS current_order
    LEFT JOIN scheduling_aggregates AS aggregate ON aggregate.case_no=current_order.case_no
    LEFT JOIN scheduling_generations AS generation
      ON generation.id=aggregate.effective_generation_id AND generation.case_no=aggregate.case_no
      AND generation.status='effective' AND generation.effective_marker=1
    LEFT JOIN order_lifecycle_control_state AS control
      ON control.case_no=current_order.case_no AND control.control_type='cancellation'
      AND control.control_key='order_cancelled'
    WHERE current_order.case_no=orders.case_no
""".format(rematch=_CURRENT_REMATCH_MATCHING_SQL, r04=_CURRENT_R04_MATCHING_SQL, reopen=_CURRENT_REOPEN_MATCHING_SQL)

# The same SQL is used by the bounded follow-up scan and the case-scoped gates.
# Its first placeholder is the Taipei business date (not the database server date).
CANDIDATE_CONTACT_OPEN_SQL = f"(({_MATCHING_BLOCKER_SQL}) IS NULL)"


def candidate_matching_blocker(cursor, case_no: str, *, as_of_date: date | None = None) -> str | None:
    day = as_of_date if as_of_date is not None else SystemBusinessClock().today()
    cursor.execute(
        f"SELECT ({_MATCHING_BLOCKER_SQL}) AS blocker FROM orders WHERE orders.case_no=%s",
        (day.isoformat(), case_no),
    )
    row = cursor.fetchone()
    return row["blocker"] if row is not None else "candidate_contact_order_not_negotiating"


def replacement_matching_open(cursor, case_no: str, *, as_of_date: date | None = None) -> bool:
    return candidate_matching_blocker(cursor, case_no, as_of_date=as_of_date) is None


def candidate_contact_open(cursor, case_no: str, order_status: str, *, as_of_date: date | None = None) -> bool:
    return order_status in {"待補件", "洽談中", "訂單成立"} and candidate_matching_blocker(cursor, case_no, as_of_date=as_of_date) is None


def require_candidate_matching_open(cursor, case_no: str, *, as_of_date: date | None = None) -> None:
    blocker = candidate_matching_blocker(cursor, case_no, as_of_date=as_of_date)
    if blocker is not None:
        raise CandidateMatchingError(blocker)
