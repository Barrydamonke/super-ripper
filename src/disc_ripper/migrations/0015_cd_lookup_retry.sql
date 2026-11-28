-- Automatic re-lookup of a CD that couldn't be identified because MusicBrainz was busy or unreachable:
-- how many automatic attempts were made, and when the next is due (UTC ISO time; NULL when none is planned).
ALTER TABLE cd_rips ADD COLUMN lookup_attempts INTEGER NOT NULL DEFAULT 0;
ALTER TABLE cd_rips ADD COLUMN lookup_due_at TEXT;
