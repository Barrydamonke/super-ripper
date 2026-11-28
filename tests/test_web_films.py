import json
from pathlib import Path

import pytest

from disc_ripper import db, encodes, jobs, presets, video_rips

FP = "fp1"
CONFIRM = "Delete the raw rip? It can't be undone; the disc is the backup."


@pytest.fixture
def films(logged_in_client, config, add_sg):
    add_sg(config.sysfs_root, 1, sr=0, vpd_serial=b"\x05\x80\x00\x01A")
    logged_in_client.post("/drives/rescan")
    conn = db.connect(config.db_path)
    yield logged_in_client, conn, config
    conn.close()


def make_rip(conn, config, *, label="THE_LEGO_MOVIE", disc_type="bluray", names=("film_t01.mkv",), fp=FP):
    scan = {"titles": [{"number": n, "seconds": 6035, "audio": 2} for n in range(len(names))]}
    video_rips.save_scan(conn, fp, disc_type, label, json.dumps(scan), 120, [], "serial:A", "2026-11-21T10:00:00+00:00")
    job = jobs.enqueue(conn, "serial:A", "rip_title", {"rip_id": None, "title": 0}, uses_drive=True, now="t")
    with conn:
        conn.execute("INSERT INTO video_rips (rip_id, fingerprint, state, created_at, updated_at) "
                     "VALUES (?, ?, 'ripped', '2026-11-21T10:00:00+00:00', 't')", (job, fp))
        conn.execute("UPDATE jobs SET params = ? WHERE id = ?", (json.dumps({"rip_id": job, "title": 0}), job))
    for n, name in enumerate(names):
        path = config.downloads_dir / str(job) / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"x" * 1000)
        video_rips.record_file(conn, job, n, path, "main" if n == 0 else "extra", "t")
    return job


def queue(conn, rip, title=0, preset=1, state="queued", error=None, output=None):
    path = json.loads(conn.execute("SELECT files FROM video_rips WHERE rip_id = ?", (rip,)).fetchone()[0])[str(title)]["path"]
    eid = encodes.create(conn, rip_id=rip, title=title, role="main", source=Path(path), disc_type="bluray",
                         source_seconds=6035.0, source_bytes=1000, source_audio=2, preset_id=preset,
                         preset_name=presets.SEEDS[preset][0], now="t")
    if state != "queued":
        encodes.start(conn, eid, "t")
        if state != "running":
            encodes.finish(conn, eid, state, "2026-11-21T10:00:00+00:00", error=error, output=output,
                           output_bytes=500 if output else None)
    return eid


def test_films_page_lists_rips_files_and_encodes(films):
    client, conn, config = films
    rip = make_rip(conn, config, names=("film_t01.mkv", "extras_t02.mkv"))
    queue(conn, rip, 0)
    r = client.get("/films")
    assert r.status_code == 200
    assert 'sse-swap="films"' in r.text and 'sse-connect="/events"' in r.text
    for text in ("THE_LEGO_MOVIE", "Blu-ray", "film_t01.mkv", "extras_t02.mkv", "1:40:35", "Queued", "(rough)",
                 f"/jobs/{rip}/log", "Encode all", "Standard"):
        assert text in r.text, text


def test_films_empty(films):
    client, _, _ = films
    assert "No DVD or Blu-ray rips yet." in client.get("/films").text


def test_encode_button_queues(films):
    client, conn, config = films
    rip = make_rip(conn, config)
    r = client.post("/films/encode", data={"rip_id": rip, "title": 0, "preset": "2"})
    assert r.status_code == 200 and "<html" not in r.text
    [row] = conn.execute("SELECT * FROM encodes").fetchall()
    assert (row["preset_id"], row["preset_name"], row["state"]) == (2, "Fast", "queued")
    r = client.post("/films/encode", data={"rip_id": rip, "title": 0, "preset": "2"})
    assert r.status_code == 409 and "already has an encode" in r.text
    assert client.post("/films/encode", data={"rip_id": rip, "title": 0, "preset": "bogus"}).status_code == 400
    r = client.post("/films/encode", data={"rip_id": rip, "title": 0, "preset": "99"})
    assert r.status_code == 400 and "Unknown preset." in r.text


