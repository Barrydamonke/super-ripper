"""Identify a ripped film and import its encode into Radarr (one flow per rip, resumable by step)."""

from __future__ import annotations

import asyncio
import dataclasses
import json
import logging
import os
import shutil
from datetime import datetime, timedelta, timezone
from pathlib import Path, PurePosixPath

from . import db, encodes, film_imports, filmid, joblog, presets, settings, versions, video_rips, videofiles
from .clock import parse_utc, utc_now
from .jellyfin import JellyfinError
from .radarr import RadarrError, parse_resolution, parse_runtime, to_candidate

log = logging.getLogger(__name__)

POLL_SECONDS = 5.0
IMPORT_TIMEOUT_SECONDS = 600.0
FOLDER_MOVE_POLL_SECONDS = 2.0
FOLDER_MOVE_TIMEOUT_SECONDS = 120.0
AUTO_RETRY_MINUTES = 5  # wait this long before retrying an import that failed with Radarr unreachable
FOLDER_MOVE_FAILED = "Radarr didn't finish moving the film's folder."
BUSY = "Busy, try again in a moment."
CONFIRM_HOURS = 24
NOT_SEEN = "Jellyfin hasn't shown this film after 24 hours; the rip is kept. Check the library."
MISPLACED = "The imported file isn't where Radarr put it, so the rip is kept. Check the library."
OTHER_IMPORTING = "Another rip of this film is being imported"
NO_RADARR = "Set up Radarr in Settings to import films."
DEFAULT_ROOT = "Movies"
STEPS = ("identify", "claim", "add", "replace", "encode", "import", "unmonitor", "extras", "done")
_CHOOSABLE = {"identifying", "needs_identify", "waiting_other", "needs_replace_ok", "failed", "undone"}


def default_root(conn) -> str:
    """The Radarr root folder to add films to: the setting, or the one named "Movies"."""
    return settings.get(conn, "radarr_root_folder").strip() or DEFAULT_ROOT


CHOICES_TIMEOUT = 3.0


def radarr_choices(client, timeout: float = CHOICES_TIMEOUT) -> tuple[list[dict], list[dict]]:
    """(root folders, quality profiles) from Radarr, or empty lists when it can't answer quickly.
    Blocks up to about two timeouts: call it off the event loop."""
    try:
        roots = client.root_folders(timeout=timeout)
        profiles = client.quality_profiles(timeout=timeout)
    except Exception:  # Radarr down, slow, or refusing: the caller falls back to what is stored
        return [], []
    return ([r for r in roots or [] if isinstance(r, dict) and r.get("path")],
            [p for p in profiles or [] if isinstance(p, dict) and p.get("name")])


def root_options(roots: list[dict], wanted: str) -> list[dict]:
    """The "Where to add it" choices: [{"value", "label", "selected"}]. `wanted` (the setting) is selected,
    else the root named Movies, else the first. Without Radarr's list: the two old names."""
    if not roots:
        roots = [{"path": DEFAULT_ROOT}, {"path": "Other movies"}]
    chosen = find_root(roots, wanted) if wanted else None
    chosen = chosen or find_root(roots, DEFAULT_ROOT) or roots[0]
    return [{"value": r["path"], "label": r["path"], "selected": r is chosen} for r in roots]


def find_root(roots: list[dict], wanted: str) -> dict | None:
    """The Radarr root folder whose path (or last folder name) is `wanted`, ignoring case and slash style."""
    wanted = wanted.replace("\\", "/").rstrip("/").lower()
    for r in roots:
        path = r["path"].replace("\\", "/").rstrip("/")
        if path.lower() == wanted or PurePosixPath(path).name.lower() == wanted:
            return r
    return None


class FlowError(Exception):
    """A step failed for a reason the owner can read; no traceback needed."""


class _Stop(Exception):
    """The flow ends here on purpose; the row already says why."""


