"""Each event that is worth a Discord message fires once, respects its toggle, and pings only when it should."""

import asyncio
import logging

from disc_ripper import db, film_imports, jobs, notify, settings, titles, videorip
from disc_ripper.services import Services

from .test_auto_retry import failed_job
from .test_filmimport import add_encode, make_rip
from .test_videorip_scan import setup  # noqa: F401

URL = "https://discord.com/api/webhooks/1/SECRET-TOKEN"
NOW = "2026-11-22T10:00:00+00:00"


def configure(config, **values):
    conn = db.connect(config.db_path)
    db.migrate(conn)
    base = {"discord_webhook_url": URL, "discord_mention": "42"}
    settings.save(conn, {**base, **values})
    conn.close()


def make(config):
    services = Services(config)
    services.discord.min_gap = 0
    sent = []

    def send(url, content, mention):
        sent.append((content, mention))
        return notify.Sent(204)

    services.discord_send = send
    return services, sent


def drive(services, coro_fn):
    """Run coro_fn(services) with the notifier running, then wait for the queue to empty."""
    async def main():
        services.discord.start()
        await coro_fn(services)
        await services.discord.drain()
        await services.discord.stop()

    asyncio.run(main())


def texts(sent):
    return [c for c, _m in sent]


async def nothing(_services):
    return None


def test_nothing_is_queued_without_a_webhook(config, setup):
    services, sent = make(config)  # no webhook stored
    j = failed_job(setup, error="boom")
    drive(services, lambda s: s.job_ended(j))
    assert sent == []


def test_failed_scan_is_a_problem_that_pings_once(config, setup):
    configure(config)
    services, sent = make(config)
    j = failed_job(setup, error="Disc unreadable")

    async def go(s):
        await s.job_ended(j)
        await s.job_ended(j)

    drive(services, go)
    assert len(sent) == 1
    text, mention = sent[0]
    assert text.startswith("❌") and "Disc unreadable" in text and "FILM_LABEL" in text
    assert mention == "42"


def test_a_stall_that_will_retry_says_nothing_but_giving_up_does(config, setup):
    configure(config)
    services, sent = make(config)
    services.auto_retry_wait = 0.05
    stalled = videorip.stalled_message(10)
    j = failed_job(setup, error=stalled)
    drive(services, lambda s: s.job_ended(j))
    assert sent == []
    params = {"sr_name": "sr0", "disc_type": "dvd", "label": "FILM_LABEL", "from_insert": True, "auto_retry": 2}
    j2 = failed_job(setup, error=stalled, params=params)
    services2, sent2 = make(config)
    drive(services2, lambda s: s.job_ended(j2))
    assert len(sent2) == 1


def test_wedged_drive_is_reported_as_stuck(config, setup):
    configure(config)
    services, sent = make(config)
    services.runner._wedged.add("serial:A")
    j = failed_job(setup, error="would not die")
    drive(services, lambda s: s.job_ended(j))
    assert len(sent) == 1 and "stuck" in sent[0][0]


def test_problem_toggle_off_sends_nothing(config, setup):
    configure(config, discord_problems=False)
    services, sent = make(config)
    j = failed_job(setup, error="x")
    drive(services, lambda s: s.job_ended(j))
    assert sent == []


def test_space_wait_is_a_problem(config, setup):
    configure(config)
    services, sent = make(config)
    j = jobs.enqueue(setup, "serial:A", "scan_video", {"label": "FILM_LABEL"}, uses_drive=True, now="t")

    async def go(s):
        await s.space_wait(j, "Only 3 GB free")
        await s.space_wait(j, "Only 2 GB free")

    drive(services, go)
    assert len(sent) == 1 and sent[0][0].startswith("❌") and "Only 3 GB free" in sent[0][0]


def test_held_disc_needs_you_once_per_scan(config, setup):
    configure(config)
    services, sent = make(config)

    async def go(s):
        await s.disc_held("serial:A", "FILM_LABEL", ["already ripped (downloads/5/)"], 7)
        await s.disc_held("serial:A", "FILM_LABEL", ["already ripped (downloads/5/)"], 7)

    drive(services, go)
    assert len(sent) == 1
    assert sent[0][0].startswith("✋") and "already ripped" in sent[0][0] and sent[0][1] == "42"