def test_encode_all(films):
    client, conn, config = films
    rip = make_rip(conn, config, names=("a.mkv", "b.mkv"))
    r = client.post("/films/encode-all", data={"rip_id": rip, "preset": "3"})
    assert "Queued 2 of 2" in r.text
    assert conn.execute("SELECT COUNT(*) FROM encodes").fetchone()[0] == 2
    r = client.post("/films/encode-all", data={"rip_id": rip, "preset": "3"})
    assert "Queued 0 of 2" in r.text and "already has an encode" in r.text


def test_failed_encode_shows_reason_retry_and_log(films):
    client, conn, config = films
    rip = make_rip(conn, config)
    eid = queue(conn, rip, state="failed", error="HandBrake exited 3")
    r = client.get("/films")
    assert "HandBrake exited 3" in r.text
    assert f'hx-post="/encodes/{eid}/retry"' in r.text and f'href="/encodes/{eid}/log"' in r.text
    r = client.post(f"/encodes/{eid}/retry")
    assert r.status_code == 200
    assert conn.execute("SELECT COUNT(*) FROM encodes WHERE state = 'queued'").fetchone()[0] == 1
    assert client.post(f"/encodes/{eid}/retry").status_code == 409  # a newer one is already queued
    assert client.post("/encodes/999/retry").status_code == 404


def test_cancel_queued_encode(films):
    client, conn, config = films
    rip = make_rip(conn, config)
    eid = queue(conn, rip)
    assert client.post(f"/encodes/{eid}/cancel").status_code == 200
    assert conn.execute("SELECT state FROM encodes WHERE id = ?", (eid,)).fetchone()[0] == "cancelled"


def test_delete_raw_now_confirm_and_refusal(films):
    client, conn, config = films
    rip = make_rip(conn, config)
    raw = Path(json.loads(conn.execute("SELECT files FROM video_rips").fetchone()[0])["0"]["path"])
    r = client.post("/films/delete-raw", data={"rip_id": rip, "title": 0})
    assert r.status_code == 409 and "until an encode has finished" in r.text and raw.exists()
    out = raw.parent / "film_t01 - Standard.mkv"
    out.write_bytes(b"y" * 500)
    queue(conn, rip, state="done", output=str(out))
    page = client.get("/films").text
    assert f'hx-confirm="{CONFIRM}"' in page and "Delete raw now" in page and "film_t01 - Standard.mkv" in page
    r = client.post("/films/delete-raw", data={"rip_id": rip, "title": 0})
    assert r.status_code == 200 and not raw.exists() and out.exists()
    assert "raw deleted" in client.get("/films").text


def test_encode_log_route(films):
    client, _, config = films
    assert client.get("/encodes/7/log").status_code == 404
    assert client.get("/encodes/7/log").text == "No log for encode #7"
    (config.config_dir / "logs").mkdir(parents=True, exist_ok=True)
    (config.config_dir / "logs" / "encode-7.log").write_text("hello log", encoding="utf-8")
    r = client.get("/encodes/7/log")
    assert r.status_code == 200 and r.text == "hello log" and r.headers["content-type"].startswith("text/plain")


def test_dashboard_shows_encode_panel(films):
    client, conn, config = films
    rip = make_rip(conn, config)
    queue(conn, rip)
    r = client.get("/")
    assert 'sse-swap="encodes"' in r.text and "Queued: #" in r.text and "film_t01.mkv" in r.text


def test_nav_has_films(films):
    client, _, _ = films
    assert 'href="/films"' in client.get("/").text


def test_films_escape_disc_text(films):
    client, conn, config = films
    rip = make_rip(conn, config, label="<script>x</script>", names=("a&b.mkv",))
    queue(conn, rip, state="failed", error="<i>boom</i>")
    r = client.get("/films")
    assert "<script>x" not in r.text and "&lt;script&gt;x" in r.text
    assert "a&amp;b.mkv" in r.text
    assert "<i>boom" not in r.text


