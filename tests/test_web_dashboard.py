import asyncio
import errno
import json

import pytest

from disc_ripper import db, drives, jobs, services
from disc_ripper.web import dashboard_routes

SERIAL = b"\x05\x80\x00\x01A"
KEY = services.drive_key("serial:A")


@pytest.fixture
def dash(logged_in_client, config, add_sg):
    add_sg(config.sysfs_root, 1, sr=0, vpd_serial=SERIAL)
    assert logged_in_client.post("/drives/rescan").status_code == 200
    conn = db.connect(config.db_path)
    yield logged_in_client, conn
    conn.close()


class FakeDrive:
    def __init__(self, error=None):
        self.error = error
        self.ejected = 0

    def eject(self):
        if self.error:
            raise self.error
        self.ejected += 1

    def close_tray(self):
        pass


def test_root_is_dashboard(dash):
    client, _ = dash
    r = client.get("/")
    assert r.status_code == 200
    assert 'sse-connect="/events"' in r.text
    assert f'id="drive-{KEY}"' in r.text
    assert f'sse-swap="drive-{KEY}"' in r.text
    assert 'sse-swap="guard"' in r.text
    assert "/static/htmx-ext-sse.js" in r.text
    assert "No schedule could be read" in r.text


def test_dashboard_shows_media(dash):
    client, conn = dash
    drives.set_media(conn, "serial:A", "disc", "bluray", "THE_MATRIX", "t")
    r = client.get("/")
    assert "Disc in" in r.text and "Blu-ray" in r.text and "THE_MATRIX" in r.text


def test_dashboard_escapes_label(dash):
    client, conn = dash
    drives.set_media(conn, "serial:A", "disc", "data", "<script>x</script>", "t")
    r = client.get("/")
    assert "&lt;script&gt;x" in r.text
    assert "<script>x" not in r.text


def test_disabled_drive_not_on_dashboard(dash):
    client, conn = dash
    drives.update_drive(conn, "serial:A", label="", enabled=False)
    assert f'id="drive-{KEY}"' not in client.get("/").text


def test_queue_test_job(dash):
    client, conn = dash
    r = client.post("/jobs/test", data={"drive_id": "serial:A", "minutes": "20", "size_gb": "0"})
    assert r.status_code == 200
    assert "Queued" in r.text
    assert "<html" not in r.text
    [row] = conn.execute("SELECT * FROM jobs").fetchall()
    assert json.loads(row["params"]) == {"duration_s": 1200, "size_gb": 0.0}
    assert (row["kind"], row["needs_bytes"], row["uses_drive"]) == ("test", 0, 0)


def test_queue_test_job_size(dash):
    client, conn = dash
    client.post("/jobs/test", data={"drive_id": "serial:A", "minutes": "5", "size_gb": "12.5"})
    assert conn.execute("SELECT needs_bytes FROM jobs").fetchone()[0] == 12_500_000_000


@pytest.mark.parametrize(
    "minutes,size",
    [("0", "0"), ("361", "0"), ("x", "0"), ("20", "-1"), ("20", "501"), ("20", "nan")],
)
def test_queue_test_job_validation(dash, minutes, size):
    client, conn = dash
    r = client.post("/jobs/test", data={"drive_id": "serial:A", "minutes": minutes, "size_gb": size})
    assert r.status_code == 400
    assert 'class="error"' in r.text
    assert conn.execute("SELECT COUNT(*) FROM jobs").fetchone()[0] == 0


def test_queue_test_job_unknown_drive(dash):
    client, _ = dash
    r = client.post("/jobs/test", data={"drive_id": "serial:nope", "minutes": "5", "size_gb": "0"})
    assert r.status_code == 404


def test_cancel_and_retry_routes(dash):
    client, conn = dash
    j = jobs.enqueue(conn, "serial:A", "test", {"duration_s": 60, "size_gb": 0}, now="t")
    r = client.post(f"/jobs/{j}/cancel")
    assert r.status_code == 200
    assert jobs.get(conn, j)["state"] == "cancelled"
    assert "Retry" in r.text
    r = client.post(f"/jobs/{j}/retry")
    assert r.status_code == 200
    assert conn.execute("SELECT COUNT(*) FROM jobs WHERE state = 'queued'").fetchone()[0] == 1
    assert client.post("/jobs/9999/cancel").status_code == 404


def test_eject(dash):
    client, _ = dash
    fake = FakeDrive()
    client.app.state.services.drive_factory = lambda path: fake
    r = client.post("/dashboard/eject", data={"drive_id": "serial:A"})
    assert r.status_code == 200
    assert fake.ejected == 1


def test_eject_error_shown(dash):
    client, _ = dash
    fake = FakeDrive(OSError(errno.EBUSY, "Device or resource busy"))
    client.app.state.services.drive_factory = lambda path: fake
    r = client.post("/dashboard/eject", data={"drive_id": "serial:A"})
    assert "Eject failed: Device or resource busy" in r.text


