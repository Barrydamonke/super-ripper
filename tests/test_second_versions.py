import asyncio
import json
import shutil
from pathlib import Path

import pytest

from disc_ripper import encodes, film_imports, filmimport, filmundo, versions

from .fake_radarr import LEGO, FakeRadarr  # noqa: F401
from .test_discord_events import configure, drive, make, texts
from .test_encodepool import FakeSpace, Notifier, sync  # noqa: F401
from .test_filmimport import NOW, make_rip, row_of, services_with
from .test_filmimport_cleanup import FakeJellyfin, at, confirm
from .test_filmimport_replace import probe, run, seed
from .test_videorip_rip import make_services  # noqa: F401
from .test_videorip_scan import setup  # noqa: F401

FOLDER = "The Lego Movie (2014)"
GOOD = f"{FOLDER} - Bluray-1080p.mkv"


@pytest.fixture(autouse=True)
def instant_polls(monkeypatch):
    monkeypatch.setattr(filmimport, "POLL_SECONDS", 0.0)


def waiting(config, setup, tmp_path, monkeypatch, name=GOOD, extras=(), **seed_args):
    """A rip waiting on needs_replace_ok for a film that already has a file called `name`."""
    probe(monkeypatch)
    rip, eid = make_rip(setup, config, extras=extras)
    services, fake = services_with(config, tmp_path)
    movie, old = seed(fake, LEGO, name=name, **seed_args)
    run(services, rip)
    assert row_of(setup, rip)["state"] == "needs_replace_ok"
    return rip, eid, services, fake, movie, old


def add(services, rip, label="DVD 480p", confirm_renames=False):
    return asyncio.run(filmimport.add_version(services, rip, label, confirm_renames))


def test_migration_adds_version_label(setup):
    assert "version_label" in {r[1] for r in setup.execute("PRAGMA table_info(film_imports)")}


def test_preview_eligible(config, setup, tmp_path, monkeypatch):
    rip, eid, services, fake, movie, old = waiting(config, setup, tmp_path, monkeypatch)
    p = asyncio.run(filmimport.version_preview(services, rip))
    assert p["folder"] == FOLDER and p["file"] == GOOD and p["eligible"] is True and p["renames"] == []
    assert p["suggested"] == "DVD 480p" and p["labels"] == ["Bluray-1080p"]
    assert p["default"] == "Bluray-1080p"  # the 1080p one still wins over the new 480p one


def test_preview_not_eligible_lists_renames(config, setup, tmp_path, monkeypatch):
    rip, eid, services, fake, movie, old = waiting(config, setup, tmp_path, monkeypatch, name="Old.mkv",
                                                   folder="Lego")
    p = asyncio.run(filmimport.version_preview(services, rip))
    assert p["eligible"] is False and p["folder"] == "Lego"
    assert p["renames"] == [{"old": "Lego", "new": FOLDER}, {"old": "Old.mkv", "new": f"{FOLDER} - Bluray.mkv"}]
    assert p["labels"] == ["Bluray"] and p["default"] == "DVD 480p"  # a resolution name beats "Bluray"
    assert old.is_file() and not fake.commands  # a preview changes nothing


def test_preview_refused_unless_waiting(config, setup, tmp_path, monkeypatch):
    rip, eid, services, fake, movie, old = waiting(config, setup, tmp_path, monkeypatch)
    film_imports.update(setup, rip, NOW, state="imported")
    assert "error" in asyncio.run(filmimport.version_preview(services, rip))


