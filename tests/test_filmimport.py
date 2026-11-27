import asyncio
import dataclasses
import json
from pathlib import Path

import pytest

from disc_ripper import encodepool, encodes, film_imports, filmimport, jobs, makemkv, presets, video_rips

from .fake_radarr import LEGO, LION_1994, LION_2019, FakeRadarr
from .test_encodepool import FakeSpace, Notifier, sync  # noqa: F401
from .test_videorip_rip import make_services  # noqa: F401
from .test_videorip_scan import setup  # noqa: F401

NOW = "2026-11-22T10:00:00+00:00"


@pytest.fixture(autouse=True)
def instant_polls(monkeypatch):
    monkeypatch.setattr(filmimport, "POLL_SECONDS", 0.0)


def make_rip(conn, config, *, main=0, label="The Lego Movie", disc_label="THE_LEGO_MOVIE_D1", seconds=6000,
             encode=True, preset=1, extras=()):
    """A ripped disc: raw file, one done encode of the main title, and (title, name) extras."""
    rip = jobs.enqueue(conn, "serial:A", "rip_title", {}, uses_drive=True, now="t")
    titles = [dataclasses.asdict(makemkv.Title(number=n, seconds=seconds if n == 0 else 300, size=1000, chapters=1,
                                               source="", output_name=f"t{n}.mkv", segments="", name=""))
              for n in range(1 + len(extras))]
    fp = f"fp{rip}"
    video_rips.save_scan(conn, fp, "dvd", disc_label, {"label": label, "titles": titles}, 120, [], None, NOW)
    folder = config.downloads_dir / str(rip)
    folder.mkdir(parents=True)
    with conn:
        conn.execute("INSERT INTO video_rips (rip_id, fingerprint, state, main_title, created_at, updated_at) "
                     "VALUES (?, ?, 'ripped', ?, ?, ?)", (rip, fp, main, NOW, NOW))
    raw = folder / "title_t00.mkv"
    raw.write_bytes(b"r" * 100)
    video_rips.record_file(conn, rip, 0, raw, "main", NOW)
    eid = None
    if encode:
        eid = add_encode(conn, rip, 0, folder / "enc", f"{label}.mkv", raw, seconds, "main", preset)
    for n, name in extras:
        path = folder / name
        path.write_bytes(b"x" * 50)
        video_rips.record_file(conn, rip, n, path, "extra", NOW)
    return rip, eid


def add_encode(conn, rip, title, folder, name, raw, seconds, role, preset=1, disc_type="dvd"):
    folder.mkdir(parents=True, exist_ok=True)
    out = folder / name
    out.write_bytes(b"e" * 200)
    eid = encodes.create(conn, rip_id=rip, title=title, role=role, source=raw, disc_type=disc_type,
                         source_seconds=seconds, source_bytes=100, source_audio=2, preset_id=preset,
                         preset_name=presets.SEEDS[preset][0], now=NOW)
    encodes.start(conn, eid, NOW)
    encodes.finish(conn, eid, "done", NOW, output=str(out), output_bytes=200)
    return eid


def services_with(config, tmp_path, fake=None):
    services = make_services(config)
    fake = fake or FakeRadarr(tmp_path)
    services.radarr = lambda: fake
    return services, fake


def row_of(conn, rip):
    return film_imports.get(conn, rip)


def import_log(config, rip):
    return (config.config_dir / "logs" / f"import-{rip}.log").read_text(encoding="utf-8")


def test_confident_new_film_imports(config, setup, tmp_path):
    rip, eid = make_rip(setup, config)
    services, fake = services_with(config, tmp_path)
    asyncio.run(filmimport.run_import(services, rip))
    row = row_of(setup, rip)
    assert row["state"] == "imported", row["error"]
    folder = fake.root / "The Lego Movie (2014)"
    assert (folder / "The Lego Movie.mkv").is_file()
    movie = fake.movies[row["movie_id"]]
    assert movie["monitored"] is False and movie["addOptions"] == {"searchForMovie": False}
    assert movie["qualityProfileId"] == 1
    assert row["new_path"] == str(folder / "The Lego Movie.mkv") and row["tmdb_id"] == 137106
    assert (row["title"], row["year"], row["root_folder"], row["encode_id"]) == ("The Lego Movie", 2014, "Movies", eid)
    enc = encodes.get(setup, eid)
    assert enc["imported_path"] == row["new_path"] and enc["imported_at"]
    assert row["imported_at"]
    command = next(iter(fake.commands.values()))
    [entry] = command["files"]
    assert command["importMode"] == "move" and entry["quality"]["quality"]["name"] == "DVD"
    text = import_log(config, rip)
    assert "test-key" not in text
    assert "POST /api/v3/command -> ok" in text and "GET /api/v3/rootfolder -> ok" in text


def test_log_records_failed_calls(config, setup, tmp_path):
    rip, _ = make_rip(setup, config)
    services, fake = services_with(config, tmp_path)
    fake.fail_once.add("command_status")
    asyncio.run(filmimport.run_import(services, rip))
    text = import_log(config, rip)
    assert "GET /api/v3/command/" in text and "didn't answer" in text


