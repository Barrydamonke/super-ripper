import time

import pytest

from disc_ripper import film_imports, filmimport, settings

from .fake_radarr import LEGO, FakeRadarr
from .test_web_films import films, make_rip, queue  # noqa: F401

NOW = "2026-11-22T10:00:00+00:00"
NOT_CONFIGURED = "Set up Radarr in Settings to import films."


@pytest.fixture(autouse=True)
def instant_polls(monkeypatch):
    monkeypatch.setattr(filmimport, "POLL_SECONDS", 0.0)


@pytest.fixture
def radarr(films, tmp_path):  # noqa: F811
    client, conn, config = films
    fake = FakeRadarr(tmp_path)
    client.app.state.services.radarr = lambda: fake
    settings.save(conn, {"radarr_url": "http://radarr.test", "radarr_api_key": "test-key"})
    return client, conn, config, fake


def film_rip(conn, config, **kwargs):
    rip = make_rip(conn, config, **kwargs)
    with conn:
        conn.execute("UPDATE video_rips SET main_title = 0 WHERE rip_id = ?", (rip,))
    return rip


def set_row(conn, rip, **fields):
    film_imports.ensure(conn, rip, NOW)
    film_imports.update(conn, rip, NOW, **fields)


def wait_for(conn, rip, states, timeout=10.0):
    end = time.time() + timeout
    while time.time() < end:
        row = film_imports.get(conn, rip)
        if row is not None and row["state"] in states:
            return row
        time.sleep(0.02)
    raise AssertionError(f"state stayed {film_imports.get(conn, rip)['state']!r}")


def with_encode(conn, config, rip):
    enc = config.downloads_dir / str(rip) / "enc"
    enc.mkdir()
    (enc / "lego.mkv").write_bytes(b"e" * 500)
    queue(conn, rip, 0, state="done", output=str(enc / "lego.mkv"))


CANDS = [
    {"tmdb_id": 137106, "title": "The Lego Movie", "year": 2014, "runtime_min": 100,
     "poster": "https://image.test/lego.jpg", "in_library": True, "folder": "The Lego Movie (2014)",
     "title_score": 1.0, "runtime_ok": True},
    {"tmdb_id": 2, "title": "Lego Movie 2", "year": 2019, "runtime_min": 107, "poster": "",
     "in_library": False, "folder": "", "title_score": 0.6, "runtime_ok": False},
]


def test_waiting_rip_shows_identify_form_and_candidates(radarr):
    client, conn, config, fake = radarr
    rip = film_rip(conn, config)
    set_row(conn, rip, state="needs_identify", candidates=CANDS, message="Pick the film.")
    text = client.get("/films").text
    for needle in ("Pick the film.", "The Lego Movie", "2014", "100 min", "in your library",
                   'loading="lazy"', 'alt="The Lego Movie"', "https://image.test/lego.jpg",
                   "/films/identify/search", "/films/identify/choose", "Use this film",
                   "Movies", "Other movies", 'name="q"'):
        assert needle in text, needle


def test_search_and_choose(radarr):
    client, conn, config, fake = radarr
    rip = film_rip(conn, config)
    with_encode(conn, config, rip)
    set_row(conn, rip, state="needs_identify", candidates=[], message="Pick the film.")
    r = client.post("/films/identify/search", data={"rip_id": rip, "q": "lego movie"})
    assert r.status_code == 200 and "The Lego Movie" in r.text and "Use this film" in r.text
    r = client.post("/films/identify/choose", data={"rip_id": rip, "tmdb_id": "137106", "root": "Movies"})
    assert r.status_code == 200
    row = wait_for(conn, rip, ("imported", "failed"))
    assert row["state"] == "imported", row["error"]
    assert row["tmdb_id"] == 137106 and row["root_folder"] == "Movies"