def test_add_version_places_the_file_and_leaves_radarr_alone(config, setup, tmp_path, monkeypatch):
    rip, eid, services, fake, movie, old = waiting(config, setup, tmp_path, monkeypatch)
    output = Path(encodes.get(setup, eid)["output"])
    calls_before = len(fake.calls)
    assert add(services, rip) is None
    row = row_of(setup, rip)
    target = Path(movie["path"]) / f"{FOLDER} - DVD 480p.mkv"
    assert row["state"] == "imported" and row["version_label"] == "DVD 480p", row["error"]
    assert row["new_path"] == str(target) and target.read_bytes() == b"e" * 200 and row["step"] == "done"
    assert row["imported_at"] and not output.exists()
    assert old.is_file() and old.read_bytes() == b"o" * 90
    assert not list(Path(movie["path"]).glob("*.partial")) and not list(Path(movie["path"]).glob(".*"))
    assert fake.commands == {}  # no ManualImport, no rename
    assert not {"update_movie", "delete_movie", "manual_import_view", "command"} & set(fake.calls[calls_before:])
    assert encodes.get(setup, eid)["imported_path"] == str(target)


def test_add_version_refused_unless_waiting(config, setup, tmp_path, monkeypatch):
    rip, eid, services, fake, movie, old = waiting(config, setup, tmp_path, monkeypatch)
    film_imports.update(setup, rip, NOW, state="failed")
    assert add(services, rip) and row_of(setup, rip)["state"] == "failed"


@pytest.mark.parametrize("label", ["", "a/b", "x" * 61, " lead"])
def test_add_version_label_errors(config, setup, tmp_path, monkeypatch, label):
    rip, eid, services, fake, movie, old = waiting(config, setup, tmp_path, monkeypatch)
    assert add(services, rip, label) == versions.check_label(label)
    assert row_of(setup, rip)["state"] == "needs_replace_ok" and Path(encodes.get(setup, eid)["output"]).is_file()


def test_add_version_name_clash(config, setup, tmp_path, monkeypatch):
    rip, eid, services, fake, movie, old = waiting(config, setup, tmp_path, monkeypatch)
    clash = Path(movie["path"]) / f"{FOLDER} - DVD 480p.mkv"
    clash.write_bytes(b"c")
    assert "already" in add(services, rip)
    assert clash.read_bytes() == b"c" and row_of(setup, rip)["state"] == "needs_replace_ok"


def test_not_eligible_needs_confirmation(config, setup, tmp_path, monkeypatch):
    rip, eid, services, fake, movie, old = waiting(config, setup, tmp_path, monkeypatch, name="Old.mkv")
    assert add(services, rip) == "Confirm the renames first."
    assert old.is_file() and not fake.commands and row_of(setup, rip)["state"] == "needs_replace_ok"


def test_confirmed_renames_run_then_the_file_is_placed(config, setup, tmp_path, monkeypatch):
    rip, eid, services, fake, movie, old = waiting(config, setup, tmp_path, monkeypatch, name="Old.mkv",
                                                   folder="Lego")
    assert add(services, rip, "DVD 480p", True) is None
    row = row_of(setup, rip)
    folder = fake.root / FOLDER
    assert row["state"] == "imported", row["error"]
    assert fake.movies[movie["id"]]["path"] == str(folder)
    assert (folder / f"{FOLDER} - Bluray.mkv").read_bytes() == b"o" * 90
    assert row["new_path"] == str(folder / f"{FOLDER} - DVD 480p.mkv") and Path(row["new_path"]).is_file()
    assert [c["name"] for c in fake.commands.values()] == ["RenameFiles"]


def test_still_not_eligible_after_renames_names_the_setting(config, setup, tmp_path, monkeypatch):
    rip, eid, services, fake, movie, old = waiting(config, setup, tmp_path, monkeypatch, name="Old.mkv")
    fake.rename_format = "{folder}"
    error = add(services, rip, "DVD 480p", True)
    assert "Standard Movie Format" in error
    row = row_of(setup, rip)
    assert row["state"] == "needs_replace_ok" and not row["version_label"]
    assert Path(encodes.get(setup, eid)["output"]).is_file()