class Flow:
    """One run of the steps for a rip. Radarr calls run in a thread; the database is used on the loop."""

    def __init__(self, services, client, rip_id: int):
        self.client, self.rip_id = client, rip_id
        self.conn = db.connect(services.config.db_path)
        self.services = services
        self.log = joblog.JobLog(services.config.config_dir / joblog.LOG_DIRNAME / f"import-{rip_id}.log")
        client.on_call = lambda method, path, outcome: self.log.write(f"{method} {path} -> {outcome}")
        self.movie: dict | None = None

    def close(self) -> None:
        self.client.on_call = None
        self.conn.close()

    # -- helpers ---------------------------------------------------------------------

    def row(self):
        return film_imports.get(self.conn, self.rip_id)

    def set(self, **fields) -> None:
        film_imports.update(self.conn, self.rip_id, utc_now(), **fields)
        self.services.films_changed()
        hook = getattr(self.services, "film_event", None)
        if hook is not None and "state" in fields:
            hook(self.conn, self.rip_id)

    async def call(self, name: str, *args, **kwargs):
        return await asyncio.to_thread(getattr(self.client, name), *args, **kwargs)

    # -- the flow ----------------------------------------------------------------------

    async def run(self, start: str = "identify") -> None:
        step = start
        try:
            for step in STEPS[STEPS.index(start):]:
                self.set(step=step)
                self.log.write(f"step: {step}")
                await getattr(self, f"_step_{step}")()
        except _Stop:
            return
        except Exception as exc:  # any failure stops the import with a reason; Retry resumes at this step
            reason = str(exc) or type(exc).__name__
            if not isinstance(exc, (RadarrError, FlowError, OSError)):
                log.exception("film import: rip #%s failed at %s", self.rip_id, step)
            self.log.write(f"FAILED at {step}: {reason}")
            extra = {}
            row = self.row()
            if isinstance(exc, RadarrError) and exc.unreachable and row is not None and not row["auto_retried"]:
                due = datetime.now().astimezone() + timedelta(minutes=AUTO_RETRY_MINUTES)
                reason += f" Radarr was unreachable; retrying automatically at {due:%H:%M}."
                extra = {"auto_retried": 1, "retry_due_at": due.astimezone(timezone.utc).isoformat(timespec="seconds")}  # planned; sweep_ready runs it once the time has passed
            self.set(state="failed", error=reason, step=step, **extra)

    async def _step_identify(self) -> None:
        info = self.conn.execute(
            "SELECT r.main_title, d.label, d.scan FROM video_rips r LEFT JOIN video_discs d "
            "ON d.fingerprint = r.fingerprint WHERE r.rip_id = ?", (self.rip_id,)).fetchone()
        if info is None or info["main_title"] is None:
            self.set(state="tv_skipped", message="TV: not imported yet")
            self.log.write("no main title: skipped (TV)")
            raise _Stop
        scan = json.loads(info["scan"] or "{}")
        names = [n for n in dict.fromkeys([scan.get("label") or "", filmid.clean_label(info["label"] or "")]) if n]
        seconds = next((t["seconds"] for t in scan.get("titles", []) if t.get("number") == info["main_title"]), 0)
        found: dict[int, filmid.Candidate] = {}
        for name in names:
            for item in await self.call("lookup", name):
                if item.get("tmdbId"):
                    cand = to_candidate(item)
                    found.setdefault(cand.tmdb_id, cand)
        scored = filmid.score(list(found.values()), names, seconds)
        top = filmid.confident(scored)
        self.log.write(f"searched {names}: {len(scored)} candidate(s), confident: {top.title if top else 'none'}")
        if top is None:
            shown = [{**dataclasses.asdict(s.candidate), "title_score": round(s.title_score, 3),
                      "runtime_ok": s.runtime_ok} for s in scored[:5]]
            self.set(state="needs_identify", candidates=shown, message="Pick the film.")
            raise _Stop
        self.set(tmdb_id=top.tmdb_id, title=top.title, year=top.year, root_folder=default_root(self.conn), message="")

    async def _step_claim(self) -> None:
        if not film_imports.claim(self.conn, self.rip_id, self.row()["tmdb_id"], utc_now()):
            self.set(state="waiting_other", message="Another rip of this film is being imported.")
            self.log.write("another rip of this film is being imported: waiting")
            raise _Stop
        self.set(error=None, message="")

    async def _step_add(self) -> None:
        row = self.row()
        movie = await self.call("movie", row["movie_id"]) if row["movie_id"] else None
        if movie is None:
            movie = await self.call("movie_by_tmdb", row["tmdb_id"])
        added = movie is None
        if movie is None:
            roots = await self.call("root_folders")
            wanted = row["root_folder"] or default_root(self.conn)
            root = find_root(roots, wanted)
            if root is None:
                raise RadarrError(f"Radarr has no root folder named {wanted}.")
            profiles = await self.call("quality_profiles")
            if not profiles:
                raise RadarrError("Radarr has no quality profile.")
            profile = profiles[0]
            chosen = settings.get(self.conn, "radarr_quality_profile").strip()
            if chosen:
                profile = next((p for p in profiles if str(p.get("name", "")).lower() == chosen.lower()), None)
                if profile is None:
                    raise RadarrError(f"Radarr has no quality profile named {chosen}.")
            lookup = await self.call("lookup_tmdb", row["tmdb_id"])
            movie = await self.call("add_movie", lookup, root["path"], profile["id"])
            self.log.write(f"added movie #{movie['id']} to {root['path']}")
        self.movie = movie
        extra = {"added_by_us": 1} if added else {}
        if not added and row["prev_monitored"] is None:  # what Undo puts back (an earlier run may have recorded it)
            extra["prev_monitored"] = 1 if movie.get("monitored") else 0
        self.set(movie_id=movie["id"], **extra)

    async def _step_replace(self) -> None:
        if self.movie is None:
            self.movie = await self.call("movie", self.row()["movie_id"])
        await _replace_check(self)

    def pick_encode(self):
        """The encode to import: the one already imported, else the newest finished main-title encode."""
        row = self.row()
        chosen = encodes.get(self.conn, row["encode_id"]) if row["encode_id"] else None
        if chosen is None or not chosen["imported_at"]:
            main = self.conn.execute("SELECT main_title FROM video_rips WHERE rip_id = ?", (self.rip_id,)).fetchone()[0]
            chosen = next((e for e in reversed(encodes.for_rip(self.conn, self.rip_id))
                           if e["title"] == main and e["state"] == "done" and encodes.output_intact(e)), None)
        if chosen is None:
            raise FlowError("No finished encode of the film.")
        return chosen

    async def _step_encode(self) -> None:
        chosen = self.pick_encode()
        self.log.write(f"importing encode #{chosen['id']} ({chosen['preset_name']}): {chosen['output']}")
        self.set(encode_id=chosen["id"])

    async def _step_import(self) -> None:
        row = self.row()
        enc = encodes.get(self.conn, row["encode_id"])
        if enc["imported_at"]:
            self.log.write("already imported")
            return
        output = Path(enc["output"])
        movie = await self.call("movie", row["movie_id"])
        have = movie.get("movieFile") or {}
        if not output.exists() and have.get("path") and have.get("size") == enc["output_bytes"]:
            self.log.write("the file is already in Radarr (an earlier run got that far)")
            self._imported(enc, have["path"])
            return
        view = await self.call("manual_import_view", str(output.parent))
        seen = next((v for v in view if v.get("path") == str(output)), None)
        if seen is None:
            raise RadarrError("Radarr can't see the encoded file in its folder.")
        definitions = await self.call("quality_definitions")
        try:
            found = presets.for_encode(self.conn, enc)
        except ValueError as exc:  # PresetError too: the saved settings don't validate any more
            raise RadarrError(f"The encode's preset settings are no longer valid: "
                              f"{(getattr(exc, 'message', None) or str(exc)).rstrip('.')}.") from None
        if found is None:
            raise RadarrError("The encode's preset is unknown, so its Radarr quality can't be chosen.")
        wanted = filmid.quality_for(enc["disc_type"], found[1])
        definition = next((d for d in definitions if (d.get("quality") or {}).get("name") == wanted
                           or d.get("title") == wanted), None)
        if definition is None:
            raise RadarrError(f"Radarr has no quality named {wanted}.")
        quality = {"quality": definition["quality"], "revision": {"version": 1, "real": 0, "isRepack": False}}
        entry = {"path": str(output), "movieId": row["movie_id"], "quality": quality,
                 "languages": seen.get("languages") or []}
        bin_dir, before = None, set()
        if row["old_path"]:  # replacing: note what is in the recycle bin so the old file can be found after
            try:
                bin_path, visible = await _visible_bin(self)
                if visible:
                    bin_dir = Path(bin_path)
                    before = await asyncio.to_thread(_listing, bin_dir)
            except Exception as exc:  # best effort: the import itself goes on
                self.log.write(f"recycle bin could not be listed: {exc}")
        command_id = await self.call("command", "ManualImport", files=[entry], importMode="move")
        await self._wait_for(command_id)
        movie = await self.call("movie", row["movie_id"])
        have = movie.get("movieFile") or {}
        if not have.get("path") or (have.get("size") is not None and have["size"] != enc["output_bytes"]):
            raise RadarrError("Radarr finished, but the film's file in Radarr is not the new one.")
        if bin_dir is not None:
            try:
                arrived = (await asyncio.to_thread(_listing, bin_dir)) - before
                recycled = next((p for p in sorted(arrived, key=_mtime, reverse=True)
                                 if p.name == Path(row["old_path"]).name), None)
                self.set(recycled_path=str(recycled) if recycled else None)
                if recycled is None:
                    log.warning("film import: rip #%s: the old file is not in the recycle bin", self.rip_id)
                self.log.write(f"recycle bin: {recycled or 'WARNING: the old file was not found there'}")
            except Exception as exc:  # best effort: Radarr has already imported the file
                self.log.write(f"recycle bin could not be searched: {exc}")
        self._imported(enc, have["path"])

    def _imported(self, enc, path: str) -> None:
        now = utc_now()
        with self.conn:
            self.conn.execute("UPDATE encodes SET imported_path = ?, imported_at = ? WHERE id = ?",
                              (path, now, enc["id"]))
        self.set(new_path=path)
        self.log.write(f"imported as {path}")

    async def _wait_for(self, command_id: int, what: str = "import") -> None:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + IMPORT_TIMEOUT_SECONDS
        while True:
            status = await self.call("command_status", command_id)
            if status == "completed":
                return
            if status in ("failed", "aborted", "cancelled", "orphaned"):
                if what == "rename":
                    raise RadarrError(f"Radarr couldn't rename the files ({status}); check Radarr's activity log.")
                raise RadarrError(f"Radarr's import {status}; check Radarr's activity log.")
            if loop.time() > deadline:
                raise RadarrError("Radarr took too long to rename the files." if what == "rename"
                                  else "Radarr took too long to import the file.")
            await asyncio.sleep(POLL_SECONDS)

    async def _step_unmonitor(self) -> None:
        movie = await self.call("movie", self.row()["movie_id"])
        if movie.get("monitored"):
            movie["monitored"] = False
            await self.call("update_movie", movie, move_files=False)
        await self._tidy_folder()

    async def _tidy_folder(self) -> None:
        """When replacing: rename the film's folder to Radarr's own name for it, and follow the file there."""
        row = self.row()
        if not row["old_path"]:
            return
        movie = await self.call("movie", row["movie_id"])
        if settings.get(self.conn, "tidy_folders_on_replace"):
            movie = await self.follow_folder(row["movie_id"], row["tmdb_id"], movie)
        have = (movie.get("movieFile") or {}).get("path")
        if have and have != row["new_path"] and await asyncio.to_thread(Path(have).exists):
            with self.conn:
                self.conn.execute("UPDATE encodes SET imported_path = ? WHERE id = ?", (have, row["encode_id"]))
            self.set(new_path=have)

    async def follow_folder(self, movie_id: int, tmdb_id: int, movie: dict) -> dict:
        """Rename the film's folder to Radarr's own name for it (Radarr moves the files), waiting until they follow.
        Returns the movie as Radarr then shows it."""
        lookup = await self.call("lookup_tmdb", tmdb_id)
        wanted = filmid.folder_name(to_candidate(lookup))
        if PurePosixPath(movie["path"].replace("\\", "/")).name != wanted:
            root = movie.get("rootFolderPath") or str(Path(movie["path"]).parent)
            target = str(Path(root) / wanted)
            await self.call("update_movie", {**movie, "path": target}, move_files=True)
            after = await wait_for_folder_move(self, movie_id, target)
            self.log.write(f"folder tidied: {movie['path']} -> {after['path']}")
            return after
        # an earlier try saved the path; the files may not have followed yet
        shown = (movie.get("movieFile") or {}).get("path")
        if shown and not (Path(shown).is_relative_to(Path(movie["path"])) and await asyncio.to_thread(Path(shown).exists)):
            return await wait_for_folder_move(self, movie_id, movie["path"])
        return movie

    async def _step_extras(self, claim_existing: bool = True) -> None:
        """Copy the disc's extras next to the film. `claim_existing` False (a second version): an extra that is
        already there belongs to the film, not to this import, so Undo must not remove it."""
        row = self.row()
        folder = Path(row["new_path"]).parent / "extras"
        copied = json.loads(row["extras"] or "[]")  # a resumed step keeps what it already copied
        for src in self._extra_sources():
            if self._already_copied(src, copied):
                self.log.write(f"extras: {src.name} was already copied")
                continue
            same = folder / src.name
            if same.is_file() and same.stat().st_size == src.stat().st_size:
                # already in the library (an Undo after clean-up leaves extras there): use it, don't copy again
                self.log.write(f"extras: {src.name} is already in the library; kept")
                if claim_existing:
                    copied.append(str(same))
                    self.set(extras=copied)
                continue
            dest = self._free_name(folder, src.name)
            if dest.name != src.name:
                self.log.write(f"extras: {src.name} is already taken in the folder; using {dest.name}")
            await asyncio.to_thread(self._copy, src, dest)
            self.log.write(f"extras: copied {src} -> {dest}")
            copied.append(str(dest))
            self.set(extras=copied)  # after each file, so Undo and a resume know about it
        self.set(extras=copied)

    @staticmethod
    def _free_name(folder: Path, name: str) -> Path:
        """name, or "<stem> (2).mkv", "(3)"… if a file of that name is already there."""
        dest = folder / name
        n = 2
        while dest.exists():
            dest = folder / f"{Path(name).stem} ({n}){Path(name).suffix}"
            n += 1
        return dest

    @staticmethod
    def _already_copied(src: Path, copied: list[str]) -> bool:
        """One of our earlier copies is this file: the same name (or a " (n)" of it) and size."""
        size = src.stat().st_size
        stem, suffix = src.stem, src.suffix
        for done in map(Path, copied):
            same_name = done.name == src.name or (
                done.suffix == suffix and done.stem.startswith(f"{stem} (") and done.stem.endswith(")"))
            if same_name and done.is_file() and done.stat().st_size == size:
                return True
        return False

    @staticmethod
    def _copy(src: Path, dest: Path) -> None:
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dest)

    def _extra_sources(self) -> list[Path]:
        files = json.loads(self.conn.execute(
            "SELECT files FROM video_rips WHERE rip_id = ?", (self.rip_id,)).fetchone()[0] or "{}")
        done = encodes.for_rip(self.conn, self.rip_id)
        out = []
        for title, entry in sorted(files.items(), key=lambda kv: int(kv[0])):
            if entry.get("role") != "extra":
                continue
            best = next((e for e in reversed(done) if e["title"] == int(title) and e["state"] == "done"
                         and encodes.output_intact(e)), None)
            raw = Path(entry["path"])
            if best:
                out.append(Path(best["output"]))
            elif raw.is_file() and not entry.get("raw_deleted_at"):
                out.append(raw)
            else:
                self.log.write(f"extras: title {title} has no file left; skipped")
        return out

    async def _step_done(self) -> None:
        self.set(state="imported", imported_at=utc_now(), message="", error=None, auto_retried=0, retry_due_at=None)
        self.log.write("done")
        if self.services.jellyfin() is not None:
            self.services.refresher.trigger()


