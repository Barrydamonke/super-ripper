-- A manual "run next" for a queued encode: higher goes first (see encodes.QUEUE_ORDER).
ALTER TABLE encodes ADD COLUMN priority INTEGER NOT NULL DEFAULT 0;