def test_extras_go_to_the_extras_folder_and_existing_ones_are_not_ours(config, setup, tmp_path, monkeypatch):
    rip, eid, services, fake, movie, old = waiting(config, setup, tmp_path, monkeypatch,
                                                   extras=[(1, "extra.mkv"), (2, "other.mkv")])
    extras = Path(movie["path"]) / "extras"
    extras.mkdir()
    (extras / "other.mkv").write_bytes(b"x" * 50)  # the film's own extra, same size
    assert add(services, rip) is None
    mine = [Path(p) for p in json.loads(row_of(setup, rip)["extras"])]
    assert [p.name for p in mine] == ["extra.mkv"] and mine[0].parent == extras
    assert (extras / "other.mkv").is_file()


def test_add_version_triggers_a_jellyfin_refresh(config, setup, tmp_path, monkeypatch):
    rip, eid, services, fake, movie, old = waiting(config, setup, tmp_path, monkeypatch)
    triggered = []
    services.jellyfin = lambda: object()
    services.refresher.trigger = lambda: triggered.append(1)
    assert add(services, rip) is None and triggered == [1]


def test_failure_in_radarr_returns_to_waiting(config, setup, tmp_path, monkeypatch):
    rip, eid, services, fake, movie, old = waiting(config, setup, tmp_path, monkeypatch)
    fake.fail_once.add("movie")
    assert "Radarr" in add(services, rip)
    row = row_of(setup, rip)
    assert row["state"] == "needs_replace_ok" and Path(encodes.get(setup, eid)["output"]).is_file()
    assert add(services, rip) is None  # and it can be tried again


def test_discord_text(config, setup):
    configure(config)
    services, sent = make(config)
    rip, _ = make_rip(setup, config)
    film_imports.ensure(setup, rip, NOW)
    film_imports.update(setup, rip, NOW, state="imported", title="Heat", year=1995, imported_at=NOW,
                        version_label="DVD 480p")

    async def go(s):
        s.film_event(setup, rip)

    drive(services, go)
    assert texts(sent) == ["✅ Added a second version of Heat (1995): DVD 480p"]


def test_clean_up_confirms_a_version_by_its_file(config, setup, tmp_path, monkeypatch):
    rip, eid, services, fake, movie, old = waiting(config, setup, tmp_path, monkeypatch)
    assert add(services, rip) is None
    row = row_of(setup, rip)
    new = Path(row["new_path"])
    services.jellyfin = lambda: FakeJellyfin([("/media/x/" + new.name, new.stat().st_size)])
    confirm(services, at(row, 0.1))
    assert row_of(setup, rip)["state"] == "in_jellyfin" and new.is_file() and old.is_file()
    assert not (config.downloads_dir / str(rip)).exists()


def test_undo_restores_the_file_and_leaves_radarr(config, setup, tmp_path, monkeypatch):
    rip, eid, services, fake, movie, old = waiting(config, setup, tmp_path, monkeypatch,
                                                   extras=[(1, "extra.mkv")])
    output = Path(encodes.get(setup, eid)["output"])
    assert add(services, rip) is None
    row = row_of(setup, rip)
    extras = [Path(p) for p in json.loads(row["extras"])]
    assert extras and all(p.is_file() for p in extras)
    calls = len(fake.calls)
    assert asyncio.run(filmundo.undo(services, rip)) == "Undone."
    after = row_of(setup, rip)
    assert after["state"] == "needs_identify" and after["version_label"] is None and after["new_path"] is None
    assert output.read_bytes() == b"e" * 200 and not Path(row["new_path"]).exists()
    assert not any(p.exists() for p in extras) and not (Path(movie["path"]) / "extras").exists()
    assert old.read_bytes() == b"o" * 90
    assert fake.commands == {} and not {"command", "update_movie", "delete_movie"} & set(fake.calls[calls:])
    assert fake.movies[movie["id"]]["movieFile"]["path"] == str(old)
    assert encodes.get(setup, eid)["imported_at"] is None