def test_unsure_waits_with_candidates(config, setup, tmp_path):
    rip, _ = make_rip(setup, config, label="The Lion King", disc_label="LION_KING", seconds=4000)
    services, fake = services_with(config, tmp_path, FakeRadarr(tmp_path, [LION_1994, LION_2019]))
    asyncio.run(filmimport.run_import(services, rip))
    row = row_of(setup, rip)
    assert row["state"] == "needs_identify"
    cands = json.loads(row["candidates"])
    assert {c["tmdb_id"] for c in cands} == {8587, 420818} and len(cands) <= 5
    assert "add_movie" not in fake.calls


def test_tv_rip_skipped(config, setup, tmp_path):
    rip, _ = make_rip(setup, config, main=None)
    services, fake = services_with(config, tmp_path)
    asyncio.run(filmimport.run_import(services, rip))
    assert row_of(setup, rip)["state"] == "tv_skipped"
    assert fake.calls == []


def test_choose_film_by_tmdb_id(config, setup, tmp_path):
    rip, _ = make_rip(setup, config, label="The Lion King", disc_label="LION_KING", seconds=4000)
    services, fake = services_with(config, tmp_path, FakeRadarr(tmp_path, [LION_1994, LION_2019, LEGO]))
    asyncio.run(filmimport.run_import(services, rip))
    assert row_of(setup, rip)["state"] == "needs_identify"
    assert asyncio.run(filmimport.choose_film(services, rip, "8587")) is None
    row = row_of(setup, rip)
    assert row["state"] == "imported", row["error"]
    assert (row["tmdb_id"], row["year"]) == (8587, 1994)
    assert (fake.root / "The Lion King (1994)" / "The Lion King.mkv").is_file()


def test_choose_film_by_imdb_link_and_bad_ref(config, setup, tmp_path):
    rip, _ = make_rip(setup, config, label="Unknown", disc_label="X", seconds=4000)
    services, fake = services_with(config, tmp_path, FakeRadarr(tmp_path, [LION_1994]))
    asyncio.run(filmimport.run_import(services, rip))
    assert row_of(setup, rip)["state"] == "needs_identify"
    assert asyncio.run(filmimport.choose_film(services, rip, "nonsense")) is not None
    assert asyncio.run(filmimport.choose_film(services, rip, "https://imdb.com/title/tt0110357/")) is None
    assert row_of(setup, rip)["tmdb_id"] == 8587


def test_second_rip_of_same_film_waits(config, setup, tmp_path):
    first, _ = make_rip(setup, config)
    second, _ = make_rip(setup, config)
    services, fake = services_with(config, tmp_path)
    film_imports.ensure(setup, first, NOW)
    film_imports.update(setup, first, NOW, state="importing", tmdb_id=137106)
    asyncio.run(filmimport.run_import(services, second))
    row = row_of(setup, second)
    assert row["state"] == "waiting_other" and "Another rip" in row["message"]
    assert "add_movie" not in fake.calls


def test_existing_file_waits_for_replace_step(config, setup, tmp_path):
    rip, _ = make_rip(setup, config)
    services, fake = services_with(config, tmp_path)
    movie = fake.add_movie(fake.lookup_tmdb(137106), str(fake.root), 1)
    fake.movies[movie["id"]]["hasFile"] = True
    asyncio.run(filmimport.run_import(services, rip))
    row = row_of(setup, rip)
    assert row["state"] == "needs_replace_ok" and "already in Radarr" in row["message"]
    assert "command" not in fake.calls


def test_no_finished_encode_fails(config, setup, tmp_path):
    rip, _ = make_rip(setup, config, encode=False)
    services, fake = services_with(config, tmp_path)
    asyncio.run(filmimport.run_import(services, rip))
    row = row_of(setup, rip)
    assert row["state"] == "failed" and row["error"] == "No finished encode of the film."


def test_radarr_down_mid_import_fails_and_retry_resumes(config, setup, tmp_path):
    rip, eid = make_rip(setup, config)
    services, fake = services_with(config, tmp_path)
    fake.fail_once.add("command")
    asyncio.run(filmimport.run_import(services, rip))
    row = row_of(setup, rip)
    assert row["state"] == "failed" and row["step"] == "import" and "Radarr didn't answer" in row["error"]
    assert fake.calls.count("add_movie") == 1
    assert asyncio.run(filmimport.retry_import(services, rip)) is None
    row = row_of(setup, rip)
    assert row["state"] == "imported", row["error"]
    assert fake.calls.count("add_movie") == 1
    assert fake.movies[row["movie_id"]]["monitored"] is False