async def wait_for_folder_move(flow: Flow, movie_id: int, target: str) -> dict:
    """Radarr saves a new path at once but moves the files in a queued command: wait until the film's file
    is under the new folder and on disk. Returns the movie as Radarr then shows it."""
    folder = Path(target)
    loop = asyncio.get_running_loop()
    deadline = loop.time() + FOLDER_MOVE_TIMEOUT_SECONDS
    while True:
        movie = await flow.call("movie", movie_id)
        moved = (movie.get("movieFile") or {}).get("path")
        if moved:
            done = Path(moved).is_relative_to(folder) and await asyncio.to_thread(Path(moved).exists)
        else:  # no file to follow: the saved path is all there is
            done = Path(movie["path"]) == folder
        if done:
            return movie
        if loop.time() > deadline:
            raise FlowError(FOLDER_MOVE_FAILED)
        await asyncio.sleep(FOLDER_MOVE_POLL_SECONDS)


def _listing(folder: Path) -> set[Path]:
    return {p for p in folder.rglob("*") if p.is_file()} if folder.is_dir() else set()


def _mtime(path: Path) -> float:
    try:
        return path.stat().st_mtime
    except OSError:
        return 0.0


async def _visible_bin(flow: Flow) -> tuple[str, bool]:
    """Radarr's recycle bin path, and whether this app can see it as a folder."""
    path = (await flow.call("recycle_bin"))[0]
    return path, bool(path) and await asyncio.to_thread(Path(path).is_dir)


def _height(resolution: str | None) -> int | None:
    parsed = parse_resolution(resolution)
    return parsed[1] if parsed and parsed[1] > 0 else None