def test_undo_after_clean_up_keeps_extras(config, setup, tmp_path, monkeypatch):
    rip, eid, services, fake, movie, old = waiting(config, setup, tmp_path, monkeypatch,
                                                   extras=[(1, "extra.mkv")])
    assert add(services, rip) is None
    extras = [Path(p) for p in json.loads(row_of(setup, rip)["extras"])]
    shutil.rmtree(config.downloads_dir / str(rip))
    film_imports.update(setup, rip, NOW, state="in_jellyfin")
    assert asyncio.run(filmundo.undo(services, rip)) == "Undone."
    assert all(p.is_file() for p in extras) and old.is_file()
    assert Path(encodes.get(setup, eid)["output"]).is_file()


# -- review fixes ----------------------------------------------------------------------


def test_place_never_overwrites_an_existing_target(tmp_path):
    src, target = tmp_path / "a.mkv", tmp_path / "b.mkv"
    src.write_bytes(b"new")
    target.write_bytes(b"old")
    with pytest.raises(FileExistsError):
        filmimport._place(src, target)
    assert src.read_bytes() == b"new" and target.read_bytes() == b"old"
    assert not list(tmp_path.glob(".*"))


def test_place_failure_in_the_last_step_keeps_the_encode(tmp_path, monkeypatch):
    src, target = tmp_path / "a.mkv", tmp_path / "b.mkv"
    src.write_bytes(b"new")

    def boom(*args, **kwargs):
        raise OSError("no")

    monkeypatch.setattr(filmimport.os, "link", boom)  # no hard links: the rename path
    monkeypatch.setattr(filmimport.os, "rename", boom)
    with pytest.raises(OSError):
        filmimport._place(src, target)
    assert src.read_bytes() == b"new" and not target.exists() and not list(tmp_path.glob(".*"))


def test_place_without_hard_links_still_moves(tmp_path, monkeypatch):
    src, target = tmp_path / "a.mkv", tmp_path / "b.mkv"
    src.write_bytes(b"new")
    monkeypatch.setattr(filmimport.os, "link", lambda *a, **k: (_ for _ in ()).throw(OSError("no")))
    filmimport._place(src, target)
    assert target.read_bytes() == b"new" and not src.exists() and not list(tmp_path.glob(".*"))


def test_add_version_failed_place_keeps_encode_and_resets(config, setup, tmp_path, monkeypatch):
    rip, eid, services, fake, movie, old = waiting(config, setup, tmp_path, monkeypatch)
    output = Path(encodes.get(setup, eid)["output"])

    def boom(src, target):
        raise OSError("disk trouble")

    monkeypatch.setattr(filmimport, "_place", boom)
    assert "disk trouble" in add(services, rip)
    row = row_of(setup, rip)
    assert row["state"] == "needs_replace_ok" and output.is_file() and not row["version_label"] and not row["new_path"]


def test_confirmed_renames_refresh_the_old_paths(config, setup, tmp_path, monkeypatch):
    rip, eid, services, fake, movie, old = waiting(config, setup, tmp_path, monkeypatch, name="Old.mkv",
                                                   folder="Lego")
    monkeypatch.setattr(filmimport, "_place", lambda s, t: (_ for _ in ()).throw(OSError("stop here")))
    assert add(services, rip, "DVD 480p", True)
    row = row_of(setup, rip)
    folder = fake.root / FOLDER
    assert row["state"] == "needs_replace_ok"
    assert row["old_folder"] == str(folder) and row["old_path"] == str(folder / f"{FOLDER} - Bluray.mkv")
    assert json.loads(row["replace"])["old"]["path"] == row["old_path"]


def test_clash_is_case_insensitive(config, setup, tmp_path, monkeypatch):
    rip, eid, services, fake, movie, old = waiting(config, setup, tmp_path, monkeypatch)
    (Path(movie["path"]) / f"{FOLDER} - dvd 480P.mkv").write_bytes(b"c")
    assert "already" in add(services, rip, "DVD 480p")
    assert row_of(setup, rip)["state"] == "needs_replace_ok"