def test_retry_after_command_ran_but_poll_failed(config, setup, tmp_path):
    rip, eid = make_rip(setup, config)
    services, fake = services_with(config, tmp_path)
    fake.fail_once.add("command_status")
    asyncio.run(filmimport.run_import(services, rip))
    assert row_of(setup, rip)["state"] == "failed"
    asyncio.run(filmimport.retry_import(services, rip))
    row = row_of(setup, rip)
    assert row["state"] == "imported", row["error"]
    assert fake.calls.count("command") == 1  # the file was already moved: not imported twice
    assert encodes.get(setup, eid)["imported_path"] == row["new_path"]


def test_import_timeout_fails(config, setup, tmp_path, monkeypatch):
    rip, _ = make_rip(setup, config)
    services, fake = services_with(config, tmp_path)
    fake.command_status = lambda cid: "started"
    monkeypatch.setattr(filmimport, "IMPORT_TIMEOUT_SECONDS", 0.05)
    monkeypatch.setattr(filmimport, "POLL_SECONDS", 0.01)
    asyncio.run(filmimport.run_import(services, rip))
    row = row_of(setup, rip)
    assert row["state"] == "failed" and "too long" in row["error"]


def test_one_flow_per_rip_at_a_time(config, setup, tmp_path):
    rip, _ = make_rip(setup, config)
    services, fake = services_with(config, tmp_path)
    fake.block_on = "manual_import_view"

    async def main():
        task = asyncio.create_task(filmimport.run_import(services, rip))
        while not fake.entered.is_set():
            await asyncio.sleep(0.01)
        assert await filmimport.retry_import(services, rip) == filmimport.BUSY
        assert await filmimport.choose_film(services, rip, "137106") == filmimport.BUSY
        fake.release.set()
        await task

    asyncio.run(main())
    assert row_of(setup, rip)["state"] == "imported"
    assert fake.calls.count("command") == 1


def test_extras_copied_into_extras_folder(config, setup, tmp_path):
    rip, _ = make_rip(setup, config, extras=[(1, "title_t01.mkv"), (2, "title_t02.mkv")])
    folder = config.downloads_dir / str(rip)
    add_encode(setup, rip, 2, folder / "enc", "bonus.mkv", folder / "title_t02.mkv", 300, "extra")
    services, fake = services_with(config, tmp_path)
    existing = fake.root / "The Lego Movie (2014)" / "extras"
    existing.mkdir(parents=True)
    (existing / "title_t01.mkv").write_bytes(b"keep")
    asyncio.run(filmimport.run_import(services, rip))
    row = row_of(setup, rip)
    assert row["state"] == "imported", row["error"]
    assert (existing / "title_t01.mkv").read_bytes() == b"keep"  # never overwritten
    renamed = existing / "title_t01 (2).mkv"
    assert renamed.read_bytes() == (folder / "title_t01.mkv").read_bytes()  # a clashing name gets " (2)"
    assert (existing / "bonus.mkv").read_bytes() == b"e" * 200  # the extra's encode, not its raw
    assert not (existing / "title_t02.mkv").exists()
    assert (folder / "title_t01.mkv").exists()  # copied: the source stays
    assert json.loads(row["extras"]) == [str(renamed), str(existing / "bonus.mkv")]  # only ours
    assert "already taken" in import_log(config, rip)


def test_extras_step_resumes_without_copying_twice(config, setup, tmp_path):
    rip, _ = make_rip(setup, config, extras=[(1, "title_t01.mkv"), (2, "title_t02.mkv")])
    services, fake = services_with(config, tmp_path)
    asyncio.run(filmimport.run_import(services, rip))
    extras_dir = fake.root / "The Lego Movie (2014)" / "extras"
    first = sorted(p.name for p in extras_dir.iterdir())
    # As if the step had been interrupted after copying and runs again on resume.
    film_imports.update(setup, rip, NOW, state="failed", step="extras")
    assert asyncio.run(filmimport.retry_import(services, rip)) is None
    assert sorted(p.name for p in extras_dir.iterdir()) == first == ["title_t01.mkv", "title_t02.mkv"]


def test_encode_done_triggers_import(config, setup, tmp_path):
    rip, eid = make_rip(setup, config)
    services, fake = services_with(config, tmp_path)

    async def main():
        await services.encode_done(eid)
        await asyncio.gather(*services._import_tasks)
        await services.encode_done(eid)  # an imported rip is left alone
        assert not services._import_tasks

    asyncio.run(main())
    assert row_of(setup, rip)["state"] == "imported"
    assert fake.calls.count("command") == 1


def test_extra_encode_without_a_main_encode_does_not_import(config, setup, tmp_path):
    rip, _ = make_rip(setup, config, extras=[(1, "title_t01.mkv")], encode=False)
    folder = config.downloads_dir / str(rip)
    extra = add_encode(setup, rip, 1, folder / "enc", "x.mkv", folder / "title_t01.mkv", 300, "extra")
    services, fake = services_with(config, tmp_path)
    asyncio.run(services.encode_done(extra))
    assert row_of(setup, rip) is None and not services._import_tasks


def test_no_radarr_configured_does_nothing(config, setup):
    rip, eid = make_rip(setup, config)
    services = make_services(config)
    assert services.radarr() is None
    asyncio.run(services.encode_done(eid))
    asyncio.run(filmimport.run_import(services, rip))
    assert row_of(setup, rip) is None


