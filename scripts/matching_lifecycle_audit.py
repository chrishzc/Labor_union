"""Read-only audit of matching plan, hold, hold-day and LINE card lifecycles."""

MATCHING_LIFECYCLE_TABLES = frozenset({
    "caregiver_matching_plans", "caregiver_availability_locks",
    "caregiver_availability_lock_days", "matching_line_interactions",
})

# An active hold can be acquired on a proposed plan inside the acceptance
# transaction; the committed plan must be accepted. One statement reads all
# three checks from the same snapshot, rather than observing half a transition.
_MATCHING_LIFECYCLE_SQL = """
SELECT 'orphan_availability_lock' AS violation, p.case_no, l.plan_id, l.id AS lock_id,
       NULL AS lock_day_id, NULL AS interaction_id
FROM caregiver_availability_locks l
LEFT JOIN caregiver_matching_plans p ON p.id = l.plan_id
WHERE l.status = 'active' AND l.is_active = 1
  AND (p.id IS NULL OR p.is_active IS NULL OR p.status <> 'accepted')
UNION ALL
SELECT 'ghost_availability_lock_day', p.case_no, l.plan_id, d.lock_id, d.id, NULL
FROM caregiver_availability_lock_days d
LEFT JOIN caregiver_availability_locks l ON l.id = d.lock_id
LEFT JOIN caregiver_matching_plans p ON p.id = l.plan_id
WHERE d.active_marker = 1
  AND (l.id IS NULL OR l.status <> 'active' OR l.is_active IS NULL)
UNION ALL
SELECT 'superseded_matching_interaction', p.case_no, i.plan_id, NULL, NULL, i.id
FROM matching_line_interactions i
LEFT JOIN caregiver_matching_plans p ON p.id = i.plan_id
WHERE i.interaction_status = 'active'
  AND (p.id IS NULL OR p.status = 'superseded')
ORDER BY violation, case_no, plan_id, lock_id, lock_day_id, interaction_id
"""


def read_matching_lifecycle_violations(config, database: str) -> list[dict]:
    connection = config.connect(database)
    try:
        with connection.cursor() as cursor:
            cursor.execute(_MATCHING_LIFECYCLE_SQL)
            return [dict(row) for row in cursor.fetchall()]
    finally:
        connection.close()
