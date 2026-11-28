import json
import sqlite3
from pathlib import Path

import pytest

from disc_ripper import db, encodes, presets


@pytest.fixture
def conn(config):
    c = db.connect(config.db_path)
    db.migrate(c)
    yield c
    c.close()


def fingerprint_of(preset_id):
    return presets.fingerprint(presets.PresetSettings.from_dict(presets.SEEDS[preset_id][1]))


def _create(conn, rip_id=1, title=1, preset=1, disc_type="bluray", now="2026-01-01T00:00:00+00:00"):
    eid = encodes.create(
        conn, rip_id=rip_id, title=title, role="main", source=Path("/d/1/film.mkv"), disc_type=disc_type,
        source_seconds=6035.0, source_bytes=30_000_000_000, source_audio=2, preset_id=preset,
        preset_name=presets.SEEDS[preset][0], now=now)
    if eid is not None:  # as if it had started once: history is by the settings' fingerprint
        conn.execute("UPDATE encodes SET preset_fingerprint = ? WHERE id = ?", (fingerprint_of(preset), eid))
        conn.commit()
    return eid


def test_create_refuses_second_active_for_same_file(conn):
    first = _create(conn)
    assert first is not None
    assert _create(conn) is None
    assert _create(conn, title=2) is not None  # another file is fine
    assert encodes.start(conn, first, "t")
    assert _create(conn) is None  # running still blocks
    encodes.finish(conn, first, "done", "t")
    assert _create(conn) is not None


def test_retry_copies_source_fields(conn):
    first = _create(conn, preset=2)
    assert encodes.retry(conn, first, "t") is None  # still queued
    encodes.start(conn, first, "t")
    encodes.finish(conn, first, "failed", "t", error="boom")
    new = encodes.retry(conn, first, "t2")
    assert new is not None and new != first
    a, b = encodes.get(conn, first), encodes.get(conn, new)
    for k in ("rip_id", "title", "role", "source", "disc_type", "source_seconds", "source_bytes",
              "source_audio", "preset_id", "preset_name"):
        assert a[k] == b[k]
    assert b["state"] == "queued" and b["created_at"] == "t2"
    assert encodes.retry(conn, first, "t3") is None  # refused while the retry is active


def test_requeue_interrupted(conn):
    a, b = _create(conn), _create(conn, title=2)
    encodes.start(conn, a, "t")
    assert encodes.mark_interrupted(conn, "t2") == 1
    assert encodes.get(conn, a)["state"] == "interrupted"
    assert encodes.requeue_interrupted(conn, "t3") == 1
    row = encodes.get(conn, a)
    assert row["state"] == "queued" and row["id"] == a
    assert [r["id"] for r in encodes.queued(conn)] == [a, b]
    assert encodes.next_queued(conn)["id"] == a


def test_history_speeds_last_five_by_preset_and_type(conn):
    ids = []
    for i in range(7):
        eid = _create(conn, rip_id=10 + i)
        encodes.start(conn, eid, "t")
        encodes.finish(conn, eid, "done", "t", speed=float(i + 1))
        ids.append(eid)
    other = _create(conn, rip_id=50, preset=2)
    encodes.start(conn, other, "t")
    encodes.finish(conn, other, "done", "t", speed=99.0)
    dvd = _create(conn, rip_id=51, disc_type="dvd")
    encodes.start(conn, dvd, "t")
    encodes.finish(conn, dvd, "done", "t", speed=98.0)
    failed = _create(conn, rip_id=52)
    encodes.start(conn, failed, "t")
    encodes.finish(conn, failed, "failed", "t", speed=97.0)
    assert sorted(encodes.history(conn, fingerprint_of(1), "bluray")[0]) == [3.0, 4.0, 5.0, 6.0, 7.0]
    assert encodes.history(conn, fingerprint_of(2), "bluray")[0] == [99.0]
    assert encodes.history(conn, fingerprint_of(3), "bluray")[0] == []