async def _replace_check(flow: Flow) -> None:
    """Step 4. A film that already has a file is compared with the new encode; it waits unless all is well."""
    movie = flow.movie
    if not movie or not (movie.get("hasFile") or movie.get("movieFile")):
        return
    have = movie.get("movieFile") or {}
    media = have.get("mediaInfo") or {}
    enc = flow.pick_encode()
    problem = ""
    try:
        info = await asyncio.to_thread(videofiles.PROBE, Path(enc["output"]))
    except Exception as exc:  # ffprobe missing or the file unreadable: the checks can't pass
        info, problem = None, f"The new file couldn't be examined ({exc})."
    new_height = info.height if info and info.height > 0 else None
    new_seconds = info.seconds if info and info.seconds > 0 else None
    old_seconds = parse_runtime(media.get("runTime")) or (int(movie.get("runtime") or 0) * 60) or None
    old_height = _height(media.get("resolution"))
    old = {"path": have.get("path"), "size": have.get("size"), "resolution": media.get("resolution"),
           "video_codec": media.get("videoCodec"), "audio_codec": media.get("audioCodec"),
           "audio_channels": media.get("audioChannels"), "seconds": old_seconds}
    new = {"path": enc["output"], "size": enc["output_bytes"],
           "resolution": f"{info.width}x{info.height}" if new_height else None,
           "video_codec": info.video_codec if info else None, "audio_codec": info.audio_codec if info else None,
           "audio_channels": info.audio_channels[0] if info and info.audio_channels else None,
           "seconds": new_seconds}
    reasons: dict[str, str] = {}
    if new_seconds is None or old_seconds is None:
        reasons["length"] = problem or "Radarr doesn't know the old file's length, so it can't be compared."
    elif abs(new_seconds - old_seconds) > max(0.02 * old_seconds, 300):
        reasons["length"] = (f"The new file is {new_seconds / 60:.0f} min long but the old one is "
                             f"{old_seconds / 60:.0f} min.")
    bin_path, visible = await _visible_bin(flow)
    if not bin_path:
        reasons["recycle_bin"] = "Radarr's recycle bin isn't set, so the old file could not be recovered."
    elif not visible:
        reasons["recycle_bin"] = (f"Radarr's recycle bin isn't visible to the ripper at {bin_path}, "
                                  "so Undo couldn't bring the old file back.")
    if new_height is None or old_height is None:
        reasons["resolution"] = problem or "Radarr doesn't know the old file's resolution, so it can't be compared."
    elif new_height < old_height:
        reasons["resolution"] = f"The new file is {new_height}p but the old one is {old_height}p (a downgrade)."
    checks = {name: name not in reasons for name in ("length", "recycle_bin", "resolution")}
    flow.set(replace={"old": old, "new": new, "checks": checks, "reasons": reasons},
             old_path=have.get("path"), old_folder=movie.get("path"))
    ask = settings.get(flow.conn, "ask_before_replace")
    flow.log.write(f"replace check: {checks}; ask before replacing: {ask}")
    if ask or reasons:
        message = " ".join(["This film is already in Radarr.", *reasons.values()]) if reasons else (
            "This film is already in Radarr; replace its file?")
        flow.set(state="needs_replace_ok", message=message)
        raise _Stop


async def approve_replace(services, rip_id: int, typed: str = "") -> str | None:
    """The owner agrees to replace the film's file. Without a recycle bin the word REPLACE must be typed."""
    async def work():
        async def before(flow: Flow):
            row = flow.row()
            if row is None or row["state"] != "needs_replace_ok":
                return "This rip isn't waiting to replace a film."
            if not (await _visible_bin(flow))[1] and typed != "REPLACE":
                return ("Radarr's recycle bin isn't set (or isn't visible to the ripper), so the old file can't be recovered. "
                        "Type REPLACE to replace it anyway.")
            if not film_imports.claim(flow.conn, rip_id, row["tmdb_id"], utc_now()):
                flow.set(state="waiting_other", message="Another rip of this film is being imported.")
                return "Another rip of this film is being imported."
            flow.set(error=None, message="")
            flow.log.write("replace approved")
            return None

        return await _run(services, rip_id, "encode", before)

    return await _locked(services, rip_id, work)


# -- second versions ----------------------------------------------------------------------

NOT_WAITING = "This rip isn't waiting to replace a film."
FORMAT_FIX = ("Radarr's file name still doesn't start with the folder name and ' - '. In Radarr, open "
              "Settings > Media Management > Standard Movie Format and put ' - ' after the title and year.")


class _Refuse(Exception):
    """The second version can't be added now; the message is shown and the row goes back to waiting."""


def _last_name(path: str) -> str:
    return PurePosixPath(str(path).replace("\\", "/")).name


async def version_preview(services, rip_id: int) -> dict:
    """What adding a second version would do, for the waiting screen. {"error": text} when it can't be offered.
    Reads Radarr and the folder; changes nothing."""
    client = services.radarr()
    if client is None:
        return {"error": NO_RADARR}
    flow = Flow(services, client, rip_id)
    try:
        row = flow.row()
        if row is None or row["state"] != "needs_replace_ok" or not row["movie_id"]:
            return {"error": NOT_WAITING}
        try:
            movie = await flow.call("movie", row["movie_id"])
            have = (movie.get("movieFile") or {}).get("path")
            if not have:
                return {"error": "Radarr has no file for this film."}
            enc = flow.pick_encode()
            folder, file = _last_name(movie["path"]), _last_name(have)
            eligible = versions.is_eligible(folder, file)
            renames, new_folder, new_file = [], folder, file
            if not eligible:
                wanted = filmid.folder_name(to_candidate(await flow.call("lookup_tmdb", row["tmdb_id"])))
                if wanted != folder:
                    renames.append({"old": folder, "new": wanted})
                    new_folder = wanted
                for item in await flow.call("rename_preview", row["movie_id"]):
                    renames.append({"old": _last_name(item["existingPath"]), "new": _last_name(item["newPath"])})
                    if _last_name(item["existingPath"]) == file:
                        new_file = _last_name(item["newPath"])
            try:
                info = await asyncio.to_thread(videofiles.PROBE, Path(enc["output"]))
                height = info.height if info.height > 0 else None
            except Exception:  # ffprobe missing or the file unreadable: suggest without a resolution
                height = None
            listing = await asyncio.to_thread(_names_in, Path(movie["path"]))
            names = [new_file if n == file else n for n in listing]
            if new_file not in names:
                names.append(new_file)
        except (RadarrError, FlowError, OSError) as exc:
            return {"error": str(exc)}
        labels = versions.labels_in(new_folder, names)
        suggested = versions.suggest_label(enc["disc_type"], height)
        problem = None if versions.is_eligible(new_folder, new_file) else FORMAT_FIX
        return {"folder": folder, "file": file, "eligible": eligible, "renames": renames, "height": height,
                "suggested": suggested, "labels": labels, "problem": problem,
                "default": versions.default_version([*labels, suggested])}
    finally:
        flow.close()


def _names_in(folder: Path) -> list[str]:
    return [p.name for p in folder.iterdir()] if folder.is_dir() else []


def _is_our_target(target: Path, output: Path) -> bool:
    """The version file is there and is the encode: the encode is gone, or has the same size (a link or copy
    left behind). A file of another size is not ours."""
    try:
        if not target.is_file():
            return False
        return not output.exists() or output.stat().st_size == target.stat().st_size
    except OSError:
        return False


