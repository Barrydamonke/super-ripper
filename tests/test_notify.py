"""Discord posting: payload shape, mentions, retries, and that the webhook URL never leaks."""

import asyncio
import io
import json
import logging
import urllib.error

import pytest

from disc_ripper import notify

URL = "https://discord.com/api/webhooks/123456/SECRET-TOKEN"


class FakeResponse:
    status = 204

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def capture(monkeypatch, outcome=None):
    seen = {}

    def fake_urlopen(request, timeout):
        seen["url"], seen["timeout"] = request.full_url, timeout
        seen["body"] = json.loads(request.data)
        seen["headers"] = {k.lower(): v for k, v in request.header_items()}
        if outcome:
            raise outcome
        return FakeResponse()

    monkeypatch.setattr(notify.urllib.request, "urlopen", fake_urlopen)
    return seen


def test_payload_without_mention_pings_nobody(monkeypatch):
    seen = capture(monkeypatch)
    assert notify.post_discord(URL, "hello @everyone").status == 204
    assert seen["body"] == {"content": "hello @everyone", "allowed_mentions": {"parse": []}}
    assert seen["timeout"] == 10
    assert seen["headers"]["content-type"] == "application/json"


def test_user_mention(monkeypatch):
    seen = capture(monkeypatch)
    notify.post_discord(URL, "x", mention="12345")
    assert seen["body"]["content"] == "<@12345> x"
    assert seen["body"]["allowed_mentions"] == {"parse": [], "users": ["12345"]}


def test_role_mention(monkeypatch):
    seen = capture(monkeypatch)
    notify.post_discord(URL, "x", mention="role:999")
    assert seen["body"]["content"] == "<@&999> x"
    assert seen["body"]["allowed_mentions"] == {"parse": [], "roles": ["999"]}


def test_junk_mention_is_ignored(monkeypatch):
    seen = capture(monkeypatch)
    notify.post_discord(URL, "x", mention="@everyone")
    assert seen["body"] == {"content": "x", "allowed_mentions": {"parse": []}}


def test_long_content_is_cut_to_2000(monkeypatch):
    seen = capture(monkeypatch)
    notify.post_discord(URL, "a" * 5000, mention="1")
    assert len(seen["body"]["content"]) <= 2000


def test_429_reports_retry_after(monkeypatch):
    err = urllib.error.HTTPError(URL, 429, "Too Many", {}, io.BytesIO(b'{"retry_after": 1.5}'))
    capture(monkeypatch, err)
    sent = notify.post_discord(URL, "x")
    assert (sent.status, sent.retry_after) == (429, 1.5)


def test_unreachable_is_status_zero_and_never_names_the_url(monkeypatch, caplog):
    capture(monkeypatch, urllib.error.URLError(f"cannot reach {URL}"))
    sent = notify.post_discord(URL, "x")
    assert sent.status == 0
    assert "SECRET-TOKEN" not in repr(sent)


def run_notifier(send, messages, **kw):
    async def main():
        n = notify.Notifier(send, min_gap=0, **kw)
        n.start()
        for m in messages:
            n.post(URL, m, None)
        await n.drain()
        await n.stop()

    asyncio.run(main())


def test_notifier_sends_in_order():
    got = []
    def send(url, content, mention):
        got.append((url, content, mention))
        return notify.Sent(204)

    run_notifier(send, ["a", "b"])
    assert [g[1] for g in got] == ["a", "b"]


def test_notifier_retries_429_then_gives_up_after_three_tries():
    calls = []

    def send(url, content, mention):
        calls.append(content)
        return notify.Sent(429, 0.0)

    run_notifier(send, ["a"])
    assert calls == ["a", "a", "a"]


def test_notifier_429_then_success():
    results = iter([notify.Sent(429, 0.0), notify.Sent(204)])
    calls = []

    def send(url, content, mention):
        calls.append(content)
        return next(results)

    run_notifier(send, ["a"])
    assert len(calls) == 2


def test_notifier_drops_other_errors_with_one_log_line_without_the_url(caplog):
    calls = []

    def send(url, content, mention):
        calls.append(content)
        return notify.Sent(500)

    with caplog.at_level(logging.INFO):
        run_notifier(send, ["a", "b"])
    assert calls == ["a", "b"]  # no retry on a 500
    assert len([r for r in caplog.records if "discord" in r.getMessage().lower()]) == 2
    assert "SECRET-TOKEN" not in caplog.text


def test_notifier_survives_a_sender_that_raises(caplog):
    calls = []

    def send(url, content, mention):
        calls.append(content)
        if content == "a":
            raise RuntimeError(f"boom {URL}")
        return notify.Sent(204)

    run_notifier(send, ["a", "b"])
    assert calls == ["a", "b"]


def test_notifier_spaces_messages():
    stamps = []

    def send(url, content, mention):
        import time
        stamps.append(time.monotonic())
        return notify.Sent(204)

    async def main():
        n = notify.Notifier(send, min_gap=0.2)
        n.start()
        n.post(URL, "a", None)
        n.post(URL, "b", None)
        await n.drain()
        await n.stop()

    asyncio.run(main())
    assert stamps[1] - stamps[0] >= 0.18


def test_notifier_queue_is_bounded():
    n = notify.Notifier(lambda *a: notify.Sent(204), min_gap=0, max_queued=3)
    for i in range(10):
        n.post(URL, str(i), None)  # not started: nothing drains
    assert n.queued == 3


def test_a_full_queue_drops_step_messages_before_problems():
    n = notify.Notifier(lambda *a: notify.Sent(204), min_gap=0, max_queued=3)
    n.post(URL, "step1", None, info=True)
    n.post(URL, "problem1", None)
    n.post(URL, "step2", None, info=True)
    n.post(URL, "step3", None, info=True)  # full: a new step message is dropped
    n.post(URL, "problem2", None)  # full: the oldest step message makes room
    n.post(URL, "problem3", None)  # full: the next one goes
    n.post(URL, "problem4", None)  # no step left: the oldest message goes
    assert [i[1] for i in n._queue._queue] == ["problem2", "problem3", "problem4"]