def test_radarr_built_from_settings(config, setup):
    services = make_services(config)
    with setup:
        setup.execute("INSERT INTO settings (key, value) VALUES ('radarr_url', '\"http://r:7878\"')")
        setup.execute("INSERT INTO settings (key, value) VALUES ('radarr_api_key', '\"test-key\"')")
    assert services.radarr().base == "http://r:7878"


class Hook:
    def __init__(self, fail=False):
        self.seen, self.fail = [], fail

    async def encode_done(self, encode_id):
        self.seen.append(encode_id)
        if self.fail:
            raise RuntimeError("boom")


@sync
async def test_encode_pool_tells_services_when_done(config, setup):
    hook = Hook()
    pool = encodepool.EncodePool(config, Notifier(), FakeSpace(), services=hook)
    await pool._finish(5, "done", None)
    await pool._finish(6, "failed", "x")
    await pool._finish(7, "cancelled", None)
    await pool._finish(8, "interrupted", None)
    assert hook.seen == [5, 6, 7]


@sync
async def test_encode_pool_survives_failing_hook(config, setup):
    hook = Hook(fail=True)
    pool = encodepool.EncodePool(config, Notifier(), FakeSpace(), services=hook)
    await pool._finish(5, "done", None)
    assert hook.seen == [5]


def _stub_importing(setup, rip):
    film_imports.ensure(setup, rip, NOW)
    film_imports.update(setup, rip, NOW, state="importing", tmdb_id=137106)


def test_waiting_rip_resumes_after_first_finishes(config, setup, tmp_path):
    first, _ = make_rip(setup, config)
    second, _ = make_rip(setup, config)
    services, fake = services_with(config, tmp_path)
    _stub_importing(setup, first)

    async def main():
        await filmimport.run_import(services, second)
        assert row_of(setup, second)["state"] == "waiting_other"
        film_imports.update(setup, first, NOW, state="failed", step="identify", error="x")
        assert await filmimport.retry_import(services, first) is None  # imports, then wakes the second
        while services._import_tasks:
            await asyncio.gather(*services._import_tasks)

    asyncio.run(main())
    assert row_of(setup, first)["state"] == "imported"
    row = row_of(setup, second)
    assert row["state"] == "needs_replace_ok", row["error"]  # the step-4 placeholder: the film now has a file


def test_retry_accepts_waiting_rip(config, setup, tmp_path):
    first, _ = make_rip(setup, config)
    second, _ = make_rip(setup, config)
    services, fake = services_with(config, tmp_path)
    _stub_importing(setup, first)
    asyncio.run(filmimport.run_import(services, second))
    film_imports.update(setup, first, NOW, state="undone")
    assert asyncio.run(filmimport.retry_import(services, second)) is None
    assert row_of(setup, second)["state"] == "imported"


def test_retry_resuming_at_replace_loads_movie(config, setup, tmp_path):
    rip, _ = make_rip(setup, config)
    services, fake = services_with(config, tmp_path)
    movie = fake.add_movie(fake.lookup_tmdb(137106), str(fake.root), 1)
    fake.movies[movie["id"]]["hasFile"] = True
    film_imports.ensure(setup, rip, NOW)
    film_imports.update(setup, rip, NOW, state="failed", step="replace", tmdb_id=137106, movie_id=movie["id"],
                        error="x")
    asyncio.run(filmimport.retry_import(services, rip))
    assert row_of(setup, rip)["state"] == "needs_replace_ok"


def test_choose_film_bad_ref_creates_no_row(config, setup, tmp_path):
    rip, _ = make_rip(setup, config)
    tv, _ = make_rip(setup, config, main=None)
    services, fake = services_with(config, tmp_path)
    assert "IMDb" in asyncio.run(filmimport.choose_film(services, rip, "nonsense"))
    assert asyncio.run(filmimport.choose_film(services, rip, "999999")) is not None  # Radarr does not know it
    assert asyncio.run(filmimport.choose_film(services, tv, "137106")) is not None
    assert row_of(setup, rip) is None and row_of(setup, tv) is None


def test_retry_waits_while_other_rip_imports_same_film(config, setup, tmp_path):
    first, _ = make_rip(setup, config)
    second, _ = make_rip(setup, config)
    services, fake = services_with(config, tmp_path)
    _stub_importing(setup, first)
    film_imports.ensure(setup, second, NOW)
    film_imports.update(setup, second, NOW, state="failed", step="add", tmdb_id=137106, error="x")
    message = "Another rip of this film is being imported"
    assert asyncio.run(filmimport.retry_import(services, second)) == message
    row = row_of(setup, second)
    assert row["state"] == "waiting_other" and row["message"] == message
    assert "add_movie" not in fake.calls and fake.movies == {}