def test_busy_endpoint_unset_secret(client):
    r = client.get("/api/busy", headers={"X-Shutdown-Secret": "anything"})
    assert r.status_code == 503
    assert r.json() == {"error": "BUSY_SECRET not set"}


def test_busy_endpoint_auth(config):
    from dataclasses import replace

    from fastapi.testclient import TestClient

    from disc_ripper.app import create_app

    with TestClient(create_app(replace(config, busy_secret="s3cret")), follow_redirects=False) as c:
        assert c.get("/api/busy").status_code == 401
        assert c.get("/api/busy", headers={"X-Shutdown-Secret": "wrong"}).status_code == 401
        r = c.get("/api/busy", headers={"X-Shutdown-Secret": "s3cret"})
        assert r.status_code == 200  # no login cookie needed
        assert r.json()["busy"] is False
        assert r.json()["phase"] == "no_schedule"


def test_events_requires_login(client):
    r = client.get("/events")
    assert r.status_code == 303


def test_event_stream_initial_burst(dash):
    client, _ = dash
    svc = client.app.state.services

    class FakeRequest:
        async def is_disconnected(self):
            return True

    async def main():
        chunks = []
        async for chunk in dashboard_routes.event_stream(svc, FakeRequest()):
            chunks.append(chunk)
        return chunks

    chunks = asyncio.run(main())
    assert chunks[0].startswith("event: guard\n")
    assert chunks[1].startswith(f"event: drive-{KEY}\n")
    # a reconnecting browser also gets the Encoding panel and the Films list
    assert [c.split("\n")[0] for c in chunks[2:]] == ["event: encodes", "event: films", "event: summary"]
    assert "Nothing is encoding" in chunks[2]
    assert len(chunks) == 5
    assert svc.broker.subscriber_count == 0


def test_event_stream_forwards_and_pings(dash, monkeypatch):
    client, _ = dash
    svc = client.app.state.services
    monkeypatch.setattr(dashboard_routes, "KEEPALIVE_SECONDS", 0.05)

    class FakeRequest:
        calls = 0

        async def is_disconnected(self):
            self.calls += 1
            return self.calls > 4

    async def main():
        chunks = []
        stream = dashboard_routes.event_stream(svc, FakeRequest())
        async for chunk in stream:
            chunks.append(chunk)
            if len(chunks) == 2:
                svc.broker.publish("guard", "<p>new</p>")
        return chunks

    chunks = asyncio.run(main())
    assert "event: guard\ndata: <p>new</p>\n\n" in chunks
    assert ": ping\n\n" in chunks


def test_live_card_does_not_contain_the_form(dash):
    # The card is replaced every second while a job runs; a form inside it would reset as you type.
    client, conn = dash
    row = conn.execute("SELECT * FROM drives WHERE id = 'serial:A'").fetchone()
    from datetime import datetime

    html = dashboard_routes.render_drive_card(conn, row, datetime.now().astimezone(), config=client.app.state.config)
    assert 'name="minutes"' not in html
    from disc_ripper import settings

    settings.save(conn, {"show_test_jobs": True})
    page = client.get("/").text
    assert page.count('name="minutes"') == 1
    form_at = page.index('name="minutes"')
    wrapper_end = page.index("</div>", page.index(f'sse-swap="drive-{KEY}"'))
    assert form_at > wrapper_end


from disc_ripper import cd_rips  # noqa: E402
from disc_ripper.cdtoc import Toc, musicbrainz_disc_id  # noqa: E402

CD_TOC = Toc(first=1, last=3, offsets=(0, 15750, 31500), leadout=47250, data_tracks=frozenset())


class TocDrive:
    def read_toc(self):
        return CD_TOC


def _audio_disc(client, conn):
    drives.set_media(conn, "serial:A", "disc", "audio", "", "t")
    client.app.state.services.drive_factory = lambda path: TocDrive()


def test_audio_disc_shows_rip_button(dash):
    client, conn = dash
    _audio_disc(client, conn)
    html = client.get("/").text
    assert 'hx-post="/dashboard/rip"' in html
    assert "Audio CD" in html


def test_rip_route_queues_job(dash):
    client, conn = dash
    _audio_disc(client, conn)
    r = client.post("/dashboard/rip", data={"drive_id": "serial:A"})
    assert r.status_code == 200
    [job] = conn.execute("SELECT * FROM jobs WHERE kind = 'rip_cd'").fetchall()
    assert json.loads(job["params"])["disc_id"] == musicbrainz_disc_id(CD_TOC)
    assert "Queued" in r.text
    assert "3 tracks" in r.text


def test_rip_route_refuses_non_audio(dash):
    client, conn = dash
    drives.set_media(conn, "serial:A", "disc", "dvd", "MOVIE", "t")
    client.app.state.services.drive_factory = lambda path: TocDrive()
    r = client.post("/dashboard/rip", data={"drive_id": "serial:A"})
    assert r.status_code == 400
    assert "Only audio CDs can be ripped" in r.text
    assert conn.execute("SELECT COUNT(*) FROM jobs").fetchone()[0] == 0