def _quiet_unlink(path: Path) -> None:
    """Drop a leftover after the target is in place; failing to is only a stray file, not a failed placement."""
    try:
        path.unlink(missing_ok=True)
    except OSError:
        log.warning("film import: couldn't remove %s", path)


def _partial_of(target: Path) -> Path:
    return target.with_name(f".{target.name}.partial")


def _place(src: Path, target: Path) -> None:
    """Move `src` to `target` without ever overwriting `target` (FileExistsError) and without ever losing the
    only copy of `src`: a hard link where possible; otherwise through a temporary `.partial` name in the
    folder (a rename, or a copy across filesystems) that is put back if the last step fails."""
    try:
        os.link(src, target)  # fails when target exists
    except FileExistsError:
        raise
    except OSError:  # no hard links here, or another filesystem
        pass
    else:
        _quiet_unlink(src)
        return
    partial = _partial_of(target)
    renamed = False
    try:
        try:
            os.replace(src, partial)
            renamed = True
        except OSError:  # another filesystem: copy, and drop the source only at the end
            shutil.copy2(src, partial)
        try:
            os.link(partial, target)
            linked = True
        except FileExistsError:
            raise
        except OSError:  # no hard links: check, then rename
            linked = False
            if target.exists():
                raise FileExistsError(str(target)) from None
            os.rename(partial, target)
        if linked:
            _quiet_unlink(partial)
    except BaseException:
        if renamed and not src.exists():
            os.replace(partial, src)  # put the encode back
        else:
            partial.unlink(missing_ok=True)
        raise
    if not renamed:
        _quiet_unlink(src)


async def add_version(services, rip_id: int, label: str, confirm_renames: bool = False) -> str | None:
    """Add a second version (see _add_version_now). It runs as its own tracked task: if the caller is cancelled
    (a browser that went away), the rename and the move still finish and the row ends up right."""
    task = asyncio.create_task(_add_version_now(services, rip_id, label, confirm_renames),
                               name=f"film version {rip_id}")
    services._import_tasks.add(task)
    task.add_done_callback(services._import_tasks.discard)
    return await asyncio.shield(task)


async def _add_version_now(services, rip_id: int, label: str, confirm_renames: bool = False) -> str | None:
    """Keep the film's file and add this rip's encode beside it as a second version (Jellyfin groups files
    named "<folder> - <label>.mkv"). Returns why it can't, or None. Radarr is only asked to rename."""
    client = services.radarr()
    if client is None:
        return NO_RADARR

    async def work():
        flow = Flow(services, client, rip_id)
        tmdb_id = None
        try:
            row = flow.row()
            if row is None or row["state"] != "needs_replace_ok" or not row["movie_id"]:
                return NOT_WAITING
            if (problem := versions.check_label(label)) is not None:
                return problem
            before = {"step": row["step"], "message": row["message"]}
            flow.set(step="version")  # before the claim: a crash between the two must not leave a Replace retry
            if not film_imports.claim(flow.conn, rip_id, row["tmdb_id"], utc_now()):
                flow.set(step=before["step"])
                return OTHER_IMPORTING + "; try again when it is done."
            tmdb_id = row["tmdb_id"]
            flow.set(error=None, message="")
            flow.log.write(f"adding a second version: {label!r}")
            flow.placed = False
            try:
                await _add_version(flow, row, label, confirm_renames)
            except (_Refuse, RadarrError, FlowError, OSError) as exc:
                reason = str(exc) or type(exc).__name__
                flow.log.write(f"second version stopped: {reason}")
                if flow.placed:  # the file is in the library: never go back to waiting
                    return f"Added, but {reason}"
                flow.set(state="needs_replace_ok", error=None, **before)
                return reason
            except BaseException:
                if not flow.placed:
                    flow.set(state="needs_replace_ok", error=None, **before)
                raise
            return None
        finally:
            flow.close()
            if tmdb_id:
                conn = db.connect(services.config.db_path)
                try:
                    if (now := film_imports.get(conn, rip_id)) is not None and now["state"] != "importing":
                        for waiting in [r["rip_id"] for r in film_imports.waiting_for(conn, tmdb_id)]:
                            _spawn(services, _wake(services, waiting), f"film import {waiting}")
                finally:
                    conn.close()

    return await _locked(services, rip_id, work)


async def _add_version(flow: Flow, row, label: str, confirm_renames: bool) -> None:
    movie = await flow.call("movie", row["movie_id"])
    have = (movie.get("movieFile") or {}).get("path")
    if not have:
        raise _Refuse("Radarr has no file for this film.")
    folder_name, file_name = _last_name(movie["path"]), _last_name(have)
    if not versions.is_eligible(folder_name, file_name):
        if not confirm_renames:
            raise _Refuse("Confirm the renames first.")
        flow.log.write("renames confirmed")
        movie = await flow.follow_folder(row["movie_id"], row["tmdb_id"], movie)
        items = await flow.call("rename_preview", row["movie_id"])
        if items:
            command_id = await flow.call("command", "RenameFiles", movieId=row["movie_id"],
                                         files=[i["movieFileId"] for i in items])
            await flow._wait_for(command_id, "rename")
            flow.log.write(f"Radarr renamed {len(items)} file(s)")
        movie = await flow.call("movie", row["movie_id"])
        have = (movie.get("movieFile") or {}).get("path") or ""
        folder_name, file_name = _last_name(movie["path"]), _last_name(have)
        # the old file and folder have new names: later Replace and Undo must use them
        replace = json.loads(row["replace"] or "{}")
        if isinstance(replace.get("old"), dict):
            replace["old"]["path"] = have
        flow.set(old_path=have or None, old_folder=movie["path"], replace=replace)
        if not versions.is_eligible(folder_name, file_name):
            raise _Refuse(FORMAT_FIX)
    folder = Path(movie["path"])
    listing = await asyncio.to_thread(_names_in, folder)
    if not listing and not await asyncio.to_thread(folder.is_dir):
        raise _Refuse(f"The film's folder isn't visible to the ripper at {folder}.")
    enc = flow.pick_encode()
    source = Path(enc["output"])
    target = folder / versions.version_name(folder_name, label, source.suffix)
    taken = {x.lower() for x in versions.labels_in(folder_name, listing)}
    if label.lower() in taken or await asyncio.to_thread(target.exists):
        raise _Refuse(f"A version called {label} is already in the film's folder.")
    # Recorded before the file moves, so a restart can tell what was meant (see recover_version).
    flow.set(encode_id=enc["id"], version_label=label, new_path=str(target))
    placing = asyncio.ensure_future(asyncio.to_thread(_place, source, target))
    try:
        await asyncio.shield(placing)
    except asyncio.CancelledError:
        # Shutting down while the thread works: let it finish, and leave the row at step "version" so
        # recover_versions finishes or undoes it at the next start.
        try:
            await placing
            flow.placed = True
        except BaseException:
            flow.set(encode_id=None, version_label=None, new_path=None)
        raise
    except FileExistsError:
        flow.set(encode_id=None, version_label=None, new_path=None)
        raise _Refuse(f"A version called {label} is already in the film's folder.") from None
    except BaseException:
        flow.set(encode_id=None, version_label=None, new_path=None)
        raise
    flow.placed = True
    flow.log.write(f"second version placed: {target}")
    await _finish_version(flow, enc, target)


