CREATE UNIQUE INDEX IF NOT EXISTS uq_task_active_session
ON task_sessions(task_id)
WHERE state IN ('ALLOCATING','ACTIVE','SUSPECT','UNKNOWN','QUARANTINED','TERMINATING');

CREATE UNIQUE INDEX IF NOT EXISTS uq_external_session_owner
ON task_sessions(backend, host_id, session_id)
WHERE state != 'RELEASED' AND session_id IS NOT NULL;

CREATE UNIQUE INDEX IF NOT EXISTS uq_task_active_attempt
ON attempts(task_id)
WHERE status IN ('created','launching','running','suspected','lost',
                'cancel_requested','cancelled_with_recovery_required');

CREATE TRIGGER IF NOT EXISTS task_session_tombstone_insert
BEFORE INSERT ON task_sessions
WHEN NEW.session_id IS NOT NULL AND NEW.state != 'RELEASED'
BEGIN
  SELECT RAISE(ABORT, 'external session is tombstoned')
  WHERE EXISTS (
    SELECT 1 FROM task_sessions
    WHERE backend = NEW.backend AND host_id = NEW.host_id
      AND session_id = NEW.session_id AND state = 'RELEASED'
  );
END;

CREATE TRIGGER IF NOT EXISTS task_session_tombstone_update
BEFORE UPDATE OF session_id, backend, host_id, state ON task_sessions
WHEN NEW.session_id IS NOT NULL AND NEW.state != 'RELEASED'
BEGIN
  SELECT RAISE(ABORT, 'external session is tombstoned')
  WHERE EXISTS (
    SELECT 1 FROM task_sessions
    WHERE backend = NEW.backend AND host_id = NEW.host_id
      AND session_id = NEW.session_id AND state = 'RELEASED'
  );
END;

CREATE TRIGGER IF NOT EXISTS task_session_released_is_terminal
BEFORE UPDATE OF state ON task_sessions
WHEN OLD.state = 'RELEASED' AND NEW.state != 'RELEASED'
BEGIN
  SELECT RAISE(ABORT, 'released session cannot be resurrected');
END;

CREATE TRIGGER IF NOT EXISTS attempt_session_owner_insert
BEFORE INSERT ON attempts
WHEN NEW.session_binding_id IS NOT NULL
BEGIN
  SELECT RAISE(ABORT, 'attempt session owner mismatch')
  WHERE NOT EXISTS (
    SELECT 1 FROM task_sessions WHERE id = NEW.session_binding_id AND task_id = NEW.task_id
  );
END;

CREATE TRIGGER IF NOT EXISTS attempt_session_owner_update
BEFORE UPDATE OF session_binding_id, task_id ON attempts
WHEN NEW.session_binding_id IS NOT NULL
BEGIN
  SELECT RAISE(ABORT, 'attempt session owner mismatch')
  WHERE NOT EXISTS (
    SELECT 1 FROM task_sessions WHERE id = NEW.session_binding_id AND task_id = NEW.task_id
  );
END;