def test_rip_again_route(dash):
    client, conn = dash
    _audio_disc(client, conn)
    disc_id = musicbrainz_disc_id(CD_TOC)
    old = jobs.enqueue(conn, "serial:A", "rip_cd", {"disc_id": disc_id}, uses_drive=True, now="t")
    cd_rips.ensure(conn, old, disc_id, "t")
    jobs.start(conn, old, "t")
    jobs.finish(conn, old, "done", "t")
    cd_rips.update(conn, old, state="filed", summary="Nirvana — Nevermind (1991)")
    cd_rips.remember_disc(conn, disc_id, CD_TOC.to_json(), 3, "serial:A", "t")

    r = client.post("/dashboard/rip", data={"drive_id": "serial:A"})
    assert "Already ripped" in r.text and "Nirvana — Nevermind (1991)" in r.text
    assert 'name="again"' in r.text
    assert conn.execute("SELECT COUNT(*) FROM jobs").fetchone()[0] == 1

    r = client.post("/dashboard/rip", data={"drive_id": "serial:A", "again": "1"})
    assert conn.execute("SELECT COUNT(*) FROM jobs WHERE state = 'queued'").fetchone()[0] == 1


def test_card_links_recent_rip_to_music_page(dash):
    client, conn = dash
    j = jobs.enqueue(conn, "serial:A", "rip_cd", {"disc_id": "x"}, uses_drive=True, now="t")
    cd_rips.ensure(conn, j, "x", "t")
    jobs.start(conn, j, "t")
    jobs.finish(conn, j, "done", "t")
    cd_rips.update(conn, j, state="needs_look", summary="Unknown album · 9 tracks")
    html = client.get("/").text
    assert f'href="/music/{j}"' in html
    assert "needs a look" in html


def test_rip_again_never_queues_twice(dash):
    client, conn = dash
    _audio_disc(client, conn)
    for _ in range(3):
        client.post("/dashboard/rip", data={"drive_id": "serial:A", "again": "1"})
    assert conn.execute("SELECT COUNT(*) FROM jobs WHERE kind = 'rip_cd'").fetchone()[0] == 1


def test_rip_buttons_disable_themselves(dash):
    client, conn = dash
    _audio_disc(client, conn)
    html = client.get("/").text
    rip_button = html[html.index('hx-post="/dashboard/rip"') - 200: html.index('hx-post="/dashboard/rip"') + 300]
    assert 'hx-disabled-elt="this"' in rip_button


def test_old_disc_not_shown_after_tray_empties(dash):
    client, conn = dash
    old_toc = Toc(first=1, last=5, offsets=(0, 1, 2, 3, 4), leadout=99999, data_tracks=frozenset())
    old = musicbrainz_disc_id(old_toc)
    j = jobs.enqueue(conn, "serial:A", "rip_cd", {"disc_id": old}, uses_drive=True, now="t")
    cd_rips.ensure(conn, j, old, "t")
    jobs.start(conn, j, "t")
    jobs.finish(conn, j, "done", "t")
    cd_rips.update(conn, j, state="filed", summary="Old Album")
    cd_rips.remember_disc(conn, old, old_toc.to_json(), 5, "serial:A", "t")
    drives.set_media(conn, "serial:A", "empty", None, "", "t1")
    drives.set_media(conn, "serial:A", "disc", "audio", "", "t2")  # a new disc, no insert event yet
    html = client.get("/").text
    assert "Already ripped" not in html
    assert 'hx-post="/dashboard/rip"' in html


@pytest.mark.parametrize(
    "state,text,css",
    [
        ("tray_open", "Tray open", "tray-open"),
        ("empty", "Tray closed", "tray-closed"),
        ("not_ready", "Tray closed", "tray-closed"),
        ("disc", "Tray closed", "tray-closed"),
        ("unknown", "Tray unknown", "tray-unknown"),
    ],
)
def test_tray_indicator(dash, state, text, css):
    client, conn = dash
    drives.set_media(conn, "serial:A", state, "audio" if state == "disc" else None, "", "t")
    html = client.get("/").text
    head = html[html.index('class="card-head"'):html.index("</div>", html.index('class="card-head"'))]
    assert f'class="tray {css}"' in head
    assert text in head


# -- video disc card -----------------------------------------------------------

def _title(n, seconds, size=int(38.2e9), chapters=28, source=None):
    return {"number": n, "seconds": seconds, "size": size, "chapters": chapters,
            "source": source or f"0080{n}.mpls", "output_name": f"t{n:02d}.mkv", "segments": "1", "name": ""}


def _video_disc(conn, titles, held=(), label="SOME_FILM", fp="fp1", disc_type="bluray"):
    from disc_ripper import video_rips

    drives.set_media(conn, "serial:A", "disc", disc_type, label, "t")
    video_rips.save_scan(conn, fp, disc_type, label, {"label": label, "titles": titles}, 120, list(held),
                         "serial:A", "t")
    return fp