def test_services_render_for_sse(films):
    client, conn, config = films
    rip = make_rip(conn, config)
    queue(conn, rip)
    services = client.app.state.services
    assert "Rip " in services._render_films() and "Queued: #" in services._render_encodes()


def test_notice_lives_outside_the_swapped_list(films):
    client, conn, config = films
    rip = make_rip(conn, config)
    assert '<div id="films-notice"></div>' in client.get("/films").text  # outside #films, so SSE swaps keep it
    r = client.post("/films/encode-all", data={"rip_id": rip, "preset": "1"})
    assert 'id="films-notice" hx-swap-oob="true"' in r.text and "Queued 1 of 1 files." in r.text
    # what the SSE stream publishes carries no notice element, so it can't wipe or blank one
    assert "films-notice" not in client.app.state.services._render_films()


def _retry_error(client, eid):
    r = client.post(f"/encodes/{eid}/retry")
    assert r.status_code == 409
    return r.text


def test_retry_refusals_say_why(films):
    client, conn, config = films
    rip = make_rip(conn, config, names=("a.mkv", "b.mkv", "c.mkv", "d.mkv", "e.mkv"))
    queued = queue(conn, rip, title=0)  # not ended
    assert "Only an encode that failed" in _retry_error(client, queued)

    failed = queue(conn, rip, title=1, state="failed", error="x")
    queue(conn, rip, title=1)  # a newer one is waiting
    assert "already has an encode waiting or running" in _retry_error(client, failed)

    deleted = queue(conn, rip, title=2, state="failed", error="x")
    files = json.loads(conn.execute("SELECT files FROM video_rips WHERE rip_id = ?", (rip,)).fetchone()[0])
    video_rips.mark_raw_deleted(conn, rip, 2, "2026-11-21T10:00:00+00:00")
    assert "raw rip has been deleted" in _retry_error(client, deleted)

    gone = queue(conn, rip, title=3, state="failed", error="x")
    Path(files["3"]["path"]).unlink()
    assert "no longer on disk" in _retry_error(client, gone)

    orphan = queue(conn, rip, title=4, state="cancelled")
    with conn:
        conn.execute("UPDATE video_rips SET files = '{}' WHERE rip_id = ?", (rip,))
    assert "part of this rip any more" in _retry_error(client, orphan)


def test_countdown_follows_the_intact_output_rule(films):
    client, conn, config = films
    rip = make_rip(conn, config)
    out = config.downloads_dir / str(rip) / "film_t01-out.mkv"
    out.write_bytes(b"y" * 500)
    eid = queue(conn, rip, state="done", output=str(out))
    page = client.get("/films").text
    assert "raw deleted in" in page or "raw deleted soon" in page
    assert "no intact encode" not in page
    out.write_bytes(b"")  # the output was emptied: the sweep would refuse, so the page must not promise
    page = client.get("/films").text
    assert "raw kept: no intact encode" in page
    assert "raw deleted in" not in page and "raw deleted soon" not in page
    assert "Delete raw now" not in page
    assert eid


def test_superseded_failure_has_no_retry(films):
    client, conn, config = films
    rip = make_rip(conn, config)
    old = queue(conn, rip, state="failed", error="boom")
    assert f'hx-post="/encodes/{old}/retry"' in client.get("/films").text
    newer = queue(conn, rip, state="cancelled")
    page = client.get("/films").text
    assert f'hx-post="/encodes/{old}/retry"' not in page
    assert f'hx-post="/encodes/{newer}/retry"' in page


def test_films_page_shows_each_rips_encode_choice(films):
    client, conn, config = films
    rip = make_rip(conn, config)
    conn.execute("UPDATE video_rips SET encode_preset = '2' WHERE rip_id = ?", (rip,))
    conn.commit()
    assert "Encode with: Fast" in client.get("/films").text


def test_ripping_rip_shows_its_disc_types_default(films):
    client, conn, config = films
    rip = make_rip(conn, config, disc_type="bluray")
    conn.execute("UPDATE video_rips SET state = 'ripping' WHERE rip_id = ?", (rip,))
    conn.commit()
    presets.set_default_choice(conn, "2", "bluray")
    presets.set_default_choice(conn, "3", "dvd")
    assert "Encode with: Fast" in client.get("/films").text