def test_search_bare_number_merges_title_and_tmdb(radarr):
    client, conn, config, fake = radarr
    rip = film_rip(conn, config)
    fake.catalog.append({"title": "1917", "year": 2019, "runtime": 119, "tmdbId": 530915, "imdbId": "tt8579674",
                         "remotePoster": "", "folder": "1917 (2019)"})
    fake.catalog.append({"title": "Other", "year": 2000, "runtime": 90, "tmdbId": 1917, "imdbId": "tt1",
                         "remotePoster": "", "folder": "Other (2000)"})
    r = client.post("/films/identify/search", data={"rip_id": rip, "q": "1917"})
    assert r.text.count('name="tmdb_id" value="530915"') == 1
    assert 'name="tmdb_id" value="1917"' in r.text
    assert "lookup" in fake.calls and "lookup_tmdb" in fake.calls


def test_search_error_shown(radarr):
    client, conn, config, fake = radarr
    rip = film_rip(conn, config)
    r = client.post("/films/identify/search", data={"rip_id": rip, "q": "tt9999999"})
    assert r.status_code == 200 and "404" in r.text and "<html" not in r.text


def test_paste_imdb_id(radarr):
    client, conn, config, fake = radarr
    rip = film_rip(conn, config)
    r = client.post("/films/identify/search", data={"rip_id": rip, "q": "https://www.imdb.com/title/tt1490017/"})
    assert "The Lego Movie" in r.text
    assert "lookup_imdb" in fake.calls and "lookup" not in fake.calls
    r = client.post("/films/identify/choose", data={"rip_id": rip, "tmdb_id": "tt1490017", "root": "Movies"})
    assert r.status_code == 200
    row = wait_for(conn, rip, ("failed", "imported", "needs_identify"))
    assert row["tmdb_id"] == 137106


def test_choose_refuses_bad_reference(radarr):
    client, conn, config, fake = radarr
    rip = film_rip(conn, config)
    r = client.post("/films/identify/choose", data={"rip_id": rip, "tmdb_id": "nonsense", "root": "Movies"})
    assert r.status_code == 400 and "Enter an IMDb ID" in r.text


REPLACE = {
    "old": {"path": "/library/Movies/Lego (2014)/lego.mkv", "size": 8_000_000_000, "resolution": "1920x1080",
            "video_codec": "h264", "audio_codec": "ac3", "audio_channels": 6, "seconds": 6000},
    "new": {"path": "/downloads/1/enc/lego.mkv", "size": 3_000_000_000, "resolution": "720x480",
            "video_codec": "hevc", "audio_codec": "aac", "audio_channels": 2, "seconds": 6100},
    "checks": {"length": True, "recycle_bin": True, "resolution": False},
    "reasons": {"resolution": "The new file is 480p but the old one is 1080p (a downgrade)."},
}


def test_replace_comparison_and_button(radarr):
    client, conn, config, fake = radarr
    rip = film_rip(conn, config)
    set_row(conn, rip, state="needs_replace_ok", tmdb_id=137106, title="The Lego Movie", year=2014,
            replace=REPLACE, message="This film is already in Radarr.")
    text = client.get("/films").text
    for needle in ("Resolution", "Video", "Audio", "Size", "Length", "1920x1080", "720x480", "1:40:00",
                   "(a downgrade)", 'class="bad"', "/films/replace", "Replace", "/films/skip",
                   "Delete this rip? Its files in downloads will be removed.", "Choose a different film"):
        assert needle in text, needle
    assert 'name="typed"' not in text


def test_replace_typed_confirm_without_recycle_bin(radarr):
    client, conn, config, fake = radarr
    fake.bin_set = False
    rip = film_rip(conn, config)
    bad = {**REPLACE, "checks": {"length": True, "recycle_bin": False, "resolution": True},
           "reasons": {"recycle_bin": "Radarr's recycle bin isn't set, so the old file could not be recovered."}}
    set_row(conn, rip, state="needs_replace_ok", tmdb_id=137106, title="The Lego Movie", year=2014, replace=bad)
    text = client.get("/films").text
    assert 'name="typed"' in text and "REPLACE" in text and "recycle bin isn&#39;t set" in text
    r = client.post("/films/replace", data={"rip_id": rip, "typed": ""})
    assert r.status_code == 409 and "Type REPLACE" in r.text
    assert film_imports.get(conn, rip)["state"] == "needs_replace_ok"


