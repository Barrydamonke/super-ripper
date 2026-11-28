"""The dashboard's one-line run summary and the count that goes in the browser tab title."""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from datetime import datetime, time, timezone


@dataclass(frozen=True)
class RunSummary:
    ripped: int
    held: int
    failed: int
    encodes_queued: int
    needs_you: int

    @property
    def text(self) -> str:
        n = self.encodes_queued
        return (f"Today: {self.ripped} ripped · {self.held} held · {self.failed} failed · "
                f"{n} encode{'' if n == 1 else 's'} queued")


def local_midnight_utc(now: datetime) -> str:
    """Start of `now`'s local day, as the UTC ISO text stored in the database."""
    local = now.astimezone() if now.tzinfo is None else now
    start = datetime.combine(local.date(), time())
    if local.tzinfo is not None and not isinstance(local.tzinfo, timezone):
        start = start.replace(tzinfo=local.tzinfo)  # a named zone: its own rules
    # else: `now` carries only today's fixed offset, so read the naive midnight in the system zone,
    # which gets a day with a clock change right.
    start = start.astimezone(timezone.utc)
    return start.isoformat(timespec="seconds")


def _held_drives(conn: sqlite3.Connection) -> int:
    """Drives with a scanned DVD / Blu-ray waiting for the owner: held, and nothing queued or running."""
    return conn.execute(
        """
        SELECT COUNT(*) FROM drives d
        WHERE d.present = 1 AND d.enabled = 1 AND d.media_state = 'disc' AND d.disc_type IN ('dvd', 'bluray')
          AND EXISTS (SELECT 1 FROM video_discs v WHERE v.drive_id = d.id
                      AND v.last_seen = (SELECT MAX(last_seen) FROM video_discs WHERE drive_id = d.id)
                      AND (d.video_hold = 1 OR v.held <> '[]'))
          AND NOT EXISTS (SELECT 1 FROM jobs j WHERE j.drive_id = d.id
                          AND j.state IN ('queued', 'waiting_space', 'running'))
        """
    ).fetchone()[0]


def run_summary(conn: sqlite3.Connection, now: datetime, wedged_ids=frozenset()) -> RunSummary:
    """Counts since local midnight (ripped, failed) and right now (held, queued, needs you)."""
    since = local_midnight_utc(now)
    ripped, failed_jobs = conn.execute(
        """
        SELECT COALESCE(SUM(state = 'done' AND (kind = 'rip_cd'
                            OR (kind = 'rip_title' AND json_extract(params, '$.role') = 'main'))), 0),
               COALESCE(SUM(state = 'failed'), 0)
        FROM jobs WHERE finished_at >= ?
        """, (since,)).fetchone()
    failed_encodes, queued = conn.execute(
        "SELECT COALESCE(SUM(state = 'failed' AND finished_at >= ?), 0), COALESCE(SUM(state = 'queued'), 0) "
        "FROM encodes", (since,)).fetchone()
    failed_imports, needs_films = conn.execute(
        "SELECT COALESCE(SUM(state = 'failed' AND updated_at >= ?), 0), "
        # a failed import needs the owner whatever its age (it is actionable), unlike the "today" counts
        # (but not one whose automatic retry is still to come: nothing to do yet)
        "COALESCE(SUM(state IN ('needs_identify', 'needs_replace_ok') OR (state = 'failed' AND NOT "
        "(auto_retried = 1 AND retry_due_at IS NOT NULL AND retry_due_at > ?))), 0) FROM film_imports",
        (since, now.astimezone(timezone.utc).isoformat(timespec="seconds"))).fetchone()
    held = _held_drives(conn)
    wedged = 0
    if wedged_ids:
        marks = ",".join("?" * len(wedged_ids))
        wedged = conn.execute(f"SELECT COUNT(*) FROM drives WHERE present = 1 AND enabled = 1 AND id IN ({marks})",
                              tuple(wedged_ids)).fetchone()[0]
    return RunSummary(ripped=ripped, held=held, failed=failed_jobs + failed_encodes + failed_imports,
                      encodes_queued=queued, needs_you=held + needs_films + wedged)
