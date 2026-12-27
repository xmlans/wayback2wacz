"""Access to the Wayback Machine: CDX listing and raw capture downloads."""
from __future__ import annotations

import re
import tempfile
import threading
import time
from dataclasses import dataclass
from datetime import datetime
from email.utils import parsedate_to_datetime
from typing import IO, Callable, Iterator

import httpx

from . import __version__

BASE = "https://web.archive.org"
USER_AGENT = f"wayback2wacz/{__version__} (+https://github.com/xmlans/wayback2wacz)"
# Wayback refuses connections from an address that sent too many requests.
# Knocking again too early prolongs the block.
BLOCKED_PAUSE = 60
MAX_PAUSE = 120
MAX_DELAY = 8.0
SPOOL_SIZE = 8 * 1024 * 1024
REPLAY_URL = re.compile(r"^(?:https?://web\.archive\.org)?/web/(\d{14})[a-z_]*/(.+)$", re.S)
# Describe the transfer from Wayback rather than the archived payload.
DROPPED = {"content-length", "content-encoding", "transfer-encoding"}


class CaptureError(Exception):
    """This capture cannot be fetched; retrying will not help."""


class TooLarge(CaptureError):
    """The capture exceeds the configured size limit."""


class Stopped(Exception):
    """The client was asked to stop."""


class TransientError(Exception):
    """Wayback is unavailable or throttling; retrying may help."""


@dataclass
class Capture:
    url: str
    date: datetime
    status: int
    reason: str
    headers: list[tuple[str, str]]
    body: IO[bytes]
    length: int


def original_headers(headers: httpx.Headers, length: int) -> list[tuple[str, str]]:
    """Rebuild the archived response headers from a raw replay response."""
    items = headers.multi_items()
    prefix = "x-archive-orig-"
    result = [(k[len(prefix):], v) for k, v in items if k.startswith(prefix)]
    result = [(k, v) for k, v in result if k not in DROPPED]
    present = {k for k, _ in result}
    for name in ("content-type", "location"):
        if name in headers and name not in present:
            value = headers[name]
            match = REPLAY_URL.match(value) if name == "location" else None
            result.append((name, match.group(2) if match else value))
    # The body is stored exactly as received, so keep its actual encoding.
    if "content-encoding" in headers:
        result.append(("content-encoding", headers["content-encoding"]))
    result.append(("content-length", str(length)))
    return result