DECOY = [_title(0, 8164), _title(1, 8162), _title(4, 750, size=int(2.1e9), chapters=1, source="00020.mpls")]
EPISODES = [_title(n, 2700, size=int(4e9), chapters=8, source=f"0000{n}.mpls") for n in range(4)]


def _page(client):
    return client.get("/").text


def _rip_params(conn):
    return [json.loads(x["params"]) for x in conn.execute("SELECT params FROM jobs WHERE kind='rip_title' ORDER BY id")]


def test_held_card_lists_titles(dash):
    client, conn = dash
    _video_disc(conn, DECOY, held=["two titles of about the same length (decoy playlists?)"])
    text = _page(client)
    assert text.count("2:16:04") == 1 and "2:16:02" in text and "0:12:30" in text
    assert "38.2 GB" in text and "2.1 GB" in text
    assert "Held: two titles of about the same length" in text
    assert 'hx-post="/dashboard/video/rip"' in text and ">Rip<" in text
    assert 'name="main"' in text


def test_rip_button_queues_main_and_extras(dash):
    client, conn = dash
    _video_disc(conn, DECOY, held=["x"])
    r = client.post("/dashboard/video/rip", data={"drive_id": "serial:A", "main": "0", "extras": ["4"]})
    assert r.status_code == 200 and "<html" not in r.text
    assert [(p["title"], p["role"]) for p in _rip_params(conn)] == [(0, "main"), (4, "extra")]


def test_rip_refused_shows_error(dash):
    client, conn = dash
    _video_disc(conn, DECOY, held=["x"])
    r = client.post("/dashboard/video/rip", data={"drive_id": "serial:A", "main": "9"})
    assert "start the rip" in r.text and "scan again by re-inserting" in r.text
    r = client.post("/dashboard/video/rip", data={"drive_id": "serial:A", "main": "0", "extras": ["0"]})
    assert "can&#39;t also be an extra" in r.text and "re-inserting" not in r.text
    client.post("/dashboard/video/rip", data={"drive_id": "serial:A", "main": "0"})
    r = client.post("/dashboard/video/rip", data={"drive_id": "serial:A", "main": "0"})
    assert "already queued or ripping" in r.text and "re-inserting" not in r.text


def test_rip_with_nothing_ticked_says_so(dash):
    client, conn = dash
    _video_disc(conn, EPISODES, held=["looks like a TV disc"], disc_type="dvd")
    r = client.post("/dashboard/video/rip", data={"drive_id": "serial:A", "main": ""})
    assert "Tick at least one title" in r.text and "re-inserting" not in r.text
    r = client.post("/dashboard/video/rip", data={"drive_id": "nope", "main": "0"})
    assert r.status_code == 404


def test_tv_card_has_no_main_column_until_as_film(dash):
    client, conn = dash
    _video_disc(conn, EPISODES, held=["looks like a TV disc"], disc_type="dvd")
    text = _page(client)
    assert 'name="main"' not in text and "Treat as a film" in text
    client.post("/dashboard/video/rip", data={"drive_id": "serial:A", "main": "", "extras": ["0", "1"]})
    assert [(p["title"], p["role"]) for p in _rip_params(conn)] == [(0, "title"), (1, "title")]
    conn.execute("DELETE FROM jobs")
    conn.commit()
    r = client.post("/dashboard/video/as-film", data={"drive_id": "serial:A", "value": "1"})
    assert 'name="main"' in r.text and "Treat as TV" in r.text
    r = client.post("/dashboard/video/as-film", data={"drive_id": "serial:A", "value": "0"})
    assert 'name="main"' not in r.text


def test_tick_extra_mid_rip_queues_job(dash):
    client, conn = dash
    _video_disc(conn, DECOY, held=["x"])
    client.post("/dashboard/video/rip", data={"drive_id": "serial:A", "main": "0"})
    conn.execute("UPDATE jobs SET state = 'running'")
    conn.commit()
    text = _page(client)
    assert 'hx-trigger="change"' in text and 'hx-post="/dashboard/video/extra"' in text
    rip_id = conn.execute("SELECT rip_id FROM video_rips").fetchone()[0]
    r = client.post("/dashboard/video/extra", data={"drive_id": "serial:A", "rip_id": rip_id, "title": "4"})
    assert r.status_code == 200 and "(queued)" in r.text
    assert conn.execute("SELECT COUNT(*) FROM jobs WHERE kind='rip_title'").fetchone()[0] == 2
    r = client.post("/dashboard/video/extra", data={"drive_id": "serial:A", "rip_id": rip_id, "title": "4"})
    assert "already queued or ripped" in r.text


def test_hold_button_while_scanning(dash):
    client, conn = dash
    drives.set_media(conn, "serial:A", "disc", "dvd", "X", "t")
    job = jobs.enqueue(conn, "serial:A", "scan_video", {"sr_name": "sr0"}, uses_drive=True, now="t")
    conn.execute("UPDATE jobs SET state = 'running' WHERE id = ?", (job,))
    conn.commit()
    assert 'hx-post="/dashboard/video/hold"' in _page(client)
    r = client.post("/dashboard/video/hold", data={"drive_id": "serial:A"})
    assert r.status_code == 200
    assert conn.execute("SELECT video_hold FROM drives").fetchone()[0] == 1