async def _finish_version(flow: Flow, enc, target: Path) -> None:
    """The version file is in place: record it first, then the extras and the Jellyfin refresh, which can only
    add a note if they fail."""
    flow.set(old_path=None, old_folder=None, recycled_path=None, state="imported", step="done",
             imported_at=utc_now(), message="", error=None, auto_retried=0, retry_due_at=None)
    flow._imported(enc, str(target))
    message = ""
    try:
        await flow._step_extras(claim_existing=False)
    except Exception as exc:  # the version is in place; the extras are a bonus
        flow.log.write(f"extras failed: {exc}")
        message = "Added, but some extras couldn't be copied."
    if message:
        flow.set(message=message)
    flow.log.write("done")
    try:
        if flow.services.jellyfin() is not None:
            flow.services.refresher.trigger()
    except Exception as exc:
        flow.log.write(f"Jellyfin refresh failed: {exc}")


async def _recover_version(services, rip_id: int) -> str | None:
    """A restart (or crash) interrupted adding a second version. If the version file was placed, finish it;
    otherwise put everything back and wait for the owner again. Never runs the Replace flow."""
    client = services.radarr()
    if client is None:
        return NO_RADARR
    flow = Flow(services, client, rip_id)
    try:
        row = flow.row()
        if row is None or row["step"] != "version" or row["state"] not in ("failed", "importing"):
            return "Nothing to retry."
        enc = encodes.get(flow.conn, row["encode_id"]) if row["encode_id"] else None
        target = Path(row["new_path"]) if row["new_path"] else None
        flow.log.write("second version interrupted; checking what was done")
        if enc is not None and target is not None and await asyncio.to_thread(
                _is_our_target, target, Path(enc["output"])):
            await asyncio.to_thread(Path(enc["output"]).unlink, missing_ok=True)  # a link or copy was left behind
            await asyncio.to_thread(_partial_of(target).unlink, missing_ok=True)
            flow.log.write(f"second version was in place: {target}")
            await _finish_version(flow, enc, target)
        else:
            if enc is not None and target is not None:
                partial, output = _partial_of(target), Path(enc["output"])
                if await asyncio.to_thread(partial.exists):
                    if await asyncio.to_thread(output.exists):
                        await asyncio.to_thread(partial.unlink)
                    else:
                        await asyncio.to_thread(os.replace, partial, output)
                        flow.log.write("the encode was put back")
            flow.set(state="needs_replace_ok", step="replace", version_label=None, new_path=None, encode_id=None,
                     error=None, message="This film is already in Radarr; replace its file?")
            flow.log.write("second version not placed; waiting again")
        tmdb_id = row["tmdb_id"]
    finally:
        flow.close()
    conn = db.connect(services.config.db_path)
    try:
        for waiting in [r["rip_id"] for r in film_imports.waiting_for(conn, tmdb_id)] if tmdb_id else []:
            _spawn(services, _wake(services, waiting), f"film import {waiting}")
    finally:
        conn.close()
    return None


async def recover_versions(services) -> None:
    """Start-up: finish or undo each second version a restart interrupted."""
    ids = await asyncio.to_thread(services._db, lambda conn: [r["rip_id"] for r in conn.execute(
        "SELECT rip_id FROM film_imports WHERE step = 'version' AND state IN ('failed', 'importing')")])
    for rip_id in ids:
        try:
            await _locked(services, rip_id, lambda rip_id=rip_id: _recover_version(services, rip_id))
        except Exception:
            log.exception("film import: recovering the second version of rip #%s failed", rip_id)


# -- entry points -------------------------------------------------------------------------


async def _locked(services, rip_id: int, work) -> str | None:
    lock = services.import_lock(rip_id)
    if lock.locked():
        return BUSY
    async with lock:
        return await work()


async def _run(services, rip_id: int, start: str, before=None) -> str | None:
    client = services.radarr()
    if client is None:
        return NO_RADARR
    flow = Flow(services, client, rip_id)
    woken: list[int] = []
    try:
        if before is None:
            film_imports.ensure(flow.conn, rip_id, utc_now())
        else:
            error = await before(flow)
            if error:
                return error
        await flow.run(start)
        row = flow.row()
        if row["tmdb_id"] and row["state"] not in ("importing", "waiting_other"):
            woken = [r["rip_id"] for r in film_imports.waiting_for(flow.conn, row["tmdb_id"])]
    finally:
        flow.close()
    for waiting in woken:  # this rip no longer holds the film: the rips waiting for it go on from the claim
        _spawn(services, _wake(services, waiting), f"film import {waiting}")
    return None


async def _wake(services, rip_id: int) -> None:
    try:
        await _locked(services, rip_id, lambda: _run(services, rip_id, "claim"))
    except Exception:
        log.exception("film import: rip #%s crashed", rip_id)


def _spawn(services, coro, name: str) -> None:
    task = asyncio.create_task(coro, name=name)
    services._import_tasks.add(task)
    task.add_done_callback(services._import_tasks.discard)


async def run_import(services, rip_id: int) -> None:
    """Identify the rip's film and import it, from the first step. Does nothing without Radarr."""
    if services.radarr() is None:
        return
    await _locked(services, rip_id, lambda: _run(services, rip_id, "identify"))


async def retry_import(services, rip_id: int, *, automatic: bool = False) -> str | None:
    """Resume a failed import at the step that failed. Returns a message when it can't.
    A manual retry starts a new failure streak (the automatic retry is available again); the automatic one is used up."""
    async def work():
        conn = db.connect(services.config.db_path)
        try:
            row = film_imports.get(conn, rip_id)
        finally:
            conn.close()
        if row is None or row["state"] not in ("failed", "waiting_other"):
            return "Nothing to retry."
        if row["step"] == "version":  # a second version was being added: finish or undo that, never Replace
            return None if automatic else await _recover_version(services, rip_id)
        if automatic and (row["state"] != "failed" or row["auto_retried"] != 1):
            return "Nothing to retry."  # the plan was cancelled (another film chosen, Undo, a manual retry)
        start = row["step"] if row["step"] in STEPS else "identify"
        if STEPS.index(start) > STEPS.index("claim") and not row["tmdb_id"]:
            start = "identify"
        after_claim = STEPS.index(start) > STEPS.index("claim")

        async def before(flow: Flow):
            flow.set(auto_retried=2 if automatic else 0, retry_due_at=None)
            if after_claim:  # the one-import-per-film claim was released when this rip failed
                if not film_imports.claim(flow.conn, rip_id, row["tmdb_id"], utc_now()):
                    flow.set(state="waiting_other", message=OTHER_IMPORTING)
                    flow.log.write("another rip of this film is being imported: waiting")
                    return OTHER_IMPORTING
                flow.set(error=None)
            else:
                flow.set(state="identifying", error=None)

        return await _run(services, rip_id, start, before)

    return await _locked(services, rip_id, work)