def test_radarr_quality_follows_the_encodes_preset(config, setup, tmp_path):
    rip, eid = make_rip(setup, config, preset=3)  # Copy only
    setup.execute("UPDATE encodes SET disc_type = 'bluray' WHERE id = ?", (eid,))
    setup.commit()
    services, fake = services_with(config, tmp_path)
    asyncio.run(filmimport.run_import(services, rip))
    assert row_of(setup, rip)["state"] == "imported"
    [entry] = next(iter(fake.commands.values()))["files"]
    assert entry["quality"]["quality"]["name"] == "Remux-1080p"
    assert "(Copy only)" in import_log(config, rip)


def test_import_waits_until_the_disc_is_ripped_and_encoded(config, setup, tmp_path):
    """The main title's encode can finish while extras are still ripping or encoding (the
    Hunger Games run): the import must wait, or the last extra is missed and its folder deleted."""
    rip, eid = make_rip(setup, config, extras=[(1, "title_t01.mkv")])
    folder = config.downloads_dir / str(rip)
    with setup:
        setup.execute("UPDATE video_rips SET state = 'ripping' WHERE rip_id = ?", (rip,))
    services, fake = services_with(config, tmp_path)

    async def settle():
        await asyncio.gather(*services._import_tasks)

    async def main():
        await services.encode_done(eid)  # the main encode finished first: too early
        await settle()
        assert row_of(setup, rip) is None
        with setup:
            setup.execute("UPDATE video_rips SET state = 'ripped' WHERE rip_id = ?", (rip,))
        queued = encodes.create(setup, rip_id=rip, title=1, role="extra", source=folder / "title_t01.mkv",
                                disc_type="dvd", source_seconds=300, source_bytes=50, source_audio=2,
                                preset_id=1, preset_name="Standard", now=NOW)
        await filmimport.maybe_start(services, rip)  # ripped, but an extra's encode is still queued
        await settle()
        assert row_of(setup, rip) is None
        encodes.start(setup, queued, NOW)
        out = folder / "enc" / "extra.mkv"
        out.write_bytes(b"x" * 20)
        encodes.finish(setup, queued, "done", NOW, output=str(out), output_bytes=20)
        await services.encode_done(queued)  # the last encode of the disc: now it imports
        await settle()

    asyncio.run(main())
    row = row_of(setup, rip)
    assert row["state"] == "imported", row["error"]
    assert [Path(p).name for p in json.loads(row["extras"])] == ["extra.mkv"]


def _extra_encode(setup, rip, state, error=None):
    """An extra's encode that ends in `state` (queued stays queued)."""
    src = Path(json.loads(setup.execute("SELECT files FROM video_rips WHERE rip_id = ?", (rip,)).fetchone()[0])["1"]["path"])
    eid = encodes.create(setup, rip_id=rip, title=1, role="extra", source=src, disc_type="dvd", source_seconds=300,
                         source_bytes=50, source_audio=2, preset_id=1, preset_name="Standard", now=NOW)
    if state != "queued":
        encodes.start(setup, eid, NOW)
        if state != "running":
            encodes.finish(setup, eid, state, NOW, error="boom" if state == "failed" else None)
    return eid


def _end_extra_through_pool(config, setup, services, rip, state):
    eid = _extra_encode(setup, rip, "running")

    async def main():
        pool = encodepool.EncodePool(config, Notifier(), FakeSpace(), services=services)
        await pool._finish(eid, state, "boom" if state == "failed" else None)
        await asyncio.gather(*services._import_tasks)

    asyncio.run(main())


def test_failed_last_encode_still_imports(config, setup, tmp_path):
    """The extra's encode is the disc's last; when it fails the pool still tells the services (the
    old code only told them about done encodes, so the film never imported)."""
    rip, _ = make_rip(setup, config, extras=[(1, "title_t01.mkv")])
    with setup:
        setup.execute("UPDATE video_rips SET import_anyway = 1 WHERE rip_id = ?", (rip,))
    services, fake = services_with(config, tmp_path)
    _end_extra_through_pool(config, setup, services, rip, "failed")
    assert row_of(setup, rip)["state"] == "imported"
    assert fake.calls.count("command") == 1


def test_cancelled_last_encode_still_imports(config, setup, tmp_path):
    rip, _ = make_rip(setup, config, extras=[(1, "title_t01.mkv")])
    services, fake = services_with(config, tmp_path)
    _end_extra_through_pool(config, setup, services, rip, "cancelled")
    assert row_of(setup, rip)["state"] == "imported"


def test_sweep_ready_imports_a_stuck_rip(config, setup, tmp_path):
    ready, _ = make_rip(setup, config)
    not_ready, _ = make_rip(setup, config, extras=[(1, "title_t01.mkv")])
    _extra_encode(setup, not_ready, "queued")
    services, fake = services_with(config, tmp_path)

    async def main():
        await filmimport.sweep_ready(services)
        await asyncio.gather(*services._import_tasks)

    asyncio.run(main())
    assert row_of(setup, ready)["state"] == "imported"
    assert row_of(setup, not_ready) is None


def _radarr_on(conn):
    from disc_ripper import settings
    settings.save(conn, {"radarr_url": "http://radarr.test", "radarr_api_key": "test-key"})