def test_move_again_button(dash):
    client, conn = dash
    fp = _video_disc(conn, DECOY)
    job = jobs.enqueue(conn, "serial:A", "rip_title", {"rip_id": 0, "fingerprint": fp, "title": 0, "role": "main"},
                       uses_drive=True, now="t")
    conn.execute("UPDATE jobs SET state = 'done' WHERE id = ?", (job,))
    conn.execute("INSERT INTO video_rips (rip_id, fingerprint, state, main_title, message, created_at, updated_at) "
                 "VALUES (?, ?, 'move_failed', 0, 'Could not move: disk full', 't', 't')", (job, fp))
    conn.commit()
    text = _page(client)
    assert "Could not move: disk full" in text and 'hx-post="/dashboard/video/move"' in text
    r = client.post("/dashboard/video/move", data={"drive_id": "serial:A", "rip_id": job})
    assert r.status_code == 200 and "<html" not in r.text


def test_ripped_disc_offers_rip_again_and_done_line(dash, config):
    client, conn = dash
    fp = _video_disc(conn, DECOY, held=["already ripped (downloads/7/)"])
    job = jobs.enqueue(conn, "serial:A", "rip_title",
                       {"rip_id": 7, "fingerprint": fp, "title": 0, "role": "main"}, uses_drive=True, now="t")
    conn.execute("UPDATE jobs SET state = 'done', id = 7 WHERE id = ?", (job,))
    conn.execute("INSERT INTO video_rips (rip_id, fingerprint, state, main_title, files, created_at, updated_at) "
                 "VALUES (7, ?, 'ripped', 0, ?, 't', 't')",
                 (fp, json.dumps({"0": {"path": "/downloads/7/SOME_FILM_t00.mkv", "role": "main"}})))
    conn.commit()
    (config.downloads_dir / "7").mkdir()
    (config.downloads_dir / "7" / "title_t00.mkv").write_bytes(b"x")
    text = " ".join(_page(client).split())
    assert "Already ripped (downloads/7/)" in text and "Rip again" in text
    assert "done → downloads/7/SOME_FILM_t00.mkv (2:16:04, 38.2 GB)" in text


def test_card_escapes_disc_text(dash):
    client, conn = dash
    _video_disc(conn, DECOY, held=["<b>x</b>"], label="<script>x</script>")
    text = _page(client)
    assert "&lt;script&gt;x" in text and "<script>x" not in text and "<b>x</b>" not in text


def test_makemkv_key_never_rendered(logged_in_client, config):
    from disc_ripper import settings

    conn = db.connect(config.db_path)
    settings.save(conn, {"makemkv_key": "T-SECRETKEY123"})
    assert settings.get(conn, "makemkv_key") == "T-SECRETKEY123"
    conn.close()
    r = logged_in_client.get("/settings")
    assert r.status_code == 200 and "T-SECRETKEY123" not in r.text


def _move_failed_rip(conn, config, fp, work_file=True):
    job = jobs.enqueue(conn, "serial:A", "rip_title", {"rip_id": 0, "fingerprint": fp, "title": 0, "role": "main"},
                       uses_drive=True, now="t")
    conn.execute("UPDATE jobs SET state = 'done', params = json_set(params, '$.rip_id', id) WHERE id = ?", (job,))
    conn.execute("INSERT INTO video_rips (rip_id, fingerprint, state, main_title, message, created_at, updated_at) "
                 "VALUES (?, ?, 'move_failed', 0, 'Couldn''t move to downloads: disk full', 't', 't')", (job, fp))
    conn.commit()
    if work_file:
        (config.work_dir / str(job)).mkdir()
        (config.work_dir / str(job) / "SOME_FILM_t00.mkv").write_text("film")
    return job


def test_move_failed_shown_after_the_disc_ejects(dash, config):
    client, conn = dash
    fp = _video_disc(conn, DECOY)
    job = _move_failed_rip(conn, config, fp)
    drives.set_media(conn, "serial:A", "empty", None, "", "t2")  # the disc ejected
    text = " ".join(_page(client).split())
    assert text.count("Couldn&#39;t move to downloads: disk full") >= 2  # the card and the recent line
    assert "done → Couldn&#39;t move to downloads: disk full" in text
    assert 'hx-post="/dashboard/video/move"' in text
    r = client.post("/dashboard/video/move", data={"drive_id": "serial:A", "rip_id": job})
    assert r.status_code == 200 and "Move again" not in r.text
    assert (config.downloads_dir / str(job) / "SOME_FILM_t00.mkv").read_text() == "film"
    assert conn.execute("SELECT state FROM video_rips").fetchone()[0] == "ripped"