def test_a_dvd_that_only_waits_out_its_decoy_delay_is_not_news(config, setup):
    configure(config)
    services, sent = make(config)
    reasons = [f"{titles.DECOY_REASON}: the longest title (#1) rips at 10:00 unless you choose or press Hold"]
    drive(services, lambda s: s.disc_held("serial:A", "X", reasons, 3))
    assert sent == []


def test_film_needs_identify_and_replace_ok_once_each(config, setup):
    configure(config)
    services, sent = make(config)
    rip, _ = make_rip(setup, config)
    film_imports.ensure(setup, rip, NOW)
    film_imports.update(setup, rip, NOW, state="needs_identify")

    async def go(s):
        s.film_event(setup, rip)
        s.film_event(setup, rip)
        film_imports.update(setup, rip, NOW, state="needs_replace_ok")
        s.film_event(setup, rip)

    drive(services, go)
    assert len(sent) == 2 and all(t.startswith("✋") for t in texts(sent))
    assert all(m == "42" for _t, m in sent)


def test_import_failed_is_a_problem_but_not_while_an_automatic_retry_is_planned(config, setup):
    configure(config)
    services, sent = make(config)
    rip, _ = make_rip(setup, config)
    film_imports.ensure(setup, rip, NOW)
    film_imports.update(setup, rip, NOW, state="failed", error="Radarr was unreachable", auto_retried=1,
                        retry_due_at=NOW)

    async def planned(s):
        s.film_event(setup, rip)

    drive(services, planned)
    assert sent == []
    film_imports.update(setup, rip, NOW, state="failed", error="Radarr said no", auto_retried=2, retry_due_at=None)

    async def gave_up(s):
        s.film_event(setup, rip)
        s.film_event(setup, rip)

    drive(services, gave_up)
    assert len(sent) == 1 and sent[0][0].startswith("❌") and "Radarr said no" in sent[0][0]


def test_imported_and_in_jellyfin_are_finished_messages_without_a_ping(config, setup):
    configure(config)
    services, sent = make(config)
    rip, _ = make_rip(setup, config)
    film_imports.ensure(setup, rip, NOW)
    film_imports.update(setup, rip, NOW, state="imported", title="Heat", year=1995, imported_at=NOW)

    async def go(s):
        s.film_event(setup, rip)
        s.film_event(setup, rip)
        film_imports.update(setup, rip, NOW, state="in_jellyfin")
        s.film_event(setup, rip)

    drive(services, go)
    assert texts(sent) == ["✅ Imported: Heat (1995)", "✅ In Jellyfin: Heat (1995)"]
    assert all(m is None for _t, m in sent)


def test_finished_toggle_off(config, setup):
    configure(config, discord_film_finished=False)
    services, sent = make(config)
    rip, _ = make_rip(setup, config)
    film_imports.ensure(setup, rip, NOW)
    film_imports.update(setup, rip, NOW, state="imported", title="Heat", year=1995, imported_at=NOW)

    async def go(s):
        s.film_event(setup, rip)

    drive(services, go)
    assert sent == []


def test_encode_failure_is_a_problem_and_success_is_only_a_step(config, setup):
    configure(config)
    services, sent = make(config)
    rip, eid = make_rip(setup, config, label="Heat")
    bad = add_encode(setup, rip, 1, config.downloads_dir / "e2", "x.mkv", config.downloads_dir / "r", 100, "extra")
    setup.execute("UPDATE encodes SET state='failed', error='ffmpeg died' WHERE id = ?", (bad,))
    setup.commit()
    drive(services, lambda s: s.encode_done(bad))
    assert len(sent) == 1 and sent[0][0].startswith("❌") and "ffmpeg died" in sent[0][0]
    drive(services, lambda s: s.encode_done(eid))  # a good encode: every step is off
    assert len(sent) == 1


def test_every_step_messages_only_when_switched_on(config, setup):
    configure(config, discord_every_step=True)
    services, sent = make(config)
    rip, eid = make_rip(setup, config, label="Heat")

    async def go(s):
        await s.encode_started(eid)
        await s.encode_started(eid)
        await s.encode_done(eid)
        await s.on_insert("serial:A")

    drive(services, go)
    got = texts(sent)
    assert sum("Encoding" in t for t in got) == 1 and sum("Encoded" in t for t in got) == 1
    assert any(t.startswith("ℹ️ Disc inserted") and "FILM_LABEL" in t for t in got)
    assert all(m is None for _t, m in sent)