class WaybackClient:
    def __init__(self, *, delay=1.0, retries=6, max_size=1024**3, proxy=None,
                 user_agent=USER_AGENT, transport=None, sleep=None,
                 on_pause: Callable[[float, str], None] = lambda seconds, reason: None):
        self._http = httpx.Client(
            timeout=httpx.Timeout(60, connect=15), proxy=proxy, transport=transport,
            headers={"User-Agent": user_agent, "Accept-Encoding": "identity"})
        self.delay, self.retries, self.max_size = delay, retries, max_size
        self._on_pause = on_pause
        self._stop = threading.Event()
        self._sleep = sleep or self._nap
        self._lock = threading.Lock()
        self._next_start = 0.0

    def close(self) -> None:
        self._http.close()

    def stop(self) -> None:
        """Make every worker give up at its next wait or received chunk."""
        self._stop.set()

    def _nap(self, seconds: float) -> None:
        # Windows delivers Ctrl+C only between waits, so keep each one short.
        end = time.monotonic() + seconds
        while (left := end - time.monotonic()) > 0 and not self._stop.wait(min(left, 0.25)):
            pass

    def _wait_turn(self) -> None:
        with self._lock:
            now = time.monotonic()
            start = max(now, self._next_start)
            self._next_start = start + self.delay
        if start > now:
            self._sleep(start - now)
        if self._stop.is_set():
            raise Stopped

    def _retrying(self, action):
        for attempt in range(self.retries + 1):
            self._wait_turn()
            try:
                return action()
            except (httpx.TransportError, TransientError) as exc:
                if attempt == self.retries:
                    raise TransientError(str(exc) or type(exc).__name__) from exc
                pause = max(min(2.0 ** (attempt + 1), MAX_PAUSE), getattr(exc, "retry_after", 0))
                if isinstance(exc, httpx.ConnectError):
                    pause = max(pause, BLOCKED_PAUSE * (attempt + 1))
                # Hold back every worker, not only this one.
                with self._lock:
                    now = time.monotonic()
                    extended = now + pause > self._next_start + 1
                    self._next_start = max(self._next_start, now + pause)
                    if extended and isinstance(exc, httpx.ConnectError):
                        self.delay = max(self.delay, min(self.delay * 2, MAX_DELAY))
                if extended and pause >= 10:
                    self._on_pause(pause, str(exc) or type(exc).__name__)

    @staticmethod
    def _transient(resp: httpx.Response) -> TransientError:
        exc = TransientError(f"Wayback returned HTTP {resp.status_code} without a capture")
        value = resp.headers.get("retry-after", "")
        exc.retry_after = min(int(value), 600) if value.isdigit() else 0
        return exc

    def list_captures(self, url: str, start=None, end=None, resume=None,
                      page_size=10000) -> Iterator[tuple[list[dict], str | None]]:
        """Yield (rows, resume_key) batches; the last batch has no resume key."""
        while True:
            params = {"url": url, "output": "json", "limit": page_size, "showResumeKey": "true",
                      "from": start, "to": end, "resumeKey": resume}
            params = {k: v for k, v in params.items() if v is not None}

            def action():
                resp = self._http.get(f"{BASE}/cdx/search/cdx", params=params)
                if resp.status_code in (400, 403, 404):
                    raise CaptureError(f"CDX query rejected: HTTP {resp.status_code}")
                try:
                    data = resp.json()
                except ValueError:
                    data = None
                if resp.status_code != 200 or not isinstance(data, list):
                    raise self._transient(resp)
                return data

            data, resume = self._retrying(action), None
            if len(data) >= 2 and data[-2] == []:
                resume = data[-1][0]
                data = data[:-2]
            yield [dict(zip(data[0], row)) for row in data[1:]] if data else [], resume
            if not resume:
                return

    def fetch(self, url: str, timestamp: str,
              known: Callable[[str, str], bool] = lambda url, timestamp: False) -> Capture | None:
        """Download the unmodified capture of url nearest to timestamp.

        Returns None if Wayback redirects to a capture that is already known.
        """
        for _ in range(6):
            target = f"{BASE}/web/{timestamp}id_/{url.replace('#', '%23')}"
            result = self._retrying(lambda: self._fetch_once(target, url))
            if isinstance(result, Capture):
                return result
            timestamp, url = result
            if known(url, timestamp):
                return None
        raise CaptureError("too many Wayback redirects")

    def _fetch_once(self, target: str, url: str) -> Capture | tuple[str, str]:
        with self._http.stream("GET", target) as resp:
            if "memento-datetime" not in resp.headers:
                match = REPLAY_URL.match(resp.headers.get("location", ""))
                if resp.is_redirect and match:
                    return match.group(1), match.group(2)
                if resp.status_code in (400, 403, 404, 451):
                    raise CaptureError(f"no capture available: HTTP {resp.status_code}")
                raise self._transient(resp)
            declared = resp.headers.get("content-length", "")
            if self.max_size and declared.isdigit() and int(declared) > self.max_size:
                raise TooLarge(f"{declared} bytes, over the {self.max_size}-byte limit")
            body, length = tempfile.SpooledTemporaryFile(max_size=SPOOL_SIZE), 0
            try:
                for chunk in resp.iter_raw():
                    if self._stop.is_set():
                        raise Stopped
                    length += len(chunk)
                    if self.max_size and length > self.max_size:
                        raise TooLarge(f"larger than the {self.max_size}-byte limit")
                    body.write(chunk)
            except BaseException:
                body.close()
                raise
            body.seek(0)
            original = resp.links.get("original", {}).get("url", url)
            return Capture(original, parsedate_to_datetime(resp.headers["memento-datetime"]),
                           resp.status_code, resp.reason_phrase,
                           original_headers(resp.headers, length), body, length)