def test_move_again_with_nothing_left_says_so_and_settles(dash, config):
    client, conn = dash
    fp = _video_disc(conn, DECOY)
    job = _move_failed_rip(conn, config, fp, work_file=False)  # the owner deleted the work file
    r = client.post("/dashboard/video/move", data={"drive_id": "serial:A", "rip_id": job})
    assert "Nothing left to move" in r.text
    assert conn.execute("SELECT state FROM video_rips").fetchone()[0] == "failed"
    assert 'hx-post="/dashboard/video/move"' not in r.text


def test_eject_cancels_queued_disc_jobs_first(dash):
    client, conn = dash
    fake = FakeDrive()
    client.app.state.services.drive_factory = lambda path: fake
    fp = _video_disc(conn, DECOY)
    queued = [jobs.enqueue(conn, "serial:A", kind, {"rip_id": 1, "fingerprint": fp, "title": n},
                           uses_drive=True, now="t") for kind, n in (("rip_title", 0), ("rip_title", 4), ("scan_video", 0))]
    test_job = jobs.enqueue(conn, "serial:A", "test", {"duration_s": 60}, now="t")
    r = client.post("/dashboard/eject", data={"drive_id": "serial:A"})
    assert r.status_code == 200 and fake.ejected == 1
    assert [jobs.get(conn, j)["state"] for j in queued] == ["cancelled"] * 3
    assert jobs.get(conn, test_job)["state"] == "queued"  # not the disc's


@pytest.mark.parametrize("state", ["queued", "waiting_space"])
def test_hold_offered_for_a_main_rip_not_started(dash, state):
    client, conn = dash
    _video_disc(conn, DECOY, held=["x"])
    client.post("/dashboard/video/rip", data={"drive_id": "serial:A", "main": "0", "extras": ["4"]})
    main, extra = [r[0] for r in conn.execute("SELECT id FROM jobs WHERE kind = 'rip_title' ORDER BY id")]
    conn.execute("UPDATE jobs SET state = ? WHERE id = ?", (state, main))
    conn.commit()
    text = _page(client)
    assert text.count('hx-post="/dashboard/video/hold"') == 1  # on the main title only
    r = client.post("/dashboard/video/hold", data={"drive_id": "serial:A"})
    assert r.status_code == 200
    # Back to held: the main rip and its extras are gone, and the title table is back.
    assert conn.execute("SELECT COUNT(*) FROM jobs WHERE kind = 'rip_title'").fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM video_rips").fetchone()[0] == 0
    assert 'name="main"' in r.text and "Held" in r.text


def test_no_hold_for_a_running_main_rip(dash):
    client, conn = dash
    _video_disc(conn, DECOY, held=["x"])
    client.post("/dashboard/video/rip", data={"drive_id": "serial:A", "main": "0"})
    conn.execute("UPDATE jobs SET state = 'running'")
    conn.commit()
    assert 'hx-post="/dashboard/video/hold"' not in _page(client)


def test_job_log_page_shows_the_log_and_kept_tool_logs(dash, config):
    client, conn = dash
    j = jobs.enqueue(conn, "serial:A", "test", {"duration_s": 60, "size_gb": 0}, now="t")
    logs = config.config_dir / "logs"
    logs.mkdir(parents=True, exist_ok=True)
    (logs / f"job-{j}.log").write_text("2026-11-21 11:33:33 job started\n", encoding="utf-8")
    (logs / f"job-{j}-cyanrip.log").write_text("Tracks ripped accurately: 13/13\n", encoding="utf-8")
    r = client.get(f"/jobs/{j}/log")
    assert r.status_code == 200 and r.headers["content-type"].startswith("text/plain")
    assert "job started" in r.text
    assert f"job-{j}-cyanrip.log" in r.text and "Tracks ripped accurately: 13/13" in r.text
    missing = client.get("/jobs/9999/log")
    assert missing.status_code == 404 and missing.text == "No log was kept for this job."


def test_job_log_needs_login(client):
    r = client.get("/jobs/1/log", follow_redirects=False)
    assert r.status_code in (302, 303, 401)


def test_failed_job_is_explained_on_the_card(dash, config):
    client, conn = dash
    j = jobs.enqueue(conn, "serial:A", "rip_title", {"rip_id": 1}, now="t")
    jobs.finish(conn, j, "failed", "t2", error="MakeMKV stopped responding: it printed nothing for 10 minutes.")
    page = client.get("/").text
    assert f"Job #{j} failed" in page
    assert "MakeMKV stopped responding" in page
    assert f'href="/jobs/{j}/log"' in page
    assert f'hx-post="/jobs/{j}/retry"' in page


def test_recent_and_running_jobs_link_their_logs(dash):
    client, conn = dash
    done = jobs.enqueue(conn, "serial:A", "test", {"duration_s": 1, "size_gb": 0}, now="t")
    jobs.finish(conn, done, "done", "t2")
    running = jobs.enqueue(conn, "serial:A", "test", {"duration_s": 600, "size_gb": 0}, now="t")
    assert jobs.start(conn, running, "t3")
    page = client.get("/").text
    assert f'href="/jobs/{done}/log"' in page
    assert f'href="/jobs/{running}/log"' in page
    assert "job-failed" not in page  # nothing failed, so no failure box