def test_every_step_off_by_default(config, setup):
    configure(config)
    services, sent = make(config)
    _rip, eid = make_rip(setup, config)
    drive(services, lambda s: s.encode_started(eid))
    assert sent == []


def test_a_disc_label_with_at_everyone_is_plain_text(config, setup):
    configure(config, discord_mention="")
    services, sent = make(config)
    drive(services, lambda s: s.disc_held("serial:A", "@everyone", ["held"], 9))
    assert not sent[0][1]
    assert "@everyone" in sent[0][0]  # post_discord's allowed_mentions {"parse": []} keeps it from pinging


def test_dedupe_memory_is_bounded(config):
    configure(config)
    services, _sent = make(config)
    for i in range(700):
        services.notify_event("problem", "x", ("k", i))
    assert len(services._notified) <= 500


def test_the_url_is_never_logged(config, setup, caplog):
    configure(config)
    services, _sent = make(config)

    def boom(url, content, mention):
        raise RuntimeError(f"boom {url}")

    services.discord_send = boom
    j = failed_job(setup, error="x")
    with caplog.at_level(logging.DEBUG):
        drive(services, lambda s: s.job_ended(j))
    assert "SECRET-TOKEN" not in caplog.text


# -- the hook points themselves ---------------------------------------------------------------------------------


def queued_texts(services):
    return [item[1] for item in list(services.discord._queue._queue)]


def test_scan_hook_tells_about_a_held_blu_ray(config, setup, monkeypatch):
    from .test_videorip_scan import finished, run, scan_job

    configure(config)
    monkeypatch.setenv("FAKE_MAKEMKV_INFO", "info_bluray_decoy.txt")
    j = scan_job(setup, disc_type="bluray")
    services = Services(config)  # the notifier is not started: messages just wait in its queue
    run(config, services, finished(setup, j))
    [text] = queued_texts(services)
    assert text.startswith("\u270b") and "is held" in text


def test_runner_hook_tells_about_a_space_wait(config, setup):
    from .test_videorip_scan import finished, run, scan_job

    configure(config)
    j = scan_job(setup)
    services = Services(config)
    # the test Space refuses every rip_title: the auto-started rip waits for space
    run(config, services, lambda: finished(setup, j)() and any("not enough space" in t for t in queued_texts(services)))
    assert any("not enough space" in t for t in queued_texts(services))


def test_import_flow_hook_fires_on_state_changes_only(config, setup):
    from types import SimpleNamespace

    from disc_ripper import filmimport

    seen = []
    stub = SimpleNamespace(config=config, films_changed=lambda: None, film_event=lambda conn, rip: seen.append(rip))
    rip, _ = make_rip(setup, config)
    film_imports.ensure(setup, rip, NOW)
    flow = filmimport.Flow(stub, SimpleNamespace(on_call=None), rip)
    flow.set(step="identify")
    assert seen == []
    flow.set(state="needs_identify")
    assert seen == [rip]
    flow.close()


def test_encode_pool_hook_says_an_encode_started(config, setup, monkeypatch):
    from disc_ripper import encodepool

    from .test_encodepool import FakeSpace, Notifier, sync

    started = []

    class Svc:
        def encodes_changed(self, progress_only=False):
            pass

        async def encode_started(self, encode_id):
            started.append(encode_id)

    async def fake(ctx, row):
        return None

    monkeypatch.setattr(encodepool, "run_encode", fake)
    _rip, eid = make_rip(setup, config, encode=False)
    from .test_encodepool import add, state, wait_until

    eid = add(setup)

    @sync
    async def go():
        pool = encodepool.EncodePool(config, Notifier(), FakeSpace(), services=Svc(), recheck_seconds=0.05)
        pool.start()
        await wait_until(lambda: state(setup, eid) == "done")
        await pool.stop()

    go()
    assert started == [eid]


def test_a_repeat_import_failure_after_retry_posts_again(config, setup):
    configure(config)
    services, sent = make(config)
    rip, _ = make_rip(setup, config)
    film_imports.ensure(setup, rip, NOW)
    film_imports.update(setup, rip, "2026-11-22T10:00:00+00:00", state="failed", error="Radarr said no",
                        auto_retried=2, retry_due_at=None)

    async def go(s):
        s.film_event(setup, rip)
        s.film_event(setup, rip)
        film_imports.update(setup, rip, "2026-11-22T11:00:00+00:00", state="failed", error="Radarr said no",
                            auto_retried=2, retry_due_at=None)
        s.film_event(setup, rip)

    drive(services, go)
    assert len(sent) == 2


