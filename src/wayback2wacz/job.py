"""Run one export: list captures, then download them into WARC files."""
from __future__ import annotations

from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from dataclasses import dataclass
from typing import Callable

from .assets import inspect
from .client import Capture, CaptureError, Stopped, TooLarge, TransientError, WaybackClient
from .store import RevisitResolver, Store, clean_url, pick_latest, wanted
from .warcout import WarcOutput, mime_type

MAX_ASSET_DEPTH = 3


class Unavailable(Exception):
    """Too many downloads in a row failed; Wayback is probably down."""


@dataclass(frozen=True)
class Query:
    url: str
    start: str | None = None
    end: str | None = None
    mimes: tuple[str, ...] = ()
    statuses: tuple[str, ...] = ()
    collapse: str = "none"
    limit: int | None = None
    with_assets: bool = False


def list_captures(client: WaybackClient, store: Store, query: Query,
                  report: Callable[[], None] = lambda: None) -> None:
    if store.get("listed"):
        return
    resolver = RevisitResolver()
    for rows, resume in client.list_captures(query.url, query.start, query.end, store.get("resume")):
        rows = [resolver.resolve(row) for row in rows]
        rows = [r for r in rows if wanted(r, query.mimes, query.statuses)]
        carry = None
        if query.collapse == "latest":
            rows, carry = pick_latest(rows, store.get("carry"))
            if carry and not resume:
                rows, carry = [*rows, carry], None
        store.add_main(rows, query.collapse, query.limit, resume=resume, carry=carry)
        report()
        if query.limit is not None and store.count("main") >= query.limit:
            break
    store.set(listed=True)


def download(client: WaybackClient, store: Store, warc: WarcOutput, *, with_assets: bool,
             workers: int, report: Callable[[], None] = lambda: None) -> None:
    known = store.saved_keys()  # read by workers, changed only by this thread

    def work(row) -> tuple[Capture, str | None, list[str]] | None:
        capture = client.fetch(row["url"], row["timestamp"], lambda u, ts: (clean_url(u), ts) in known)
        if capture is None:
            return None
        try:
            title, links = (inspect(capture.url, mime_type(capture.headers), capture.headers,
                                    capture.body, capture.length)
                            if capture.status == 200 else (None, []))
        except BaseException:
            capture.body.close()
            raise
        follow = with_assets and row["depth"] < MAX_ASSET_DEPTH
        return capture, title, links if follow else []

    failures = 0
    running = {}
    pool = ThreadPoolExecutor(workers)
    try:
        while True:
            if len(running) < workers:
                active = {row["id"] for row in running.values()}
                for row in store.pending(active, workers - len(running)):
                    running[pool.submit(work, row)] = row
            if not running:
                return
            # A short timeout lets Ctrl+C through on Windows.
            for future in wait(running, 0.25, FIRST_COMPLETED).done:
                row = running.pop(future)
                try:
                    result = future.result()
                except TransientError as exc:
                    store.finish(row["id"], "failed", str(exc))
                    failures += 1
                    if failures >= max(5, workers * 2):
                        raise Unavailable(str(exc)) from exc
                except TooLarge as exc:
                    store.finish(row["id"], "skipped", str(exc))
                except CaptureError as exc:
                    store.finish(row["id"], "missing", str(exc))
                    failures = 0
                else:
                    failures = 0
                    if result is None:
                        store.finish(row["id"], "duplicate")
                    else:
                        _save(store, warc, known, row, *result)
                report()
    finally:
        client.stop()
        pool.shutdown(wait=True, cancel_futures=True)


def _save(store: Store, warc: WarcOutput, known: set, row, capture: Capture,
          title: str | None, links: list[str]) -> None:
    with capture.body:
        key = clean_url(capture.url), capture.date.strftime("%Y%m%d%H%M%S")
        if key in known:
            store.finish(row["id"], "duplicate")
            return
        record = warc.write(capture)
    store.saved(row["id"], {**record, "title": title}, links, row["depth"] + 1)
    known.add(key)


__all__ = ["Query", "Stopped", "Unavailable", "download", "list_captures"]