def test_drive_card_defaults_to_the_discs_type(dash):
    from disc_ripper import presets
    client, conn = dash
    _video_disc(conn, DECOY, disc_type="dvd")
    presets.set_default_choice(conn, "2", "dvd")
    presets.set_default_choice(conn, "3", "bluray")
    assert '<option value="2" selected' in _page(client)


def test_encode_choice_on_the_video_card(dash):
    client, conn = dash
    _video_disc(conn, DECOY, held=["two titles of about the same length (decoy playlists?)"])
    text = _page(client)
    assert 'hx-post="/dashboard/video/encode-choice"' in text
    assert '<option value="1" selected' in text  # the after-rip default
    assert '<option value="off"' in text and ">Off</option>" in text  # the drive card keeps Off
    r = client.post("/dashboard/video/encode-choice", data={"drive_id": "serial:A", "preset": "2"})
    assert r.status_code == 200 and '<option value="2" selected' in r.text
    assert conn.execute("SELECT encode_choice FROM drives WHERE id = 'serial:A'").fetchone()[0] == "2"
    bad = client.post("/dashboard/video/encode-choice", data={"drive_id": "serial:A", "preset": "99"})
    assert bad.status_code == 400 and "Unknown preset." in bad.text


def test_encode_choice_survives_live_card_updates(dash):
    client, conn = dash
    _video_disc(conn, DECOY, held=["x"])
    text = _page(client)
    key = services.drive_key("serial:A")
    # Kept in place across SSE re-renders, so an open dropdown isn't closed by a progress update.
    assert f'id="encode-choice-{key}" hx-preserve' in text


def test_encode_choice_needs_a_disc(dash):
    client, conn = dash
    drives.set_media(conn, "serial:A", "empty", None, "", "t")
    r = client.post("/dashboard/video/encode-choice", data={"drive_id": "serial:A", "preset": "2"})
    assert r.status_code == 400 and "No DVD or Blu-ray in the drive." in r.text
    assert conn.execute("SELECT encode_choice FROM drives WHERE id = 'serial:A'").fetchone()[0] is None


def test_hold_during_dvd_wait_cancels_it(dash):
    client, conn = dash
    services_ = client.app.state.services
    reason = ("two titles of about the same length (decoy playlists?): the longest title (#0) rips at 12:00 "
              "unless you choose or press Hold")
    _video_disc(conn, DECOY, held=[reason], disc_type="dvd")
    services_.dvd_decoy_wait = 60

    async def main():
        services_.rip_dvd_later("serial:A", conn.execute("SELECT fingerprint FROM video_discs").fetchone()[0], 0)
        task = services_._dvd_waits["serial:A"]
        assert services_.dvd_wait_pending("serial:A")
        html = await asyncio.to_thread(dashboard_routes._with_conn, type("R", (), {"app": client.app})(),
                                       dashboard_routes._card_sync, client.app.state.config, "serial:A", None,
                                       services_.dvd_wait_pending)
        assert 'hx-post="/dashboard/video/hold"' in html
        await services_.hold_video("serial:A")
        await asyncio.sleep(0)
        assert task.cancelled() and not services_.dvd_wait_pending("serial:A")

    asyncio.run(main())
    assert conn.execute("SELECT video_hold FROM drives").fetchone()[0] == 1
    held = json.loads(conn.execute("SELECT held FROM video_discs").fetchone()[0])
    assert held == ["two titles of about the same length (decoy playlists?)", "Hold pressed"]
    assert conn.execute("SELECT COUNT(*) FROM jobs WHERE kind = 'rip_title'").fetchone()[0] == 0
    assert 'hx-post="/dashboard/video/hold"' not in _page(client)


def test_retry_button_disables_itself(dash):
    client, conn = dash
    j = jobs.enqueue(conn, "serial:A", "rip_title", {"rip_id": 1}, now="t")
    jobs.finish(conn, j, "failed", "t2", error="boom")
    assert f'hx-post="/jobs/{j}/retry" hx-target="#drive-{KEY}" hx-disabled-elt="this"' in _page(client)


def test_wedged_drive_card_says_so_and_on_remove_clears_it(dash):
    client, conn = dash
    from datetime import datetime

    svc = client.app.state.services
    row = conn.execute("SELECT * FROM drives WHERE id = 'serial:A'").fetchone()
    now = datetime.now().astimezone()
    svc.runner._wedged.add("serial:A")
    html = dashboard_routes.render_drive_card(conn, row, now, config=client.app.state.config,
                                              drive_wedged=svc.runner.is_wedged)
    assert "The drive is stuck. Restart the container (ejecting the disc may also clear it)." in html
    assert "The drive is stuck" in client.get("/").text
    asyncio.run(svc.on_remove("serial:A"))
    assert not svc.runner.is_wedged("serial:A")
    assert "The drive is stuck" not in client.get("/").text