def test_rename_failure_wording(config, setup, tmp_path, monkeypatch):
    rip, eid, services, fake, movie, old = waiting(config, setup, tmp_path, monkeypatch, name="Old.mkv")
    monkeypatch.setattr(fake, "command_status", lambda cid: "failed")
    error = add(services, rip, "DVD 480p", True)
    assert "rename" in error and "import" not in error


def test_failure_wakes_rips_waiting_for_the_film(config, setup, tmp_path, monkeypatch):
    rip, eid, services, fake, movie, old = waiting(config, setup, tmp_path, monkeypatch)
    other, _ = make_rip(setup, config)
    film_imports.ensure(setup, other, NOW)
    film_imports.update(setup, other, NOW, state="waiting_other", tmdb_id=LEGO["tmdbId"])
    woken = []

    async def fake_wake(services, rip_id):
        woken.append(rip_id)

    monkeypatch.setattr(filmimport, "_wake", fake_wake)

    async def go():
        assert await filmimport.add_version(services, rip, "bad/label", False)  # refused before the claim
        monkeypatch.setattr(filmimport, "_place", lambda s, t: (_ for _ in ()).throw(OSError("x")))
        assert await filmimport.add_version(services, rip, "DVD 480p", False)
        await asyncio.sleep(0)
        await asyncio.sleep(0)

    asyncio.run(go())
    assert woken == [other]


def _interrupt(setup, rip, eid, services, movie, label="DVD 480p", placed=True):
    """The state a restart leaves when it hits during add_version."""
    enc = encodes.get(setup, eid)
    target = Path(movie["path"]) / f"{FOLDER} - {label}.mkv"
    output = Path(enc["output"])
    partial = target.with_name(f".{target.name}.partial")
    (target if placed else partial).write_bytes(output.read_bytes())
    output.unlink()
    film_imports.update(setup, rip, NOW, state="failed", step="version", version_label=label, encode_id=eid,
                        new_path=str(target), old_path=str(movie["movieFile"]["path"]),
                        old_folder=movie["path"], error="Interrupted by a restart; press Retry.")
    return target, partial, output


def test_retry_finishes_a_placed_version(config, setup, tmp_path, monkeypatch):
    rip, eid, services, fake, movie, old = waiting(config, setup, tmp_path, monkeypatch)
    target, partial, output = _interrupt(setup, rip, eid, services, movie)
    assert asyncio.run(filmimport.retry_import(services, rip)) is None
    row = row_of(setup, rip)
    assert row["state"] == "imported" and row["version_label"] == "DVD 480p" and row["step"] == "done"
    assert row["old_path"] is None and row["new_path"] == str(target) and target.is_file()
    assert fake.commands == {} and "manual_import_view" not in fake.calls


def test_retry_puts_back_an_unplaced_version(config, setup, tmp_path, monkeypatch):
    rip, eid, services, fake, movie, old = waiting(config, setup, tmp_path, monkeypatch)
    target, partial, output = _interrupt(setup, rip, eid, services, movie, placed=False)
    assert asyncio.run(filmimport.retry_import(services, rip)) is None
    row = row_of(setup, rip)
    assert row["state"] == "needs_replace_ok" and not row["version_label"] and not row["new_path"]
    assert output.read_bytes() == b"e" * 200 and not partial.exists() and not target.exists()
    assert fake.commands == {}


def test_restart_recovers_an_interrupted_version(config, setup, tmp_path, monkeypatch):
    rip, eid, services, fake, movie, old = waiting(config, setup, tmp_path, monkeypatch)
    target, partial, output = _interrupt(setup, rip, eid, services, movie, placed=False)
    film_imports.update(setup, rip, NOW, state="importing")
    asyncio.run(filmimport.resume_after_restart(services))
    assert row_of(setup, rip)["state"] == "needs_replace_ok" and output.is_file() and not partial.exists()
    target, partial, output = _interrupt(setup, rip, eid, services, movie, placed=True)
    film_imports.update(setup, rip, NOW, state="importing")
    asyncio.run(filmimport.resume_after_restart(services))
    assert row_of(setup, rip)["state"] == "imported" and target.is_file()