def test_a_disc_whose_titles_all_fail_is_one_problem(config, setup):
    configure(config)
    services, sent = make(config)
    ids = [failed_job(setup, kind="rip_title", error="read error",
                      params={"rip_id": 7, "title": n, "sr_name": "sr0"}) for n in (1, 2, 3)]

    async def go(s):
        for j in ids:
            await s.job_ended(j)

    drive(services, go)
    assert len(sent) == 1


def test_an_encode_waiting_for_space_is_a_problem_once(config, setup):
    configure(config)
    services, sent = make(config)
    _rip, eid = make_rip(setup, config)

    drive(services, lambda s: s.encode_space_wait(eid, "Only 3 GB free"))
    assert len(sent) == 1 and "Not enough space" in sent[0][0] and "Only 3 GB free" in sent[0][0]


def test_encode_pool_tells_about_a_space_wait_once(config):
    from .test_encodepool import FakeSpace, add, pool_for, sync, wait_until

    conn = db.connect(config.db_path)
    db.migrate(conn)
    told = []

    class Svc:
        def encodes_changed(self, progress_only=False):
            pass

        async def encode_space_wait(self, encode_id, reason):
            told.append((encode_id, reason))

    eid = add(conn)

    @sync
    async def go():
        pool = pool_for(config, space=FakeSpace(["Waiting for space"] * 3), services=Svc())
        pool.start()
        await wait_until(lambda: len(told) >= 1)
        await asyncio.sleep(0.2)  # several rechecks of the same wait
        await pool.stop()

    go()
    conn.close()
    assert told == [(eid, "Waiting for space")]


def test_a_disc_that_fails_again_after_retry_is_news_again(config, setup):
    configure(config)
    services, sent = make(config)
    first = failed_job(setup, kind="rip_title", error="read error", params={"rip_id": 7, "title": 1, "sr_name": "sr0"})
    second = failed_job(setup, kind="rip_title", error="read error", params={"rip_id": 7, "title": 1, "sr_name": "sr0"})

    async def go(s):
        await s.job_ended(first)
        s.retried_job(jobs.get(setup, first))
        await s.job_ended(second)

    drive(services, go)
    assert len(sent) == 2


_CD_IDS = []


def _cd_row(setup_conn, _unused, **fields):
    from disc_ripper import cd_rips
    job_id = jobs.enqueue(setup_conn, "serial:A", "rip_cd", {}, uses_drive=True, now="t0")
    _CD_IDS.append(job_id)
    cd_rips.ensure(setup_conn, job_id, "disc", NOW)
    cd_rips.update(setup_conn, job_id, **fields)


def test_cd_needs_look_and_filed_messages(config, setup):
    configure(config)
    services, sent = make(config)
    _CD_IDS.clear()
    _cd_row(setup, 1, state="needs_look", reasons=["no MusicBrainz match"], summary="Unknown album · 9 tracks")

    jid = _CD_IDS[0]

    async def go(s):
        s.cd_event(jid)
        s.cd_event(jid)  # same reasons: once
        from disc_ripper import cd_rips
        cd_rips.update(setup, jid, reasons=["no MusicBrainz match", "1 track(s) not verified"])
        s.cd_event(jid)  # reasons changed: again
        cd_rips.update(setup, jid, state="filed", reasons=[], summary="Nirvana — Nevermind (1991)")
        s.cd_event(jid)
        s.cd_event(jid)

    drive(services, go)
    got = texts(sent)
    assert len(got) == 3
    assert "Audio CD needs a look: Unknown album · 9 tracks — no MusicBrainz match." in got[0]
    assert "no MusicBrainz match; 1 track(s) not verified." in got[1]
    assert "Filed: Nirvana — Nevermind (1991)" in got[2]


def test_cd_needs_look_silent_while_relookup_planned(config, setup):
    configure(config)
    services, sent = make(config)
    _CD_IDS.clear()
    _cd_row(setup, 2, state="needs_look", reasons=["MusicBrainz was busy"], lookup_due_at="2999-01-01T00:00:00+00:00")
    drive(services, lambda s: _call(s.cd_event, _CD_IDS[0]))
    assert sent == []


async def _call(fn, *args):
    fn(*args)