def test_test_job_controls_hidden_unless_enabled(dash):
    from disc_ripper import settings

    client, conn = dash
    text = _page(client)
    assert 'class="test-job"' not in text and "test job would finish" not in text
    settings.save(conn, {"show_test_jobs": True})
    assert 'class="test-job"' in _page(client)


def test_dashboard_swaps_keep_open_menus(dash):
    client, _ = dash
    text = _page(client)
    js = client.get("/static/hold-open.js")
    assert js.status_code == 200 and "sseBeforeMessage" in js.text and "details[open]" in js.text
    assert 'src="/static/hold-open.js"' in text


# -- B1: job lines name the disc or film ---------------------------------------

def _card(client, conn):
    from datetime import datetime

    row = conn.execute("SELECT * FROM drives WHERE id = 'serial:A'").fetchone()
    return dashboard_routes.render_drive_card(conn, row, datetime.now().astimezone(), config=client.app.state.config)


def _video_job(conn, kind, params, state):
    from disc_ripper import jobs, video_rips

    video_rips.save_scan(conn, "fp1", "dvd", "THE_MATRIX", json.dumps({"titles": []}), 120, [], "serial:A", "t")
    job = jobs.enqueue(conn, "serial:A", kind, {"fingerprint": "fp1", **params}, uses_drive=True, now="t")
    with conn:
        conn.execute("UPDATE jobs SET state = ? WHERE id = ?", (state, job))
    return job


def test_running_rip_title_shows_label_and_role_not_job_number(dash):
    client, conn = dash
    _video_job(conn, "rip_title", {"rip_id": 7, "title": 3, "role": "extra"}, "running")
    html = _card(client, conn)
    assert "THE_MATRIX" in html and "extra 3" in html
    assert "rip_title job #" not in html


def test_running_main_title_prefers_the_film_name(dash):
    client, conn = dash
    from disc_ripper import film_imports

    job = _video_job(conn, "rip_title", {"rip_id": 7, "title": 0, "role": "main"}, "running")
    with conn:
        conn.execute("UPDATE jobs SET params = json_set(params, '$.rip_id', ?) WHERE id = ?", (job, job))
        conn.execute("INSERT INTO video_rips (rip_id, fingerprint, state, created_at, updated_at) "
                     "VALUES (?, 'fp1', 'ripping', 't', 't')", (job,))
    film_imports.ensure(conn, job, "t")
    film_imports.update(conn, job, "t", title="The Matrix", year=1999)
    html = _card(client, conn)
    assert "The Matrix (1999)" in html and "main title" in html


def test_queued_scan_and_cd_lines_are_named(dash):
    client, conn = dash
    from disc_ripper import jobs

    _video_job(conn, "scan_video", {"label": "THE_MATRIX"}, "queued")
    cd = jobs.enqueue(conn, "serial:A", "rip_cd", {"disc_id": "d"}, uses_drive=True, now="t")
    with conn:
        conn.execute("UPDATE jobs SET state = 'running' WHERE id = ?", (cd,))
    html = _card(client, conn)
    assert "THE_MATRIX" in html and "Audio CD" in html
    assert "scan_video job #" not in html and "rip_cd job #" not in html


def test_recent_rows_show_the_name(dash):
    client, conn = dash
    _video_job(conn, "rip_title", {"rip_id": 7, "title": 0, "role": "main"}, "done")
    html = _card(client, conn)
    assert "THE_MATRIX" in html.split("Recent:")[1]


def test_queued_main_title_says_main_title_once(dash):
    client, conn = dash
    _video_job(conn, "rip_title", {"rip_id": 7, "title": 0, "role": "main"}, "queued")
    assert _card(client, conn).count("(main title)") == 1


def test_job_names_roles(dash):
    _, conn = dash
    rows = []
    for params in ({"role": "title", "title": 2}, {"role": "extra", "title": 4}, {"role": "extra"}):
        job = _video_job(conn, "rip_title", {"rip_id": 7, **params}, "queued")
        rows.append(conn.execute("SELECT * FROM jobs WHERE id = ?", (job,)).fetchone())
    names = dashboard_routes.job_names(conn, rows)
    assert [names[r["id"]] for r in rows] == ["THE_MATRIX (title 2)", "THE_MATRIX (extra 4)", "THE_MATRIX"]
    assert not any("None" in n for n in names.values())


def test_finished_cd_recent_row_does_not_repeat_the_album(dash):
    client, conn = dash
    from disc_ripper import cd_rips, jobs

    cd = jobs.enqueue(conn, "serial:A", "rip_cd", {"disc_id": "d"}, uses_drive=True, now="t")
    cd_rips.ensure(conn, cd, "d", "t")
    cd_rips.update(conn, cd, state="filed", summary="Abbey Road")
    with conn:
        conn.execute("UPDATE jobs SET state = 'done' WHERE id = ?", (cd,))
    recent = _card(client, conn).split("Recent:")[1]
    assert recent.count("Abbey Road") == 1
