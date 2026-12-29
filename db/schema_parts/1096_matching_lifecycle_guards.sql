-- Schema only. Existing lifecycle violations must be reviewed before applying.
DELIMITER $$
DROP TRIGGER IF EXISTS trg_caregiver_matching_plans_before_update$$
CREATE TRIGGER trg_caregiver_matching_plans_before_update
BEFORE UPDATE ON caregiver_matching_plans FOR EACH ROW
BEGIN
    SET NEW.created_by = IF(OLD.id <=> NEW.id AND OLD.case_no <=> NEW.case_no AND OLD.version <=> NEW.version AND OLD.start_date <=> NEW.start_date AND OLD.end_date <=> NEW.end_date AND OLD.created_by <=> NEW.created_by AND OLD.created_at <=> NEW.created_at, NEW.created_by, NULL);
    IF (NEW.status NOT IN ('proposed', 'accepted') OR NEW.is_active IS NULL)
       AND EXISTS (SELECT 1 FROM caregiver_availability_locks
                   WHERE plan_id = OLD.id AND status = 'active' AND is_active = 1 FOR SHARE) THEN
        SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT = 'cannot supersede matching plan with active availability lock';
    END IF;
END$$
DROP TRIGGER IF EXISTS trg_caregiver_availability_locks_before_update$$
CREATE TRIGGER trg_caregiver_availability_locks_before_update
BEFORE UPDATE ON caregiver_availability_locks FOR EACH ROW
BEGIN
    SET NEW.created_by = IF(OLD.id <=> NEW.id AND OLD.plan_id <=> NEW.plan_id AND OLD.created_by <=> NEW.created_by AND OLD.created_at <=> NEW.created_at, NEW.created_by, NULL);
    IF (NEW.status <> 'active' OR NEW.is_active IS NULL)
       AND EXISTS (SELECT 1 FROM caregiver_availability_lock_days
                   WHERE lock_id = OLD.id AND active_marker = 1 FOR SHARE) THEN
        SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT = 'cannot deactivate availability lock with active lock days';
    END IF;
    IF NEW.status = 'active' AND NEW.is_active = 1
       AND NOT EXISTS (SELECT 1 FROM caregiver_matching_plans
                       WHERE id = NEW.plan_id AND is_active = 1 AND status IN ('proposed', 'accepted') FOR SHARE) THEN
        SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT = 'cannot create active availability lock for inactive matching plan';
    END IF;
END$$
DROP TRIGGER IF EXISTS trg_caregiver_availability_locks_before_insert$$
CREATE TRIGGER trg_caregiver_availability_locks_before_insert
BEFORE INSERT ON caregiver_availability_locks FOR EACH ROW
BEGIN
    IF NEW.status = 'active' AND NEW.is_active = 1
       AND NOT EXISTS (SELECT 1 FROM caregiver_matching_plans
                       WHERE id = NEW.plan_id AND is_active = 1 AND status IN ('proposed', 'accepted') FOR SHARE) THEN
        SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT = 'cannot create active availability lock for inactive matching plan';
    END IF;
END$$
DROP TRIGGER IF EXISTS trg_caregiver_availability_lock_days_before_update$$
CREATE TRIGGER trg_caregiver_availability_lock_days_before_update
BEFORE UPDATE ON caregiver_availability_lock_days FOR EACH ROW
BEGIN
    SET NEW.lock_id = IF(OLD.id <=> NEW.id AND OLD.lock_id <=> NEW.lock_id AND OLD.segment_id <=> NEW.segment_id AND OLD.staff_id <=> NEW.staff_id AND OLD.lock_date <=> NEW.lock_date AND OLD.created_at <=> NEW.created_at, NEW.lock_id, NULL);
    IF NEW.active_marker = 1
       AND NOT EXISTS (SELECT 1 FROM caregiver_availability_locks
                       WHERE id = NEW.lock_id AND status = 'active' AND is_active = 1 FOR SHARE) THEN
        SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT = 'cannot activate availability lock day for inactive lock';
    END IF;
END$$
DROP TRIGGER IF EXISTS trg_caregiver_availability_lock_days_before_insert$$
CREATE TRIGGER trg_caregiver_availability_lock_days_before_insert
BEFORE INSERT ON caregiver_availability_lock_days FOR EACH ROW
BEGIN
    IF NEW.active_marker = 1
       AND NOT EXISTS (SELECT 1 FROM caregiver_availability_locks
                       WHERE id = NEW.lock_id AND status = 'active' AND is_active = 1 FOR SHARE) THEN
        SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT = 'cannot activate availability lock day for inactive lock';
    END IF;
END$$
DELIMITER ;