def test_old_rip_without_a_choice_shows_none(films):
    client, conn, config = films
    rip = make_rip(conn, config)
    conn.execute("UPDATE video_rips SET state = 'ripped', encode_preset = NULL WHERE rip_id = ?", (rip,))
    conn.commit()
    assert "Encode with:" not in client.get("/films").text


def test_films_dropdowns_list_the_presets_without_off(films):
    client, conn, config = films
    make_rip(conn, config)
    page = client.get("/films").text
    for value, label in (("1", "Standard"), ("2", "Fast"), ("3", "Copy only")):
        assert f'<option value="{value}">{label}</option>' in page, label
    assert 'value="off"' not in page
    new = presets.create_preset(conn, "Anime", presets.get_preset(conn, 1).settings, "t")
    assert f'<option value="{new}">Anime</option>' in client.get("/films").text


def test_retry_after_the_preset_was_deleted_is_refused_not_a_500(films):
    client, conn, config = films
    rip = make_rip(conn, config)
    pid = presets.create_preset(conn, "Temp", presets.get_preset(conn, 1).settings, "t")
    eid = queue(conn, rip, preset=1, state="failed", error="boom")
    conn.execute("UPDATE encodes SET preset_id = ? WHERE id = ?", (pid, eid))
    conn.commit()
    assert presets.delete_preset(conn, pid) is None  # nothing queued uses it, so it can go
    r = client.post(f"/encodes/{eid}/retry")
    assert r.status_code == 409 and "That preset was deleted; choose another with Encode ▾." in r.text
    assert conn.execute("SELECT COUNT(*) FROM encodes WHERE state = 'queued'").fetchone()[0] == 0


def test_films_page_shows_the_encodes_preset_name(films):
    client, conn, config = films
    rip = make_rip(conn, config)
    queue(conn, rip, preset=3)
    assert "queued (Copy only)" in client.get("/films").text


def test_films_page_raw_kept_notes(films):
    client, conn, config = films
    rip = make_rip(conn, config)
    out = config.downloads_dir / str(rip) / "film_t01-out.mkv"
    out.write_bytes(b"y" * 500)
    eid = queue(conn, rip, state="done", output=str(out))
    with conn:
        conn.execute("UPDATE video_rips SET main_title = 0 WHERE rip_id = ?", (rip,))
        for key, value in (("raw_keep_until", "jellyfin"), ("radarr_url", "http://r:7878"), ("radarr_api_key", "k")):
            conn.execute("INSERT OR REPLACE INTO settings (key, value) VALUES (?, ?)", (key, json.dumps(value)))
    page = client.get("/films").text
    assert "raw kept until the film is in Jellyfin" in page
    assert "raw deleted in" not in page and "Delete raw now" in page
    with conn:
        conn.execute("UPDATE encodes SET message = 'HandBrake kept 1 of 2 subtitle tracks' WHERE id = ?", (eid,))
    page = client.get("/films").text
    assert "raw kept: the encode lost subtitles" in page and "Delete raw now" in page
    assert "raw kept until the film is in Jellyfin" not in page


def test_films_page_jellyfin_hint_says_what_it_waits_for(films):
    client, conn, config = films
    rip = make_rip(conn, config)
    out = config.downloads_dir / str(rip) / "film_t01-out.mkv"
    out.write_bytes(b"y" * 500)
    queue(conn, rip, state="done", output=str(out))
    with conn:
        conn.execute("UPDATE video_rips SET main_title = 0 WHERE rip_id = ?", (rip,))
        conn.execute("INSERT INTO film_imports (rip_id, state, created_at, updated_at) "
                     "VALUES (?, 'needs_identify', 't', 't')", (rip,))
        for key, value in (("raw_keep_until", "jellyfin"), ("radarr_url", "http://r:7878"), ("radarr_api_key", "k")):
            conn.execute("INSERT OR REPLACE INTO settings (key, value) VALUES (?, ?)", (key, json.dumps(value)))
    assert "raw kept until the film is in Jellyfin (waiting for you to identify it)" in client.get("/films").text