def test_failed_title_blocks_until_import_anyway(config, setup, tmp_path):
    from disc_ripper.web import films_routes
    _radarr_on(setup)
    rip, _ = make_rip(setup, config, extras=[(1, "title_t01.mkv")])
    _extra_encode(setup, rip, "failed")
    services, fake = services_with(config, tmp_path)

    async def sweep():
        await filmimport.sweep_ready(services)
        await asyncio.gather(*services._import_tasks)

    asyncio.run(sweep())
    assert row_of(setup, rip) is None
    page = films_routes.render_films(setup)
    assert "Title 1's encode failed. Retry it below, or import without it." in page
    assert "/films/import-anyway" in page and "Import anyway" in page

    async def anyway():
        await filmimport.import_anyway(services, rip)
        await asyncio.gather(*services._import_tasks)

    asyncio.run(anyway())
    assert row_of(setup, rip)["state"] == "imported"
    assert "Import anyway" not in films_routes.render_films(setup)


def test_pending_retry_blocks_import(config, setup, tmp_path):
    rip, _ = make_rip(setup, config)
    services, fake = services_with(config, tmp_path)
    services._retry_rips[99] = rip  # an automatic retry of one of the rip's titles is waiting
    assert services.retry_pending(rip) and not services.retry_pending(rip + 1)
    assert not filmimport.ready_to_import(setup, rip, services.retry_pending)

    async def main():
        await filmimport.sweep_ready(services)
        assert not services._import_tasks
        services._retry_rips.clear()
        await filmimport.sweep_ready(services)
        await asyncio.gather(*services._import_tasks)

    asyncio.run(main())
    assert row_of(setup, rip)["state"] == "imported"


def test_cleanup_postponed_while_disc_has_work(config, setup, tmp_path):
    from datetime import datetime, timezone
    rip, _ = make_rip(setup, config)
    services, fake = services_with(config, tmp_path)
    asyncio.run(filmimport.run_import(services, rip))
    assert row_of(setup, rip)["state"] == "imported"
    job = jobs.enqueue(setup, "serial:A", "rip_title", {"rip_id": rip, "title": 1}, uses_drive=True, now=NOW)
    folder = config.downloads_dir / str(rip)
    later = datetime.now(timezone.utc).replace(year=2099)  # no Jellyfin: 24 h are long past

    asyncio.run(filmimport.confirm_and_clean(services, later))
    assert folder.exists() and row_of(setup, rip)["state"] == "imported"
    assert "clean-up postponed: the disc still has work" in import_log(config, rip)
    with setup:
        setup.execute("UPDATE jobs SET state = 'cancelled' WHERE id = ?", (job,))
    asyncio.run(filmimport.confirm_and_clean(services, later))
    assert not folder.exists() and row_of(setup, rip)["state"] == "in_jellyfin"


def _rip_attempt(setup, rip, title, state):
    job = jobs.enqueue(setup, "serial:A", "rip_title", {"rip_id": rip, "title": title}, uses_drive=True, now=NOW)
    with setup:
        setup.execute("UPDATE jobs SET state = ? WHERE id = ?", (state, job))
    return job


def test_failed_rip_title_blocks_until_import_anyway(config, setup, tmp_path):
    from disc_ripper.web import films_routes
    _radarr_on(setup)
    rip, _ = make_rip(setup, config)
    job = _rip_attempt(setup, rip, 1, "failed")  # an extra that never ripped: no encode for it
    services, fake = services_with(config, tmp_path)

    async def sweep():
        await filmimport.sweep_ready(services)
        await asyncio.gather(*services._import_tasks)

    asyncio.run(sweep())
    assert row_of(setup, rip) is None
    assert "Title 1 didn't rip. Retry it on the drive's card, or import without it." in films_routes.render_films(setup)
    with setup:  # a cancelled later attempt is the owner's choice
        setup.execute("UPDATE jobs SET state = 'cancelled' WHERE id = ?", (job,))
    assert filmimport.failed_title(setup, rip) is None
    with setup:
        setup.execute("UPDATE jobs SET state = 'failed' WHERE id = ?", (job,))

    async def anyway():
        await filmimport.import_anyway(services, rip)
        await asyncio.gather(*services._import_tasks)

    asyncio.run(anyway())
    assert row_of(setup, rip)["state"] == "imported"


def test_cancelled_rip_attempt_does_not_block(config, setup, tmp_path):
    rip, _ = make_rip(setup, config)
    _rip_attempt(setup, rip, 1, "cancelled")
    assert filmimport.ready_to_import(setup, rip)


def test_cleanup_guard_ignores_queued_jobs_without_a_disc(config, setup, tmp_path):
    rip, _ = make_rip(setup, config)
    _rip_attempt(setup, rip, 1, "queued")
    assert filmimport._disc_has_work(setup, rip)  # serial:A still holds its disc
    from disc_ripper import drives
    drives.set_media(setup, "serial:A", "empty", None, "", "t9")
    assert not filmimport._disc_has_work(setup, rip)  # taken out while the app was down
    with setup:
        setup.execute("UPDATE jobs SET state = 'running'")
    assert filmimport._disc_has_work(setup, rip)


