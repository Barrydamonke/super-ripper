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
