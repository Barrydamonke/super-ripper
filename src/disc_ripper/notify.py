"""Discord notifications: post a short message to a webhook.

The webhook URL contains a secret token, so it is never logged and never put in an error message
(urllib's errors can carry it). Posting is best-effort: a Discord outage must never stop a rip.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import urllib.error
import urllib.request
from collections.abc import Callable
from typing import NamedTuple

log = logging.getLogger(__name__)

TIMEOUT = 10.0
MAX_CHARS = 2000
WEBHOOK_PREFIXES = ("https://discord.com/api/webhooks/", "https://discordapp.com/api/webhooks/")
_MENTION = re.compile(r"^(role:)?(\d{1,25})$")


class Sent(NamedTuple):
    """What Discord answered: an HTTP status, or 0 when it could not be reached."""

    status: int
    retry_after: float = 0.0

    @property
    def ok(self) -> bool:
        return 200 <= self.status < 300


def valid_mention(text: str) -> bool:
    return not text or _MENTION.match(text) is not None


def _mention_parts(mention: str | None) -> tuple[str, dict]:
    """(text to put in front of the message, allowed_mentions): only the one named user or role can be pinged."""
    found = _MENTION.match((mention or "").strip())
    if found is None:
        return "", {"parse": []}
    if found.group(1):
        return f"<@&{found.group(2)}> ", {"parse": [], "roles": [found.group(2)]}
    return f"<@{found.group(2)}> ", {"parse": [], "users": [found.group(2)]}


def post_discord(url: str, content: str, mention: str | None = None, timeout: float = TIMEOUT) -> Sent:
    """Post one message. Blocks (run it off the event loop); never raises."""
    prefix, allowed = _mention_parts(mention)
    body = json.dumps({"content": (prefix + content)[:MAX_CHARS], "allowed_mentions": allowed}).encode()
    request = urllib.request.Request(
        url, data=body, method="POST",
        headers={"Content-Type": "application/json", "User-Agent": "disc-ripper"})
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:  # noqa: S310 (admin-set URL)
            return Sent(int(response.status))
    except urllib.error.HTTPError as exc:
        retry = 0.0
        if exc.code == 429:
            try:
                retry = float(json.loads(exc.read(10_000)).get("retry_after", 1))
            except Exception:
                retry = 1.0
        return Sent(exc.code, retry)
    except Exception:  # timeouts, DNS, refused, bad URL: the error text may hold the URL, so say nothing of it
        return Sent(0)


class Notifier:
    """A queue drained by one background task, so callers never wait. At most one message per min_gap seconds;
    a 429 is retried after Discord's retry_after (up to max_tries); any other failure drops the message."""

    def __init__(self, send: Callable[[str, str, str | None], Sent], *, min_gap: float = 2.0,
                 max_tries: int = 3, max_queued: int = 50):
        self._send = send
        self.min_gap = min_gap
        self.max_tries = max_tries
        self._queue: asyncio.Queue = asyncio.Queue(maxsize=max_queued)
        self._task: asyncio.Task | None = None

    @property
    def queued(self) -> int:
        return self._queue.qsize()

    def start(self) -> None:
        if self._task is None:
            self._task = asyncio.get_running_loop().create_task(self._run(), name="discord notifier")

    async def stop(self) -> None:
        task, self._task = self._task, None
        if task is not None:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    def post(self, url: str, content: str, mention: str | None, info: bool = False) -> None:
        """Queue a message; never blocks. A full queue drops "every step" (info) messages first, so a problem or a
        needs-you message is never lost behind them."""
        item = (url, content, mention, info)
        try:
            self._queue.put_nowait(item)
            return
        except asyncio.QueueFull:
            pass
        if not info:
            pending = self._queue._queue  # a deque; only touched on the loop, with no await in between
            for i, old in enumerate(pending):
                if old[3]:
                    del pending[i]
                    self._queue.task_done()
                    self._queue.put_nowait(item)
                    log.warning("discord: too many messages waiting; dropped a step message")
                    return
            pending.popleft()
            self._queue.task_done()
            self._queue.put_nowait(item)
        log.warning("discord: too many messages waiting; dropped one")

    async def drain(self) -> None:
        """Wait until everything queued has been handled (tests)."""
        await self._queue.join()

    async def _deliver(self, url: str, content: str, mention: str | None) -> None:
        for attempt in range(1, self.max_tries + 1):
            try:
                result = await asyncio.to_thread(self._send, url, content, mention)
            except Exception as exc:  # the sender is swappable; its message may hold the URL
                log.warning("discord: sending failed (%s)", type(exc).__name__)
                return
            if result.ok:
                return
            if result.status == 429 and attempt < self.max_tries:
                await asyncio.sleep(min(max(result.retry_after, 0.0), 30.0))
                continue
            what = "couldn't be reached" if result.status == 0 else f"answered {result.status}"
            log.warning("discord: message dropped (Discord %s)", what)
            return

    async def _run(self) -> None:
        while True:
            url, content, mention, _info = await self._queue.get()
            try:
                await self._deliver(url, content, mention)
                if self.min_gap:
                    await asyncio.sleep(self.min_gap)
            finally:
                self._queue.task_done()
