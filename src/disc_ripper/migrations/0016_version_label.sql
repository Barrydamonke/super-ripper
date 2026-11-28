-- A film import that added a second version of a film already in Radarr: the label in the file's name
-- ("DVD 576p"); NULL for an ordinary import.
ALTER TABLE film_imports ADD COLUMN version_label TEXT;