# -- B1/B8 ---------------------------------------------------------------------

def _radarr_on(conn):
    with conn:
        for key, value in (("radarr_url", "http://r:7878"), ("radarr_api_key", "k")):
            conn.execute("INSERT OR REPLACE INTO settings (key, value) VALUES (?, ?)", (key, json.dumps(value)))
        conn.execute("UPDATE video_rips SET main_title = 0")


def test_encode_panel_row_names_the_film(films):
    client, conn, config = films
    rip = make_rip(conn, config)
    queue(conn, rip)
    assert "THE_LEGO_MOVIE" in client.get("/films").text.split("Encoding")[1].split("Rip ")[0]


def test_waiting_for_the_main_titles_encode(films):
    client, conn, config = films
    rip = make_rip(conn, config)
    queue(conn, rip, title=0)
    _radarr_on(conn)
    assert "Waiting for the main title&#39;s encode" in client.get("/films").text or \
        "Waiting for the main title's encode" in client.get("/films").text


def test_waiting_for_n_encodes_when_extras_are_pending_too(films):
    client, conn, config = films
    rip = make_rip(conn, config, names=("a.mkv", "b.mkv"))
    queue(conn, rip, title=0)
    queue(conn, rip, title=1)
    _radarr_on(conn)
    assert "Waiting for 2 encodes" in client.get("/films").text


def test_no_waiting_note_without_pending_encodes(films):
    client, conn, config = films
    rip = make_rip(conn, config)
    _radarr_on(conn)
    assert "Waiting for" not in client.get("/films").text


def test_main_title_without_an_encode_says_to_press_encode(films):
    client, conn, config = films
    rip = make_rip(conn, config)
    eid = queue(conn, rip, title=0)
    client.post(f"/encodes/{eid}/cancel")
    _radarr_on(conn)
    text = client.get("/films").text.replace("&#39;", "'")
    assert "The main title isn't being encoded; press Encode." in text


def test_import_wait_reasons(films):
    from disc_ripper import filmimport

    _, conn, config = films
    rip = make_rip(conn, config)
    _radarr_on(conn)
    assert filmimport.import_wait(conn, rip) == ("no_main_encode", 0)
    queue(conn, rip, title=0)
    assert filmimport.import_wait(conn, rip) == ("encoding", 1)
    assert not filmimport.ready_to_import(conn, rip)


def test_panel_has_run_next_and_cancel_all(films):
    client, conn, config = films
    rip = make_rip(conn, config, names=("a.mkv", "b.mkv"))
    a, b = queue(conn, rip, 0), queue(conn, rip, 1)
    page = client.get("/films").text
    assert f'hx-post="/encodes/{a}/run-next"' in page and f'hx-post="/encodes/{b}/run-next"' in page
    assert 'hx-post="/encodes/cancel-queued"' in page and 'hx-confirm="Cancel all 2 queued encodes?"' in page
    assert "left" in page and "(rough)" in page
    assert "Cancel all" in client.get("/").text


def test_run_next_route(films):
    client, conn, config = films
    rip = make_rip(conn, config, names=("a.mkv", "b.mkv"))
    a, b = queue(conn, rip, 0), queue(conn, rip, 1)
    assert client.post(f"/encodes/{b}/run-next").status_code == 200
    assert encodes.next_queued(conn)["id"] == b
    assert client.post("/encodes/999/run-next").status_code == 404


def test_cancel_queued_route_keeps_running(films):
    client, conn, config = films
    rip = make_rip(conn, config, names=("a.mkv", "b.mkv", "c.mkv"))
    running = queue(conn, rip, 0, state="running")
    queue(conn, rip, 1)
    queue(conn, rip, 2)
    assert client.post("/encodes/cancel-queued").status_code == 200
    states = [r[0] for r in conn.execute("SELECT state FROM encodes ORDER BY id")]
    assert states == ["running", "cancelled", "cancelled"] and running
    assert "Cancel all" not in client.get("/films").text  # nothing queued now
