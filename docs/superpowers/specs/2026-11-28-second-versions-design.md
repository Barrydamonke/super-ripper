# Second versions of a film

Nov 28, 2026. Builds item P3 (second versions) of `docs/change-ideas.md` and the "Second-version naming" section of the design plan. "Keep lossless" is not part of this.

## Why

The owner sometimes owns more than one cut or release of a film (a DVD and a Blu-ray, a theatrical and an extended cut). Today a rip of a film already in Radarr can only replace the existing file or be skipped. The owner wants to keep both, with Jellyfin showing a version picker on one film.

## Goals

- When a rip turns out to be a film already in Radarr, the waiting screen offers **Add as second version** beside Replace, Skip and Choose a different film.
- Files are named the way Jellyfin groups versions, so the film shows once with a picker.
- Undo works like it does for other imports.

## Non-goals

- Keep lossless (raw MKV as a second version).
- A "second version" tick on the drive card before ripping.
- TV episodes.
- A CD replace.

## Anti-goals

- Never touch, rename or delete the existing Radarr file, except through Radarr's own rename after the owner confirms the preview.
- Never hand the second file to Radarr: Radarr tracks one file per film and would treat it as a replacement.

## Jellyfin's rules (docs.jellyfin.org, movies → Multiple Versions, read Nov 28, 2026)

- Every version file must begin with the parent folder's name exactly, character for character, including any year and provider ID tag (e.g. `[imdbid-tt…]`), then a separator, then a free-text label. The separator may be a hyphen, dot or underscore, or the label may be in square brackets; spaces around it are optional. We always use ` - `.
- Versions are listed alphabetically, except labels ending in `p` or `i` ("resolution names"), which sort from highest to lowest resolution. The first one is the default.
- When the folder has a provider ID, every version file must carry it too (it does automatically, because the file name starts with the folder name).
- `VIDEO_TS`/`BDMV` folders don't support versions (not relevant: we always write MKV files).

## Approaches considered

1. **Place the file ourselves next to Radarr's file (chosen).** Radarr keeps tracking its file; the app moves the encode into the film's folder with Jellyfin's naming and asks Jellyfin to refresh. Simple, and matches the design plan.
2. Import through Radarr and then move Radarr's file aside. Rejected: Radarr would recycle the old file first (it treats any import as a replacement), so undo and safety get complicated.
3. Ask Jellyfin to merge two separate items (`POST /Videos/MergeVersions`). Rejected: merges are stored only in Jellyfin's database, are lost on a rescan in some versions, and need the file somewhere first anyway.

## Design (owner's choices marked)

**Where it appears (owner's choice).** Only on the waiting screen of a rip in `needs_replace_ok`: a fourth choice, **Add as second version**, with a label box. With "Ask before replacing" off, a replace that passes every check still happens on its own; the choice is there whenever the screen is shown.

**Label (owner's choice: suggested, editable).** Pre-filled from the disc type and the encode's resolution, e.g. `DVD 576p`, `Blu-ray 1080p`. The owner can type anything, e.g. `Extended Cut`. Refused when blank, longer than 60 characters, containing characters a file name can't hold (`/ \ : * ? " < > |` or control characters), or when a file with the resulting name already exists in the folder.

**Default-version note.** The screen says which version Jellyfin will play by default after the add, computed with Jellyfin's ordering rule from the labels of the version files already in the folder plus the new one.

**Eligibility and renames (owner's choice: rename through Radarr).** Before placing the file, the app reads the film's folder and current file from Radarr. The existing file is eligible when its name starts with the folder name followed by ` - `. If not:
- The screen shows the renames Radarr would make: the folder to Radarr's own folder name for the film (same as the existing "tidy folder" step), and the file per Radarr's rename preview (`GET /api/v3/rename?movieId=`).
- On **Confirm renames**, the app runs the folder move (existing tidy-folder code) and Radarr's `RenameFiles` command for that file, waits for both, and checks eligibility again. If it still isn't eligible (e.g. Radarr's movie format has no ` - `), it stops with a message saying what the owner must change in Radarr (Settings → Media Management → Standard Movie Format must put ` - ` after the title/year).

**Placing the version.**
1. Target: `<film folder>/<folder name> - <label><ext of the encode>`.
2. The encode is moved there through a temporary name in the same folder (`.<name>.partial`), then renamed, so a crash can't leave half a file under the final name. Same filesystem: a rename; otherwise a copy then rename.
3. Extras go into the film's `extras` folder through the existing extras step (it already reuses files that are already there).
4. Jellyfin is asked to refresh (the existing debounced trigger). Radarr is not told; its monitoring is left as is.
5. The import row is `imported` with a new `version_label` column (migration 0016) and `new_path` set to the version file. The Films list says "· second version: <label>". Discord's "Imported" message reads "Added a second version of <Title (Year)>: <label>".
6. Clean-up of the rip folder follows the existing Jellyfin confirmation (Jellyfin's media sources for the film include the new file by name and size).

**Undo.** For a row with `version_label`: move the version file back to the rip's downloads folder, remove the extras this import added, leave Radarr and the existing file alone, then reset the row as other undos do (back to waiting for a film). Undoing a rename isn't attempted.

## Left to the builder

- Exact text of messages, within the app's plain short style.
- How the rename preview is shown (a short list "old → new").
- Whether the extras step is reused directly or factored.