async def choose_film(services, rip_id: int, ref, root_folder: str | None = None) -> str | None:
    """The owner picked the film (a TMDb ID, an IMDb ID or a link): import from the claim step."""
    parsed = filmid.parse_ref(str(ref))
    if parsed is None:
        return "Enter an IMDb ID, a TMDb ID or a TMDb/IMDb link."
    main = await asyncio.to_thread(services._db, lambda conn: conn.execute(
        "SELECT main_title FROM video_rips WHERE rip_id = ?", (rip_id,)).fetchone())
    if main is None or main["main_title"] is None:
        return "Only films can be imported."

    async def before(flow: Flow):
        row = flow.row()
        if row is not None and row["state"] not in _CHOOSABLE:
            return "This rip can't be changed now."
        if row is not None and (row["new_path"] or flow.conn.execute(
                "SELECT 1 FROM encodes WHERE rip_id = ? AND imported_at IS NOT NULL", (rip_id,)).fetchone()):
            return "This rip's file is already in the library; press Undo first."
        try:
            kind, value = parsed
            lookup = await flow.call("lookup_imdb" if kind == "imdb" else "lookup_tmdb",
                                     value if kind == "imdb" else int(value))
            cand = to_candidate(lookup)
        except RadarrError as exc:
            return str(exc)
        except (KeyError, TypeError, ValueError):
            return "Radarr doesn't know that film."
        film_imports.ensure(flow.conn, rip_id, utc_now())
        flow.set(tmdb_id=cand.tmdb_id, title=cand.title, year=cand.year,
                 root_folder=root_folder or default_root(flow.conn), prev_monitored=None,
                 state="identifying", movie_id=None, error=None, message="", old_path=None, old_folder=None,
                 recycled_path=None, replace={}, new_path=None, extras=[], encode_id=None, added_by_us=0, step="",
                 auto_retried=0, retry_due_at=None)
        flow.log.write(f"chosen: {cand.title} ({cand.year}) tmdb {cand.tmdb_id}")
        return None

    return await _locked(services, rip_id, lambda: _run(services, rip_id, "claim", before))


def failed_title(conn, rip_id: int) -> tuple[int, str] | None:
    """(title, "rip" | "encode") for the first title whose latest rip attempt or latest encode attempt
    failed or (encode) was interrupted and not queued again (a cancelled one is the owner's choice and never counts), or None."""
    latest: dict[int, str] = {}
    for title, _job, state in video_rips.attempts(conn, rip_id):  # oldest first: the last one per title wins
        latest[title] = state
    found = {t: "rip" for t, state in latest.items() if state == "failed"}
    latest = {}
    for e in encodes.for_rip(conn, rip_id):
        latest[e["title"]] = e["state"]
    for t, state in latest.items():
        if state in ("failed", "interrupted"):  # interrupted now means it gave up after repeated restarts
            found.setdefault(t, "encode")
    return (t := min(found), found[t]) if found else None


def import_wait(conn, rip_id: int, retry_pending=None, *, ignore_failed: bool = False) -> tuple[str, int] | None:
    """Why this rip can't import yet, as (reason, count), or None when it is ready. Reasons: "no_rip",
    "ripping", "has_import", "retry_pending", "encoding" (count = encodes still queued or running),
    "failed_title", "no_main_encode"."""
    rip = conn.execute("SELECT state, main_title, import_anyway FROM video_rips WHERE rip_id = ?",
                       (rip_id,)).fetchone()
    if rip is None:
        return ("no_rip", 0)
    if rip["state"] == "ripping":
        return ("ripping", 0)
    row = film_imports.get(conn, rip_id)
    if row is not None and row["state"] != "identifying":
        return ("has_import", 0)
    if retry_pending is not None and retry_pending(rip_id):
        return ("retry_pending", 0)
    rows = encodes.for_rip(conn, rip_id)
    pending = sum(1 for e in rows if e["state"] in ("queued", "running"))
    if pending:
        return ("encoding", pending)
    if not (ignore_failed or rip["import_anyway"]) and failed_title(conn, rip_id) is not None:
        return ("failed_title", 0)
    if rip["main_title"] is None:  # TV-like: the flow marks it tv_skipped
        done = any(e["state"] == "done" for e in rows)
    else:
        done = any(e["state"] == "done" and e["title"] == rip["main_title"] for e in rows)
    return None if done else ("no_main_encode", 0)


def ready_to_import(conn, rip_id: int, retry_pending=None, *, ignore_failed: bool = False) -> bool:
    """The whole disc is done: nothing left to rip, no encode of it queued or running, no retry waiting
    to happen, no failed title (unless the owner pressed Import anyway), and the main title has a
    finished encode. Importing earlier missed extras still being ripped, and the clean-up then deleted
    the folder under them."""
    return import_wait(conn, rip_id, retry_pending, ignore_failed=ignore_failed) is None


def waiting_text(conn, rip_id: int) -> str | None:
    """What the Films page says while a rip's import waits for encodes, or None."""
    wait = import_wait(conn, rip_id)
    if wait is not None and wait[0] == "no_main_encode":
        return "The main title isn't being encoded; press Encode."
    if wait is None or wait[0] != "encoding":
        return None
    rip = conn.execute("SELECT main_title FROM video_rips WHERE rip_id = ?", (rip_id,)).fetchone()
    pending = [e for e in encodes.for_rip(conn, rip_id) if e["state"] in ("queued", "running")]
    main_pending = rip["main_title"] is not None and any(e["title"] == rip["main_title"] for e in pending)
    if main_pending and len(pending) == 1:
        return "Waiting for the main title's encode"
    return f"Waiting for {len(pending)} encode{'' if len(pending) == 1 else 's'}"


def import_rip_for(conn, encode_id: int, retry_pending=None) -> int | None:
    """The rip whose import this finished encode may start, or None."""
    enc = encodes.get(conn, encode_id)
    if enc is None:
        return None
    return enc["rip_id"] if ready_to_import(conn, enc["rip_id"], retry_pending) else None


def _retry_pending(services):
    return getattr(services, "retry_pending", None)


async def maybe_start(services, rip_id: int) -> None:
    """Start the import of a rip in the background once it is ready (see ready_to_import)."""
    if services.radarr() is None or services.import_lock(rip_id).locked():
        return
    if not await asyncio.to_thread(services._db, ready_to_import, rip_id, _retry_pending(services)):
        return
    _spawn(services, _background(services, rip_id), f"film import {rip_id}")


async def encode_done(services, encode_id: int) -> None:
    """A finished encode may complete its disc: start the import then."""
    if services.radarr() is None:
        return
    rip_id = await asyncio.to_thread(services._db, import_rip_for, encode_id, _retry_pending(services))
    if rip_id is not None:
        await maybe_start(services, rip_id)


async def _auto_retry(services, rip_ids: list[int]) -> None:
    """The planned automatic retries, one at a time."""
    try:
        for rip_id in rip_ids:
            try:
                await retry_import(services, rip_id, automatic=True)
            except Exception:
                log.exception("film import: rip #%s automatic retry crashed", rip_id)
            finally:
                services._auto_retrying.discard(rip_id)
    finally:
        services._auto_retrying.difference_update(rip_ids)


