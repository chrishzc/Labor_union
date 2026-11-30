-- InnoDB appends PRIMARY(id) to this secondary index: covers case-local ORDER BY id LIMIT 2.
-- INPLACE is not INSTANT: index build uses disk/CPU/I/O and can wait for metadata locks.
ALTER TABLE beclass_records
    ADD INDEX idx_beclass_bound_case (bound_case_no),
    ALGORITHM=INPLACE, LOCK=NONE;