def test_cancel_queued_and_progress(conn):
    a = _create(conn)
    encodes.wait(conn, a, "Waiting for the next session")
    row = encodes.get(conn, a)
    assert (row["state"], row["message"]) == ("queued", "Waiting for the next session")
    assert encodes.start(conn, a, "t") and not encodes.start(conn, a, "t")
    encodes.set_progress(conn, a, 0.5, "50%", "2026-01-01T01:00:00+00:00")
    assert encodes.get(conn, a)["progress"] == 0.5
    assert [r["id"] for r in encodes.running(conn)] == [a]
    assert encodes.cancel_queued(conn, a, "t") == "running"
    encodes.finish(conn, a, "done", "t")
    assert encodes.cancel_queued(conn, a, "t") == "gone"
    assert encodes.cancel_queued(conn, 999, "t") == "gone"
    b = _create(conn, title=2)
    assert encodes.cancel_queued(conn, b, "t") == "cancelled"
    assert encodes.get(conn, b)["state"] == "cancelled"
    assert [r["id"] for r in encodes.for_rip(conn, 1)] == [a, b]


def test_requeue_interrupted_cancels_superseded(conn):
    a = _create(conn)
    encodes.start(conn, a, "t")
    encodes.mark_interrupted(conn, "t2")
    newer = _create(conn)  # an interrupted row is not active, so this is allowed
    assert newer is not None
    assert encodes.requeue_interrupted(conn, "t3") == 0
    row = encodes.get(conn, a)
    assert row["state"] == "cancelled" and row["message"] == "Superseded by a newer encode of this file"
    assert [r["id"] for r in encodes.queued(conn)] == [newer]


def test_retry_refused_unless_ended_badly(conn):
    a = _create(conn)
    encodes.start(conn, a, "t")
    encodes.finish(conn, a, "done", "t")
    assert encodes.retry(conn, a, "t") is None
    assert encodes.retry(conn, 999, "t") is None


def test_unique_index_is_a_backstop(conn):
    _create(conn)
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(
            "INSERT INTO encodes (rip_id, title, role, source, disc_type, source_seconds, source_bytes, "
            "preset_id, state, created_at) VALUES (1, 1, 'main', 'x', 'bluray', 1, 1, 2, 'running', 't')")


def _running(conn, progress, rip_id=1, preset=1, started="2026-01-01T00:00:00+00:00"):
    eid = _create(conn, rip_id=rip_id, preset=preset)
    assert encodes.start(conn, eid, started)
    encodes.set_progress(conn, eid, progress, "x", None)
    return eid


def test_interrupted_encode_records_observed_speed(conn):
    eid = _running(conn, 0.2)  # 20% of 6035 s of film in 1000 s
    assert encodes.mark_interrupted(conn, "2026-01-01T00:16:40+00:00") == 1
    row = encodes.get(conn, eid)
    assert row["state"] == "interrupted"
    assert row["speed"] == pytest.approx(6035.0 * 0.2 / 1000)


def test_interrupted_below_five_percent_records_no_speed(conn):
    eid = _running(conn, 0.04)
    encodes.mark_interrupted(conn, "2026-01-01T00:16:40+00:00")
    assert encodes.get(conn, eid)["speed"] is None


def test_interrupted_with_unreadable_times_records_no_speed(conn):
    eid = _running(conn, 0.5, started="t")
    encodes.mark_interrupted(conn, "t2")
    assert encodes.get(conn, eid)["speed"] is None


def test_history_speeds_include_interrupted_and_requeued(conn):
    done = _create(conn, rip_id=1)
    encodes.start(conn, done, "2026-01-01T00:00:00+00:00")
    encodes.finish(conn, done, "done", "2026-01-01T01:00:00+00:00", speed=7.0)
    eid = _running(conn, 0.2, rip_id=2, started="2026-01-02T00:00:00+00:00")
    encodes.mark_interrupted(conn, "2026-01-02T00:16:40+00:00")
    assert sorted(encodes.history(conn, fingerprint_of(1), "bluray")[0]) == pytest.approx([6035.0 * 0.2 / 1000, 7.0])
    encodes.requeue_interrupted(conn, "t3")  # a restart puts it back in the queue; its speed still counts
    assert encodes.get(conn, eid)["state"] == "queued"
    assert len(encodes.history(conn, fingerprint_of(1), "bluray")[0]) == 2