async def sweep_ready(services, now: datetime | None = None) -> None:
    """Start the import of every film rip that is ready but has no import yet (a missed trigger: an
    encode that failed, a restart, Radarr set up later). One query, then a readiness check each.
    Also runs the automatic retry of imports that failed with Radarr unreachable, once it is due."""
    if services.radarr() is None:
        return
    stamp = (now or datetime.now(timezone.utc)).astimezone(timezone.utc).isoformat(timespec="seconds")
    due = [rip_id for rip_id in await asyncio.to_thread(services._db, lambda conn: [r["rip_id"] for r in conn.execute(
        "SELECT rip_id FROM film_imports WHERE state = 'failed' AND auto_retried = 1 AND retry_due_at <= ? "
        "ORDER BY rip_id", (stamp,))])
        if rip_id not in services._auto_retrying  # already queued or running
        and (services.config.downloads_dir / str(rip_id)).is_dir()]  # the folder is gone: leave it failed
    if due:
        services._auto_retrying.update(due)
        _spawn(services, _auto_retry(services, due), "film import auto retry")

    def find(conn):
        pending = _retry_pending(services)
        return [r["rip_id"] for r in conn.execute(
            "SELECT rip_id FROM video_rips WHERE main_title IS NOT NULL "
            "AND rip_id NOT IN (SELECT rip_id FROM film_imports) ORDER BY rip_id")
            if (services.config.downloads_dir / str(r["rip_id"])).is_dir()  # deleted folder = discarded rip
            and ready_to_import(conn, r["rip_id"], pending)]

    for rip_id in await asyncio.to_thread(services._db, find):
        await maybe_start(services, rip_id)


async def import_anyway(services, rip_id: int) -> None:
    """The owner chose to import without the title that failed."""
    def mark(conn):
        with conn:
            conn.execute("UPDATE video_rips SET import_anyway = 1 WHERE rip_id = ?", (rip_id,))

    await asyncio.to_thread(services._db, mark)
    await maybe_start(services, rip_id)


async def _background(services, rip_id: int) -> None:
    try:
        await run_import(services, rip_id)
    except Exception:
        log.exception("film import: rip #%s crashed", rip_id)


# -- Jellyfin confirmation and clean-up ----------------------------------------------------


def _seen_in(sources, path: str, size: int) -> bool:
    """Jellyfin may mount the library elsewhere, so compare the file's name and size, not its folder."""
    name = PurePosixPath(path.replace("\\", "/")).name
    return any(s == size and PurePosixPath(str(p).replace("\\", "/")).name == name for p, s in sources)


async def confirm_and_clean(services, now: datetime) -> None:
    """Move imported films on: once Jellyfin shows the file (or, without Jellyfin, 24 h on), delete the rip's folder."""
    rows = await asyncio.to_thread(services._db, lambda conn: conn.execute(
        "SELECT rip_id FROM film_imports WHERE state = 'imported' ORDER BY rip_id").fetchall())
    for rip in rows:
        lock = services.import_lock(rip["rip_id"])
        if lock.locked():  # a flow (Undo, Retry...) is working on it
            continue
        async with lock:
            try:
                await _confirm_one(services, rip["rip_id"], now)
            except Exception:
                log.exception("film import: confirming rip #%s failed", rip["rip_id"])


async def _confirm_one(services, rip_id: int, now: datetime) -> None:
    conn = db.connect(services.config.db_path)
    try:
        row = film_imports.get(conn, rip_id)
        if row is None or row["state"] != "imported" or not row["imported_at"] or not row["new_path"]:
            return
        jlog = joblog.JobLog(services.config.config_dir / joblog.LOG_DIRNAME / f"import-{rip_id}.log")
        waited = now - parse_utc(row["imported_at"]) >= timedelta(hours=CONFIRM_HOURS)
        folder = services.config.downloads_dir / str(int(rip_id))
        new = Path(row["new_path"])
        if not await asyncio.to_thread(_library_file_safe, new, folder):
            if row["message"] != MISPLACED:
                film_imports.update(conn, rip_id, utc_now(), message=MISPLACED)
                services.films_changed()
                jlog.write(MISPLACED)
            return
        client = services.jellyfin()
        if client is None:
            ready = waited
        else:
            try:
                size = (await asyncio.to_thread(new.stat)).st_size
                sources = await asyncio.to_thread(client.movie_sources, row["tmdb_id"], row["title"] or "")
            except (JellyfinError, OSError) as exc:
                jlog.write(f"Jellyfin check failed, will try again: {exc}")
                return
            ready = _seen_in(sources, str(new), size)
            if not ready:
                if waited and row["message"] != NOT_SEEN:
                    film_imports.update(conn, rip_id, utc_now(), message=NOT_SEEN)
                    services.films_changed()
                    jlog.write("Jellyfin has not shown the film after 24 hours; the rip is kept")
                return
        if not ready:
            return
        if await asyncio.to_thread(_disc_has_work, conn, rip_id, getattr(services, "retry_pending", None)):
            jlog.write("clean-up postponed: the disc still has work")
            return
        try:
            await asyncio.to_thread(_remove, folder)
        except OSError as exc:
            jlog.write(f"clean-up failed, will try again: {exc}")
            return
        film_imports.update(conn, rip_id, utc_now(), state="in_jellyfin", message="")
        services.films_changed()
        hook = getattr(services, "film_event", None)
        if hook is not None:
            hook(conn, rip_id)
        jlog.write(f"{'Jellyfin has the film' if client else '24 hours passed'}; deleted {folder}")
    finally:
        conn.close()


def _disc_has_work(conn, rip_id: int, retry_pending=None) -> bool:
    """Something of this disc is still to be ripped or encoded; its folder must stay."""
    if retry_pending is not None and retry_pending(rip_id):
        return True
    rip = conn.execute("SELECT state FROM video_rips WHERE rip_id = ?", (rip_id,)).fetchone()
    if rip is not None and rip["state"] in ("ripping", "move_failed"):
        return True
    # A queued job whose drive no longer has its disc can never run: it mustn't hold clean-up forever.
    if conn.execute("SELECT 1 FROM jobs LEFT JOIN drives ON drives.id = jobs.drive_id "
                    "WHERE jobs.kind = 'rip_title' AND json_extract(jobs.params, '$.rip_id') = ? "
                    "AND (jobs.state = 'running' OR (jobs.state IN ('queued', 'waiting_space') "
                    "AND drives.media_state = 'disc')) LIMIT 1", (rip_id,)).fetchone():
        return True
    # An interrupted encode counts only while it is the newest for its title (a Retry inserts a newer row).
    return conn.execute(
        "SELECT 1 FROM encodes e WHERE e.rip_id = ? AND (e.state IN ('queued', 'running') OR (e.state = 'interrupted' "
        "AND NOT EXISTS (SELECT 1 FROM encodes n WHERE n.rip_id = e.rip_id AND n.title = e.title AND n.id > e.id))) "
        "LIMIT 1", (rip_id,)).fetchone() is not None


def _library_file_safe(new: Path, folder: Path) -> bool:
    """The imported file exists and does not live inside the folder about to be deleted."""
    try:
        return new.is_file() and not new.resolve().is_relative_to(folder.resolve())
    except OSError:
        return False


def _remove(folder: Path) -> None:
    if folder.exists():
        shutil.rmtree(folder)


async def resume_after_restart(services) -> None:
    """Start-up: interrupted imports fail (Retry resumes them); rips waiting for a free film go on."""
    def prepare(conn):
        film_imports.fail_interrupted(conn, utc_now())
        return [r["rip_id"] for r in film_imports.resumable_waiting(conn)]

    for rip_id in await asyncio.to_thread(services._db, prepare):
        _spawn(services, _wake(services, rip_id), f"film import {rip_id}")
    await recover_versions(services)