def test_replace_route_starts_in_background(radarr, monkeypatch):
    client, conn, config, fake = radarr
    rip = film_rip(conn, config)
    set_row(conn, rip, state="needs_replace_ok", tmdb_id=137106, replace=REPLACE)
    calls = []

    async def fake_approve(services, rip_id, typed=""):
        calls.append((rip_id, typed))

    monkeypatch.setattr(filmimport, "approve_replace", fake_approve)
    r = client.post("/films/replace", data={"rip_id": rip, "typed": ""})
    assert r.status_code == 200
    end = time.time() + 5
    while not calls and time.time() < end:
        time.sleep(0.02)
    assert calls == [(rip, "")]


def test_recently_imported_with_undo(radarr):
    client, conn, config, fake = radarr
    rip = film_rip(conn, config)
    set_row(conn, rip, state="imported", tmdb_id=137106, title="The Lego Movie", year=2014,
            imported_at="2026-11-22T10:00:00+00:00", replace=REPLACE, old_path=REPLACE["old"]["path"],
            new_path="/library/Movies/Lego (2014)/lego.mkv")
    text = client.get("/films").text
    assert "Recently imported" in text
    assert text.index("Recently imported") < text.index(f"Rip {rip}")
    for needle in ("The Lego Movie", "2014", "/films/undo", "Undo this import?", "Undo available until",
                   "29 Nov"):
        assert needle in text, needle


def test_undo_route_reports_result(radarr, monkeypatch):
    from disc_ripper import filmundo
    client, conn, config, fake = radarr
    rip = film_rip(conn, config)
    results = iter(["Undone.", "Only an imported film can be undone."])

    async def fake_undo(services, rip_id):
        return next(results)

    monkeypatch.setattr(filmundo, "undo", fake_undo)
    r = client.post("/films/undo", data={"rip_id": rip})
    assert r.status_code == 200 and "Undone." in r.text
    r = client.post("/films/undo", data={"rip_id": rip})
    assert r.status_code == 409 and "Only an imported film" in r.text


def test_failed_import_shows_reason_retry_and_log(radarr):
    client, conn, config, fake = radarr
    rip = film_rip(conn, config)
    set_row(conn, rip, state="failed", step="import", error="Radarr didn't answer at http://radarr.test")
    text = client.get("/films").text
    assert "Radarr didn&#39;t answer at http://radarr.test" in text
    assert "/films/import/retry" in text and f"/films/import/{rip}/log" in text
    assert client.get(f"/films/import/{rip}/log").status_code == 404
    log_dir = config.config_dir / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    (log_dir / f"import-{rip}.log").write_text("GET /api/v3/movie -> ok\n", encoding="utf-8")
    r = client.get(f"/films/import/{rip}/log")
    assert r.status_code == 200 and r.headers["content-type"].startswith("text/plain")
    assert "GET /api/v3/movie" in r.text


def test_retry_resumes_in_background(radarr):
    client, conn, config, fake = radarr
    rip = film_rip(conn, config)
    with_encode(conn, config, rip)
    set_row(conn, rip, state="failed", step="claim", tmdb_id=137106, title="The Lego Movie", year=2014,
            root_folder="Movies", error="boom")
    assert client.post("/films/import/retry", data={"rip_id": rip}).status_code == 200
    assert wait_for(conn, rip, ("imported", "failed"))["state"] == "imported"


def test_skip_removes_rip_folder(radarr):
    client, conn, config, fake = radarr
    rip = film_rip(conn, config)
    with conn:  # the helper leaves the rip's own job queued; a finished rip's job is done
        conn.execute("UPDATE jobs SET state = 'done' WHERE id = ?", (rip,))
    set_row(conn, rip, state="needs_identify", candidates=[])
    r = client.post("/films/skip", data={"rip_id": rip})
    assert r.status_code == 200
    assert film_imports.get(conn, rip)["state"] == "skipped"
    assert not (config.downloads_dir / str(rip)).exists()


def test_radarr_not_configured_message(films):  # noqa: F811
    client, conn, config = films
    film_rip(conn, config)
    assert NOT_CONFIGURED in client.get("/films").text