def test_history_sizes_are_bytes_per_second_of_film_for_done_films_only(conn):
    done = _create(conn, rip_id=1)
    encodes.start(conn, done, "t")
    encodes.finish(conn, done, "done", "t", output="/o", output_bytes=6_035_000_000, speed=2.0)
    failed = _create(conn, rip_id=2)
    encodes.start(conn, failed, "t")
    encodes.finish(conn, failed, "failed", "t", output_bytes=5, speed=2.0)
    sample = _create(conn, rip_id=3)
    encodes.start(conn, sample, "t")
    encodes.finish(conn, sample, "done", "t", output="/s", output_bytes=1000, speed=2.0)
    conn.execute("UPDATE encodes SET kind = 'sample' WHERE id = ?", (sample,))
    assert encodes.history(conn, fingerprint_of(1), "bluray")[1] == [pytest.approx(1_000_000.0)]


def test_requeue_clears_the_snapshot_but_keeps_the_speed_history(conn):
    a = _create(conn)
    encodes.start(conn, a, "2026-01-01T00:00:00+00:00")
    encodes.snapshot(conn, a, "Standard", "{}", fingerprint_of(1))
    encodes.set_progress(conn, a, 0.5, "x", None)
    encodes.mark_interrupted(conn, "2026-01-01T00:10:00+00:00")
    encodes.requeue_interrupted(conn, "t3")
    row = encodes.get(conn, a)
    assert row["preset_settings"] is None and row["preset_fingerprint"] == fingerprint_of(1)
    assert encodes.history(conn, fingerprint_of(1), "bluray")[0]


def test_reserved_bytes_uses_the_running_encodes_snapshot(conn):
    a = _create(conn)
    encodes.start(conn, a, "t")
    s = presets.PresetSettings.from_dict(presets.SEEDS[3][1])  # copy: the whole source
    encodes.snapshot(conn, a, "Copy only", json.dumps(s.to_dict()), presets.fingerprint(s))
    assert encodes.reserved_bytes(conn) == 30_000_000_000


def test_interrupted_twice_stays_interrupted(conn):
    a = _create(conn)
    for t in ("t1", "t2"):
        assert encodes.start(conn, a, t)
        encodes.mark_interrupted(conn, t + "x")
        encodes.requeue_interrupted(conn, t + "y")
    row = encodes.get(conn, a)
    assert row["attempts"] == 2
    assert row["state"] == "interrupted" and row["message"] == "Interrupted twice; press Retry to try again"
    assert encodes.requeue_interrupted(conn, "t9") == 0  # and it stays that way
    assert encodes.get(conn, a)["state"] == "interrupted"
    new = encodes.retry(conn, a, "t10")
    assert new is not None and encodes.get(conn, new)["attempts"] == 0 and encodes.get(conn, new)["state"] == "queued"


def _role(conn, eid, role):
    conn.execute("UPDATE encodes SET role = ? WHERE id = ?", (role, eid))
    conn.commit()


def test_queue_order_main_before_extras_then_oldest(conn):
    extra1 = _create(conn, title=1)
    _role(conn, extra1, "extra")
    extra2 = _create(conn, title=2)
    _role(conn, extra2, "extra")
    main = _create(conn, title=3)
    assert [r["id"] for r in encodes.queued(conn)] == [main, extra1, extra2]
    assert encodes.next_queued(conn)["id"] == main


def test_run_next_beats_main_titles_and_older_ones(conn):
    main = _create(conn, title=1)
    extra = _create(conn, title=2)
    _role(conn, extra, "extra")
    assert encodes.run_next(conn, extra) is True
    assert [r["id"] for r in encodes.queued(conn)] == [extra, main]
    assert encodes.next_queued(conn)["id"] == extra
    other = _create(conn, title=4)
    assert encodes.run_next(conn, other) is True
    assert encodes.next_queued(conn)["id"] == other  # the latest "run next" goes first