def test_cancelling_the_caller_does_not_cancel_the_add(config, setup, tmp_path, monkeypatch):
    rip, eid, services, fake, movie, old = waiting(config, setup, tmp_path, monkeypatch)
    fake.block_on = "movie"

    async def go():
        request = asyncio.create_task(filmimport.add_version(services, rip, "DVD 480p", False))
        while not fake.entered.is_set():
            await asyncio.sleep(0.01)
        request.cancel()  # the browser went away
        with pytest.raises(asyncio.CancelledError):
            await request
        fake.release.set()
        await asyncio.gather(*list(services._import_tasks))

    asyncio.run(go())
    row = row_of(setup, rip)
    assert row["state"] == "imported" and row["version_label"] == "DVD 480p"
    assert Path(row["new_path"]).is_file()


# -- hardening -------------------------------------------------------------------------


def test_recover_ignores_a_target_that_is_not_ours(config, setup, tmp_path, monkeypatch):
    rip, eid, services, fake, movie, old = waiting(config, setup, tmp_path, monkeypatch)
    enc = encodes.get(setup, eid)
    target = Path(movie["path"]) / f"{FOLDER} - DVD 480p.mkv"
    target.write_bytes(b"another file")  # a different size from the encode, which is still in place
    film_imports.update(setup, rip, NOW, state="failed", step="version", version_label="DVD 480p", encode_id=eid,
                        new_path=str(target))
    assert asyncio.run(filmimport.retry_import(services, rip)) is None
    assert row_of(setup, rip)["state"] == "needs_replace_ok"
    assert Path(enc["output"]).read_bytes() == b"e" * 200 and target.read_bytes() == b"another file"


def test_cancelling_the_add_mid_place_leaves_the_row_for_recovery(config, setup, tmp_path, monkeypatch):
    import threading
    rip, eid, services, fake, movie, old = waiting(config, setup, tmp_path, monkeypatch)
    entered, release, real = threading.Event(), threading.Event(), filmimport._place

    def slow(src, target):
        entered.set()
        release.wait(10)
        real(src, target)

    monkeypatch.setattr(filmimport, "_place", slow)

    async def go():
        request = asyncio.create_task(filmimport.add_version(services, rip, "DVD 480p", False))
        while not entered.is_set():
            await asyncio.sleep(0.01)
        for task in list(services._import_tasks):
            task.cancel()  # shutdown
        await asyncio.sleep(0.05)
        release.set()
        await asyncio.gather(*list(services._import_tasks), request, return_exceptions=True)

    asyncio.run(go())
    row = row_of(setup, rip)
    target = Path(movie["path"]) / f"{FOLDER} - DVD 480p.mkv"
    assert target.is_file() and row["state"] == "importing" and row["step"] == "version"
    asyncio.run(filmimport.recover_versions(services))
    assert row_of(setup, rip)["state"] == "imported"


def test_place_succeeds_even_if_the_source_cannot_be_removed(tmp_path, monkeypatch):
    src, target = tmp_path / "a.mkv", tmp_path / "b.mkv"
    src.write_bytes(b"new")
    real = Path.unlink

    def unlink(self, *a, **k):
        if self == src:
            raise OSError("locked")
        return real(self, *a, **k)

    monkeypatch.setattr(Path, "unlink", unlink)
    filmimport._place(src, target)
    assert target.read_bytes() == b"new"


def test_step_is_version_before_the_claim(config, setup, tmp_path, monkeypatch):
    rip, eid, services, fake, movie, old = waiting(config, setup, tmp_path, monkeypatch)
    seen, real = [], film_imports.claim

    def claim(conn, rip_id, tmdb_id, now):
        seen.append(film_imports.get(conn, rip_id)["step"])
        return real(conn, rip_id, tmdb_id, now)

    monkeypatch.setattr(film_imports, "claim", claim)
    assert add(services, rip) is None
    assert seen == ["version"]