def test_import_text_escaped(radarr):
    client, conn, config, fake = radarr
    rip = film_rip(conn, config)
    evil = "<script>alert(1)</script>"
    cands = [{**CANDS[0], "title": evil, "poster": 'x" onerror="alert(2)'}]
    set_row(conn, rip, state="needs_identify", candidates=cands, message=evil)
    other = film_rip(conn, config, fp="fp2")
    set_row(conn, other, state="failed", error=evil)
    text = client.get("/films").text
    assert "<script>alert" not in text and 'onerror="alert' not in text
    assert "&lt;script&gt;" in text
    fake.catalog.append({**LEGO, "title": evil, "tmdbId": 77, "imdbId": "tt7777777", "remotePoster": ""})
    r = client.post("/films/identify/search", data={"rip_id": rip, "q": "tt7777777"})
    assert "<script>alert" not in r.text and "&lt;script&gt;" in r.text


def test_import_state_change_publishes_films_list(films):  # noqa: F811
    import asyncio

    services = films[0].app.state.services

    async def main():
        with services.broker.subscribe() as sub:
            services.films_changed()
            services.films_changed()
            return await asyncio.wait_for(sub.queue.get(), 5)

    name, html = asyncio.run(main())
    assert name == "films" and "No DVD or Blu-ray rips yet." in html


@pytest.fixture(autouse=True)
def reset_import_page_state():
    from disc_ripper.web import films_routes

    films_routes._BIN_DAYS.update(days=None, at=-1e9)
    films_routes._STARTING.clear()
    yield
    films_routes._STARTING.clear()


def _nested_preserve(html):
    from html.parser import HTMLParser

    class P(HTMLParser):
        void = {"input", "img", "br", "hr", "meta", "link"}

        def __init__(self):
            super().__init__()
            self.stack, self.bad = [], 0

        def handle_starttag(self, tag, attrs):
            keep = any(k == "hx-preserve" for k, _ in attrs)
            if keep and any(self.stack):
                self.bad += 1
            if tag not in self.void:
                self.stack.append(keep)

        def handle_endtag(self, tag):
            if tag not in self.void and self.stack:
                self.stack.pop()

    p = P()
    p.feed(html)
    return p.bad


def test_no_nested_hx_preserve(radarr):
    client, conn, config, fake = radarr
    bad = {**REPLACE, "checks": {"length": True, "recycle_bin": False, "resolution": True}}
    states = {"failed": {"error": "boom"}, "waiting_other": {}, "needs_identify": {"candidates": CANDS},
              "needs_replace_ok": {"replace": bad}}
    for n, (state, extra) in enumerate(states.items()):
        rip = film_rip(conn, config, fp=f"fp-n{n}")
        set_row(conn, rip, state=state, tmdb_id=137106, title="The Lego Movie", **extra)
    text = client.get("/films").text
    assert text.count("hx-preserve") >= 4
    assert _nested_preserve(text) == 0


def test_refused_action_releases_the_rip(radarr):
    from disc_ripper.web import films_routes
    client, conn, config, fake = radarr
    rip = film_rip(conn, config)
    set_row(conn, rip, state="imported")
    assert client.post("/films/import/retry", data={"rip_id": rip}).status_code == 409
    assert rip not in films_routes._STARTING


def test_failed_message_equal_to_error_shown_once(radarr):
    client, conn, config, fake = radarr
    rip = film_rip(conn, config)
    set_row(conn, rip, state="failed", error="same words here", message="same words here")
    assert client.get("/films").text.count("same words here") == 1