def test_import_with_invalid_preset_fails_clearly(config, setup, tmp_path):
    rip, eid = make_rip(setup, config)
    with setup:
        setup.execute("UPDATE encodes SET preset_settings = ? WHERE id = ?", ('{"engine": "nope"}', eid))
    services, fake = services_with(config, tmp_path)
    asyncio.run(filmimport.run_import(services, rip))
    row = row_of(setup, rip)
    assert row["state"] == "failed"
    assert "The encode's preset settings are no longer valid:" in row["error"]


def test_interrupted_extra_blocks_import_until_import_anyway(config, setup, tmp_path):
    """An extra's encode that gave up after repeated restarts stays interrupted: it must not be lost silently."""
    from disc_ripper.web import films_routes
    _radarr_on(setup)
    rip, _ = make_rip(setup, config, extras=[(1, "title_t01.mkv")])
    eid = _extra_encode(setup, rip, "running")
    with setup:
        setup.execute("UPDATE encodes SET attempts = ? WHERE id = ?", (encodes.MAX_ATTEMPTS, eid))
    encodes.mark_interrupted(setup, NOW)
    encodes.requeue_interrupted(setup, NOW)  # at the limit: it stays interrupted
    assert encodes.get(setup, eid)["state"] == "interrupted"
    assert filmimport.failed_title(setup, rip) == (1, "encode")
    assert filmimport._disc_has_work(setup, rip)
    services, fake = services_with(config, tmp_path)

    async def sweep():
        await filmimport.sweep_ready(services)
        await asyncio.gather(*services._import_tasks)

    asyncio.run(sweep())
    assert row_of(setup, rip) is None
    page = films_routes.render_films(setup)
    assert "Title 1's encode was interrupted. Retry it below, or import without it." in page

    async def anyway():
        await filmimport.import_anyway(services, rip)
        await asyncio.gather(*services._import_tasks)

    asyncio.run(anyway())
    assert row_of(setup, rip)["state"] == "imported"


def test_sweep_ready_skips_rips_whose_folder_was_deleted(config, setup, tmp_path):
    import shutil
    rip, _ = make_rip(setup, config)
    shutil.rmtree(config.downloads_dir / str(rip))
    services, fake = services_with(config, tmp_path)

    async def sweep():
        await filmimport.sweep_ready(services)
        await asyncio.gather(*services._import_tasks)

    asyncio.run(sweep())
    assert row_of(setup, rip) is None and not services._import_tasks


def test_import_anyway_banner_needs_radarr(config, setup):
    from disc_ripper.web import films_routes
    rip, _ = make_rip(setup, config, extras=[(1, "title_t01.mkv")])
    _extra_encode(setup, rip, "failed")
    assert "Import anyway" not in films_routes.render_films(setup)
    _radarr_on(setup)
    assert "Import anyway" in films_routes.render_films(setup)


# -- automatic retry when Radarr was unreachable (B5) ----------------------------------------


def _later(row, minutes):
    from datetime import datetime, timedelta
    return datetime.fromisoformat(row["updated_at"]) + timedelta(minutes=minutes)


def test_unreachable_failure_plans_one_automatic_retry(config, setup, tmp_path):
    rip, _ = make_rip(setup, config)
    services, fake = services_with(config, tmp_path)
    fake.fail_once.add("command")
    asyncio.run(filmimport.run_import(services, rip))
    row = row_of(setup, rip)
    assert row["state"] == "failed" and row["auto_retried"] == 1
    assert "Radarr was unreachable; retrying automatically at " in row["error"]


def test_other_failures_are_not_retried_automatically(config, setup, tmp_path):
    rip, _ = make_rip(setup, config, encode=False)
    services, fake = services_with(config, tmp_path)
    asyncio.run(filmimport.run_import(services, rip))
    row = row_of(setup, rip)
    assert row["state"] == "failed" and row["auto_retried"] == 0
    assert "retrying automatically" not in row["error"]


def test_sweep_retries_once_after_five_minutes_and_resets_on_success(config, setup, tmp_path):
    async def go():
        rip, _ = make_rip(setup, config)
        services, fake = services_with(config, tmp_path)
        fake.fail_once.add("command")
        await filmimport.run_import(services, rip)
        row = row_of(setup, rip)
        await filmimport.sweep_ready(services, now=_later(row, 4))  # not due yet
        await asyncio.gather(*services._import_tasks)
        assert row_of(setup, rip)["state"] == "failed"
        await filmimport.sweep_ready(services, now=_later(row, 5))
        await asyncio.gather(*services._import_tasks)
        done = row_of(setup, rip)
        assert done["state"] == "imported", done["error"]
        assert done["auto_retried"] == 0

    asyncio.run(go())


