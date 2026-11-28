import json
import asyncio
from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

from disc_ripper import db, summary

LOCAL = ZoneInfo("Europe/Berlin")
NOW = datetime(2026, 5, 10, 15, 0, tzinfo=LOCAL)  # local midnight = 2026-05-09T22:00:00 UTC
BEFORE = "2026-05-09T21:59:00+00:00"  # yesterday, local
AFTER = "2026-05-09T22:01:00+00:00"  # today, local


@pytest.fixture
def conn(config):
    c = db.connect(config.db_path)
    db.migrate(c)
    c.execute("INSERT INTO drives (id, id_source, label, first_seen, last_seen, present, enabled) "
              "VALUES ('d1', 'port', 'D1', 't', 't', 1, 1)")
    c.commit()
    yield c
    c.close()


def job(conn, kind, state, finished, params=None):
    conn.execute("INSERT INTO jobs (drive_id, kind, state, params, created_at, finished_at) "
                 "VALUES ('d1', ?, ?, ?, 't', ?)", (kind, state, json.dumps(params or {}), finished))
    conn.commit()


def encode(conn, state, finished=None, n=[0]):
    n[0] += 1
    conn.execute("INSERT INTO encodes (rip_id, title, role, source, disc_type, source_seconds, source_bytes, "
                 "preset_id, state, created_at, finished_at) VALUES (?, 1, 'main', 'x', 'dvd', 1, 1, 1, ?, 't', ?)",
                 (n[0], state, finished))
    conn.commit()


def film_import(conn, rip_id, state, updated):
    conn.execute("INSERT INTO film_imports (rip_id, state, created_at, updated_at) VALUES (?, ?, 't', ?)",
                 (rip_id, state, updated))
    conn.commit()


def get(conn, wedged=()):
    return summary.run_summary(conn, NOW, wedged_ids=set(wedged))


def test_empty(conn):
    s = get(conn)
    assert (s.ripped, s.held, s.failed, s.encodes_queued, s.needs_you) == (0, 0, 0, 0, 0)


def test_ripped_counts_discs_since_local_midnight(conn):
    job(conn, "rip_title", "done", AFTER, {"role": "main", "rip_id": 1})
    job(conn, "rip_title", "done", AFTER, {"role": "extra", "rip_id": 1})  # an extra is not a disc
    job(conn, "rip_title", "done", BEFORE, {"role": "main", "rip_id": 2})  # yesterday
    job(conn, "rip_cd", "done", AFTER)
    job(conn, "rip_title", "failed", AFTER, {"role": "main"})
    assert get(conn).ripped == 2


def test_failed_counts_jobs_encodes_and_imports_today(conn):
    job(conn, "rip_title", "failed", AFTER)
    job(conn, "rip_title", "failed", BEFORE)
    encode(conn, "failed", AFTER)
    encode(conn, "failed", BEFORE)
    film_import(conn, 1, "failed", AFTER)
    film_import(conn, 2, "failed", BEFORE)
    assert get(conn).failed == 3


def test_encodes_queued_counts_all_queued(conn):
    encode(conn, "queued")
    encode(conn, "queued")
    encode(conn, "running")
    assert get(conn).encodes_queued == 2


def test_held_disc_counts_and_needs_you(conn):
    conn.execute("UPDATE drives SET media_state = 'disc', disc_type = 'dvd' WHERE id = 'd1'")
    conn.execute("INSERT INTO video_discs (fingerprint, disc_type, held, drive_id, last_seen) "
                 "VALUES ('f', 'dvd', ?, 'd1', 't')", (json.dumps(["looks like TV"]),))
    conn.commit()
    s = get(conn)
    assert (s.held, s.needs_you) == (1, 1)
    conn.execute("INSERT INTO jobs (drive_id, kind, state, created_at) VALUES ('d1', 'rip_title', 'running', 't')")
    conn.commit()
    assert get(conn).held == 0


def test_needs_you_adds_films_failed_imports_and_stuck_drives(conn):
    film_import(conn, 1, "needs_identify", AFTER)
    film_import(conn, 2, "needs_replace_ok", BEFORE)
    film_import(conn, 3, "failed", BEFORE)  # old, but still needs the owner
    film_import(conn, 4, "imported", AFTER)
    assert get(conn).needs_you == 3
    assert get(conn, wedged={"d1"}).needs_you == 4
    assert get(conn, wedged={"gone"}).needs_you == 3