def test_starting_flag_cleared_once_the_flow_holds_the_lock(radarr, monkeypatch):
    import asyncio

    from disc_ripper.web import films_routes
    client, conn, config, fake = radarr
    services = client.app.state.services
    rip = film_rip(conn, config)
    set_row(conn, rip, state="failed", step="add", tmdb_id=137106, error="x")

    async def slow_retry(services, rip_id):
        async with services.import_lock(rip_id):
            await asyncio.sleep(1.5)

    monkeypatch.setattr(filmimport, "retry_import", slow_retry)
    assert client.post("/films/import/retry", data={"rip_id": rip}).status_code == 200
    end = time.time() + 5
    while time.time() < end and services.import_lock(rip).locked() is False:
        time.sleep(0.01)
    assert services.import_lock(rip).locked()
    time.sleep(0.3)
    assert rip not in films_routes._STARTING  # the page shows the real step, not "Working on it..."
    while services.import_lock(rip).locked() and time.time() < end:
        time.sleep(0.05)


def test_imported_rip_shows_in_library_without_raw_controls(radarr):
    client, conn, config, fake = radarr
    rip = film_rip(conn, config)
    set_row(conn, rip, state="in_jellyfin", tmdb_id=137106, title="The Lego Movie", year=2014,
            imported_at="2026-11-22T10:00:00+00:00", new_path="/library/Movies/Lego (2014)/lego.mkv")
    section = client.get("/films").text.split(f"Rip {rip}")[1]
    assert "in the library" in section
    for needle in ("raw missing", "raw kept", "Delete raw now", "/films/encode"):
        assert needle not in section, needle


def test_import_anyway_route_imports_without_the_failed_title(radarr):
    client, conn, config, fake = radarr
    rip = film_rip(conn, config, names=("film_t01.mkv", "extra_t02.mkv"))
    with_encode(conn, config, rip)
    queue(conn, rip, 1, state="failed", error="boom")
    page = client.get("/films").text
    assert "Title 1's encode failed. Retry it below, or import without it." in page
    assert "/films/import-anyway" in page
    assert client.post("/films/import-anyway", data={"rip_id": rip}, headers={"HX-Request": "true"}).status_code == 200
    assert wait_for(conn, rip, {"imported"})["state"] == "imported"
    assert conn.execute("SELECT import_anyway FROM video_rips WHERE rip_id = ?", (rip,)).fetchone()[0] == 1


def test_retry_all_button_shows_count_and_confirms(radarr):
    client, conn, config, fake = radarr
    for _ in range(2):
        set_row(conn, film_rip(conn, config), state="failed", step="import", error="boom")
    text = client.get("/films").text
    assert "Retry all failed imports (2)" in text and "/films/import/retry-all" in text
    assert 'hx-confirm="Retry 2 failed imports' in text


def test_retry_all_button_hidden_without_failures(radarr):
    client, conn, config, fake = radarr
    set_row(conn, film_rip(conn, config), state="needs_identify", candidates=[])
    assert "retry-all" not in client.get("/films").text


def test_retry_all_retries_each_failed_import_one_at_a_time(radarr, monkeypatch):
    client, conn, config, fake = radarr
    rips = []
    for _ in range(3):
        rip = film_rip(conn, config)
        with_encode(conn, config, rip)
        set_row(conn, rip, state="failed", step="identify", error="boom", auto_retried=2)
        rips.append(rip)
    active = []
    overlap = []
    seen = []
    real = filmimport.retry_import

    async def spy(services, rip_id):
        active.append(rip_id)
        overlap.append(len(active))
        seen.append(rip_id)
        try:
            return await real(services, rip_id)
        finally:
            active.remove(rip_id)

    monkeypatch.setattr(filmimport, "retry_import", spy)
    assert client.post("/films/import/retry-all").status_code == 200
    end = time.time() + 10
    while time.time() < end and len(seen) < 3:
        time.sleep(0.02)
    wait_for(conn, rips[-1], ("imported", "failed", "needs_identify", "waiting_other", "needs_replace_ok"))
    assert seen == sorted(rips) and max(overlap) == 1


def test_rows_claimed_by_retry_all_show_queued(radarr):
    from disc_ripper.web import films_routes
    client, conn, config, fake = radarr
    rip = film_rip(conn, config)
    set_row(conn, rip, state="failed", step="import", error="boom")
    films_routes._STARTING.add(rip)
    try:
        assert "Queued for retry" in client.get("/films").text
    finally:
        films_routes._STARTING.discard(rip)