def test_run_next_only_for_queued(conn):
    a = _create(conn)
    encodes.start(conn, a, "t")
    assert encodes.run_next(conn, a) is False
    assert encodes.run_next(conn, 999) is False


def test_requeued_interrupted_keeps_its_place(conn):
    a, b = _create(conn, title=1), _create(conn, title=2)
    encodes.run_next(conn, b)
    encodes.start(conn, b, "t")
    encodes.mark_interrupted(conn, "t2")
    encodes.requeue_interrupted(conn, "t3")
    assert encodes.next_queued(conn)["id"] == b


def test_cancel_all_queued_leaves_running(conn):
    a, b, c = _create(conn, title=1), _create(conn, title=2), _create(conn, title=3)
    encodes.start(conn, a, "t")
    assert sorted(encodes.cancel_all_queued(conn, "t2")) == [b, c]
    assert [encodes.get(conn, i)["state"] for i in (a, b, c)] == ["running", "cancelled", "cancelled"]
    assert encodes.cancel_all_queued(conn, "t3") == []


def test_time_left_packs_queued_work_into_slots(conn):
    a, b = _create(conn, title=1), _create(conn, title=2)
    est = encodes.estimate_for(conn, encodes.get(conn, b))
    one = encodes.time_left(conn, "2026-01-01T00:00:00+00:00", 1)
    assert one.seconds == pytest.approx(2 * est.seconds) and one.rough
    two = encodes.time_left(conn, "2026-01-01T00:00:00+00:00", 2)
    assert two.seconds == pytest.approx(est.seconds)  # one each
    only = _create(conn, title=3)
    encodes.cancel_queued(conn, b, "t")
    encodes.cancel_queued(conn, only, "t")
    # a single encode can't be split over two slots
    assert encodes.time_left(conn, "2026-01-01T00:00:00+00:00", 2).seconds == pytest.approx(est.seconds)


def test_time_left_queued_goes_to_the_slot_that_frees_first(conn):
    run = _create(conn, title=1)
    encodes.start(conn, run, "2026-01-01T00:00:00+00:00")
    encodes.set_progress(conn, run, 0.5, "", "2026-01-01T10:00:00+00:00")  # 10 h left in slot 1
    q = _create(conn, title=2)
    est = encodes.estimate_for(conn, encodes.get(conn, q)).seconds
    left = encodes.time_left(conn, "2026-01-01T00:00:00+00:00", 2)
    assert left.seconds == pytest.approx(max(36000, est))  # the queued one takes the free slot


def test_time_left_unknown_estimate_is_rough(conn):
    a = _create(conn)
    conn.execute("UPDATE encodes SET preset_id = NULL, preset_settings = NULL WHERE id = ?", (a,))
    conn.commit()
    assert encodes.try_estimate(conn, encodes.get(conn, a)) is None
    left = encodes.time_left(conn, "2026-01-01T00:00:00+00:00", 1)
    assert left.rough


def test_time_left_running_uses_estimated_finish(conn):
    a = _create(conn, title=1)
    encodes.start(conn, a, "2026-01-01T00:00:00+00:00")
    encodes.set_progress(conn, a, 0.5, "", "2026-01-01T01:00:00+00:00")
    left = encodes.time_left(conn, "2026-01-01T00:30:00+00:00", 1)
    assert left.seconds == 1800 and not left.rough
    assert encodes.time_left(conn, "2026-01-01T02:00:00+00:00", 1).seconds == 0  # past its finish time


def test_time_left_nothing_is_none(conn):
    assert encodes.time_left(conn, "2026-01-01T00:00:00+00:00", 1) is None


def test_time_left_text():
    assert encodes.time_left_text(encodes.TimeLeft(6 * 3600 + 1200, False)) == "About 6 h 20 min left"
    assert encodes.time_left_text(encodes.TimeLeft(1500, True)) == "About 25 min left (rough)"


def test_time_left_text_under_a_minute():
    assert encodes.time_left_text(encodes.TimeLeft(20, False)) == "Less than a minute left"
    assert encodes.time_left_text(encodes.TimeLeft(0, True)) == "Less than a minute left (rough)"