def test_second_unreachable_failure_is_not_retried_again(config, setup, tmp_path):
    async def go():
        rip, _ = make_rip(setup, config)
        services, fake = services_with(config, tmp_path)
        fake.fail_once.add("command")
        await filmimport.run_import(services, rip)
        row = row_of(setup, rip)
        fake.fail_once.add("command_status")
        fake.fail_once.add("command")
        await filmimport.sweep_ready(services, now=_later(row, 6))
        await asyncio.gather(*services._import_tasks)
        again = row_of(setup, rip)
        assert again["state"] == "failed" and again["auto_retried"] == 2
        assert "retrying automatically" not in again["error"]
        calls = len(fake.calls)
        await filmimport.sweep_ready(services, now=_later(again, 60))
        await asyncio.gather(*services._import_tasks)
        assert len(fake.calls) == calls

    asyncio.run(go())


def test_manual_retry_resets_the_automatic_retry(config, setup, tmp_path):
    async def go():
        rip, _ = make_rip(setup, config)
        services, fake = services_with(config, tmp_path)
        fake.fail_once.add("command")
        await filmimport.run_import(services, rip)
        fake.fail_once.add("command")
        assert await filmimport.retry_import(services, rip) is None  # fails again; a new streak
        assert row_of(setup, rip)["auto_retried"] == 1
        assert await filmimport.retry_import(services, rip) is None
        assert row_of(setup, rip)["auto_retried"] == 0

    asyncio.run(go())


def _fail_unreachable(config, setup, tmp_path):
    rip, _ = make_rip(setup, config)
    services, fake = services_with(config, tmp_path)
    fake.fail_once.add("command")
    asyncio.run(filmimport.run_import(services, rip))
    return rip, services, fake


def test_choose_film_resets_the_automatic_retry(config, setup, tmp_path):
    rip, services, fake = _fail_unreachable(config, setup, tmp_path)
    assert row_of(setup, rip)["auto_retried"] == 1
    with setup:
        setup.execute("UPDATE film_imports SET state = 'needs_identify' WHERE rip_id = ?", (rip,))
    assert asyncio.run(filmimport.choose_film(services, rip, "137106")) is None
    row = row_of(setup, rip)
    assert row["auto_retried"] == 0 and row["retry_due_at"] is None


def test_undo_resets_the_automatic_retry(config, setup, tmp_path):
    from disc_ripper import filmundo
    rip, _ = make_rip(setup, config)
    services, fake = services_with(config, tmp_path)
    asyncio.run(filmimport.run_import(services, rip))
    assert row_of(setup, rip)["state"] == "imported"
    with setup:
        setup.execute("UPDATE film_imports SET auto_retried = 2 WHERE rip_id = ?", (rip,))
    asyncio.run(filmundo.undo(services, rip))
    assert row_of(setup, rip)["auto_retried"] == 0


def test_automatic_retry_does_nothing_unless_planned(config, setup, tmp_path):
    rip, services, fake = _fail_unreachable(config, setup, tmp_path)
    with setup:
        setup.execute("UPDATE film_imports SET auto_retried = 0 WHERE rip_id = ?", (rip,))
    assert asyncio.run(filmimport.retry_import(services, rip, automatic=True)) == "Nothing to retry."
    assert row_of(setup, rip)["state"] == "failed"


def test_due_time_is_not_pushed_back_by_other_updates(config, setup, tmp_path):
    rip, services, fake = _fail_unreachable(config, setup, tmp_path)

    async def go():
        row = row_of(setup, rip)
        film_imports.update(setup, rip, "2999-01-01T00:00:00+00:00", message="refused")
        await filmimport.sweep_ready(services, now=_later(row, 6))
        await asyncio.gather(*services._import_tasks)
        assert row_of(setup, rip)["state"] == "imported"

    asyncio.run(go())


def test_sweep_does_not_queue_the_same_retry_twice(config, setup, tmp_path):
    rip, services, fake = _fail_unreachable(config, setup, tmp_path)

    async def go():
        row = row_of(setup, rip)
        calls = []
        real = filmimport.retry_import

        async def slow(services, rip_id, **kw):
            calls.append(rip_id)
            await asyncio.sleep(0.05)
            return await real(services, rip_id, **kw)

        filmimport.retry_import, saved = slow, real
        try:
            for _ in range(3):
                await filmimport.sweep_ready(services, now=_later(row, 6))
            await asyncio.gather(*services._import_tasks)
        finally:
            filmimport.retry_import = saved
        assert calls == [rip]
        assert not services._auto_retrying

    asyncio.run(go())


def test_no_automatic_retry_when_the_folder_is_gone(config, setup, tmp_path):
    rip, services, fake = _fail_unreachable(config, setup, tmp_path)

    async def go():
        import shutil
        row = row_of(setup, rip)
        shutil.rmtree(config.downloads_dir / str(rip))
        await filmimport.sweep_ready(services, now=_later(row, 6))
        await asyncio.gather(*services._import_tasks)
        assert row_of(setup, rip)["state"] == "failed"

    asyncio.run(go())