PREVIEW = {"folder": "Lego", "file": "Old.mkv", "eligible": False,
           "renames": [{"old": "Lego", "new": "The Lego Movie (2014)"},
                       {"old": "Old.mkv", "new": "The Lego Movie (2014) - Bluray.mkv"}],
           "height": 480, "suggested": "DVD 480p", "labels": ["Bluray"], "default": "DVD 480p", "problem": None}


def waiting_for_ok(conn, config):
    rip = film_rip(conn, config)
    set_row(conn, rip, state="needs_replace_ok", tmdb_id=137106, title="The Lego Movie", year=2014, replace=REPLACE)
    return rip


def test_second_version_details_is_lazy_and_preserved(radarr):
    client, conn, config, fake = radarr
    rip = waiting_for_ok(conn, config)
    text = client.get("/films").text
    assert f'id="version-{rip}"' in text and f"/films/{rip}/version" in text
    assert text.split(f'id="version-{rip}"')[1].split(">")[0].count("hx-preserve") == 1
    assert "Confirm renames" not in text  # the preview is only loaded when opened


def test_version_preview_fragment(radarr, monkeypatch):
    client, conn, config, fake = radarr
    rip = waiting_for_ok(conn, config)

    async def preview(services, rip_id):
        return PREVIEW
    monkeypatch.setattr(filmimport, "version_preview", preview)
    text = client.get(f"/films/{rip}/version").text
    for needle in ('value="DVD 480p"', "Jellyfin will play", "DVD 480p", "Lego", "Old.mkv",
                   "The Lego Movie (2014) - Bluray.mkv", "Confirm renames and add", 'name="confirm"',
                   "/films/version"):
        assert needle in text, needle


def test_version_preview_eligible_and_problem(radarr, monkeypatch):
    client, conn, config, fake = radarr
    rip = waiting_for_ok(conn, config)
    shown = {**PREVIEW, "eligible": True, "renames": []}

    async def preview(services, rip_id):
        return shown
    monkeypatch.setattr(filmimport, "version_preview", preview)
    text = client.get(f"/films/{rip}/version").text
    assert ">Add</button>" in text and "Confirm renames" not in text
    shown = {**PREVIEW, "problem": "Fix the Standard Movie Format."}
    text = client.get(f"/films/{rip}/version").text
    assert "Fix the Standard Movie Format." in text


def test_version_preview_error(radarr, monkeypatch):
    client, conn, config, fake = radarr
    rip = waiting_for_ok(conn, config)

    async def preview(services, rip_id):
        return {"error": "Radarr has no file for this film."}
    monkeypatch.setattr(filmimport, "version_preview", preview)
    assert "Radarr has no file for this film." in client.get(f"/films/{rip}/version").text


def test_version_post_adds_and_error_shows_inline(radarr, monkeypatch):
    client, conn, config, fake = radarr
    rip = waiting_for_ok(conn, config)
    calls = []

    async def add(services, rip_id, label, confirm_renames=False):
        calls.append((rip_id, label, confirm_renames))
        return "Confirm the renames first." if not confirm_renames else None

    async def preview(services, rip_id):
        return PREVIEW
    monkeypatch.setattr(filmimport, "add_version", add)
    monkeypatch.setattr(filmimport, "version_preview", preview)
    r = client.post("/films/version", data={"rip_id": rip, "label": "DVD 480p"})
    assert r.status_code == 409 and "Confirm the renames first." in r.text
    assert r.headers["HX-Retarget"] == f"#version-body-{rip}"
    r = client.post("/films/version", data={"rip_id": rip, "label": "DVD 480p", "confirm": "1"})
    assert r.status_code == 200 and "HX-Retarget" not in r.headers
    assert calls == [(rip, "DVD 480p", False), (rip, "DVD 480p", True)]


def test_list_shows_the_version_label(radarr):
    client, conn, config, fake = radarr
    rip = film_rip(conn, config)
    set_row(conn, rip, state="imported", tmdb_id=137106, title="The Lego Movie", year=2014,
            version_label="DVD 480p", imported_at=NOW)
    assert "second version: DVD 480p" in client.get("/films").text
