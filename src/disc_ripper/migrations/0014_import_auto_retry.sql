-- Automatic retry of an import that failed because Radarr was unreachable:
-- 0 none planned or used, 1 planned (due 5 minutes after the failure), 2 used.
ALTER TABLE film_imports ADD COLUMN auto_retried INTEGER NOT NULL DEFAULT 0;
-- When the planned automatic retry is due (UTC ISO time).
ALTER TABLE film_imports ADD COLUMN retry_due_at TEXT;