def test_text(conn):
    encode(conn, "queued")
    assert get(conn).text == "Today: 0 ripped · 0 held · 0 failed · 1 encode queued"
    encode(conn, "queued")
    assert get(conn).text.endswith("2 encodes queued")


def test_dashboard_and_films_pages_carry_summary_and_badge_script(logged_in_client):
    for path in ("/", "/films"):
        html = logged_in_client.get(path).text
        assert 'id="run-summary"' in html
        assert 'sse-swap="summary"' in html
        assert 'data-needs-count="0"' in html
        assert "/static/title-badge.js" in html
    assert "Today: 0 ripped" in logged_in_client.get("/").text


def test_burst_sends_summary_event(config):
    from disc_ripper.web import dashboard_routes

    c = db.connect(config.db_path)
    db.migrate(c)
    try:
        burst = dashboard_routes._burst_sync(c, config)
    finally:
        c.close()
    assert 'data-needs-count="0"' in burst["summary_html"]


def test_local_midnight_on_a_clock_change_day():
    # 29 March 2026: clocks go forward at 02:00, so midnight is still CET (UTC+1), now is CEST.
    now = datetime(2026, 3, 29, 15, 0, tzinfo=LOCAL)
    assert summary.local_midnight_utc(now) == "2026-03-28T23:00:00+00:00"
    # 25 October 2026: clocks go back; midnight is CEST (UTC+2).
    assert summary.local_midnight_utc(datetime(2026, 10, 25, 15, 0, tzinfo=LOCAL)) == "2026-10-24T22:00:00+00:00"


def test_local_midnight_of_a_system_zone_time_is_midnight_locally():
    got = datetime.fromisoformat(summary.local_midnight_utc(datetime.now().astimezone())).astimezone()
    assert (got.hour, got.minute) == (0, 0)


def _svc(config, monkeypatch, seconds=0.05):
    from disc_ripper import services

    db.migrate(db.connect(config.db_path))
    svc = services.Services(config)
    monkeypatch.setattr(services, "SUMMARY_MIN_SECONDS", seconds)
    return svc


def test_summary_is_not_republished_when_unchanged(config, monkeypatch):
    svc = _svc(config, monkeypatch)

    async def main():
        with svc.broker.subscribe() as sub:
            await svc.summary_changed()
            await svc.summary_changed()
            assert sub.queue.qsize() == 1

    asyncio.run(main())


def test_summary_soon_is_throttled_and_the_last_change_is_kept(config, monkeypatch):
    svc = _svc(config, monkeypatch)
    c = db.connect(config.db_path)

    async def main():
        with svc.broker.subscribe() as sub:
            await svc.summary_soon()  # first: at once
            assert sub.queue.qsize() == 1
            c.execute("INSERT INTO film_imports (rip_id, state, created_at, updated_at) "
                      "VALUES (1, 'needs_identify', 't', 't')")
            c.commit()
            await svc.summary_soon()  # inside the window: nothing yet...
            await svc.summary_soon()
            assert sub.queue.qsize() == 1
            await asyncio.sleep(0.3)  # ...then one trailing refresh with the final state
            assert sub.queue.qsize() == 2
            await sub.queue.get()
            _name, html = await sub.queue.get()
            assert 'data-needs-count="1"' in html

    asyncio.run(main())


def test_a_failed_import_waiting_for_its_automatic_retry_is_not_news_yet(conn):
    film_import(conn, 1, "failed", AFTER)
    conn.execute("UPDATE film_imports SET auto_retried = 1, retry_due_at = '2026-05-10T13:05:00+00:00'")
    conn.commit()
    assert get(conn).needs_you == 0  # NOW is 13:00 UTC: the retry is still to come
    conn.execute("UPDATE film_imports SET retry_due_at = '2026-05-10T12:55:00+00:00'")
    conn.commit()
    assert get(conn).needs_you == 1  # overdue (e.g. its folder is gone): the owner has to look
