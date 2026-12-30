"""Command line interface."""
from __future__ import annotations

import argparse
import csv
import re
import shutil
import sys
import time
from dataclasses import asdict
from pathlib import Path

from . import __version__
from .client import USER_AGENT, CaptureError, TransientError, WaybackClient
from .job import Query, Unavailable, download, list_captures
from .package import build_wacz
from .store import COLLAPSE, Store
from .warcout import WarcOutput

OK, ERROR, USAGE, INCOMPLETE, INTERRUPTED = 0, 1, 2, 3, 130


class JobError(Exception):
    pass


def _date(value: str) -> str:
    digits = re.sub(r"[-:T ]", "", value)
    if not re.fullmatch(r"\d{4}(\d\d){0,5}", digits):
        raise argparse.ArgumentTypeError("expected a date such as 2015, 2015-06 or 2015-06-30")
    return digits


def _positive(value: str) -> int:
    if not value.isdigit() or int(value) < 1:
        raise argparse.ArgumentTypeError("expected a positive whole number")
    return int(value)


def _delay(value: str) -> float:
    try:
        number = float(value)
    except ValueError:
        number = -1
    if not 0 <= number < 3600:
        raise argparse.ArgumentTypeError("expected a number of seconds from 0 to 3600")
    return number


def parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="wayback2wacz", description="Save Wayback Machine captures as a WACZ file.")
    p.add_argument("url",
                   help='a URL; "example.org/*" for everything under it, "*.example.org" to include subdomains')
    p.add_argument("-o", "--output", required=True, type=Path, help="the .wacz file to write")
    g = p.add_argument_group("choosing captures")
    g.add_argument("--from", dest="start", type=_date, metavar="DATE",
                   help="earliest date, such as 2015 or 2015-06-30")
    g.add_argument("--to", dest="end", type=_date, metavar="DATE", help="latest date (inclusive)")
    g.add_argument("--mime", action="append", default=[], metavar="TYPE",
                   help='only this media type, such as "image/*"; repeatable')
    g.add_argument("--status", action="append", default=[], metavar="CODE",
                   help='only this HTTP status, such as 200 or "30?"; repeatable')
    g.add_argument("--collapse", choices=COLLAPSE, default="none",
                   help="keep only the first capture of each URL per distinct content (digest) or period; "
                        "latest keeps the newest working capture of each URL instead, giving a snapshot "
                        "of the whole site (default: none, keep all)")
    g.add_argument("--limit", type=_positive, metavar="N", help="choose at most N captures, not counting assets")
    g.add_argument("--with-assets", action="store_true",
                   help="also save the images, styles, scripts etc. that pages use, even from other sites")
    g.add_argument("--dry-run", action="store_true",
                   help="list the chosen captures and the estimated size without downloading")
    g = p.add_argument_group("downloading")
    g.add_argument("--workers", type=_positive, default=2, metavar="N", help="parallel downloads (default: 2)")
    g.add_argument("--delay", type=_delay, default=1.0, metavar="SECONDS",
                   help="minimum time between requests (default: 1; Wayback blocks faster clients for a while)")
    g.add_argument("--retries", type=_positive, default=6, metavar="N",
                   help="retries after a temporary error (default: 6)")
    g.add_argument("--max-size", type=_positive, default=1024, metavar="MB",
                   help="skip larger files (default: 1024)")
    g.add_argument("--warc-size", type=_positive, default=1024, metavar="MB",
                   help="approximate size limit of each WARC inside the WACZ (default: 1024)")
    g.add_argument("--proxy", metavar="URL", help="proxy, such as socks5://127.0.0.1:1080")
    g.add_argument("--user-agent", default=USER_AGENT, metavar="UA", help="User-Agent to send")
    g = p.add_argument_group("output")
    g.add_argument("--title", help="title of the WACZ")
    g.add_argument("--description", default="", help="description of the WACZ (Markdown)")
    g.add_argument("--overwrite", action="store_true", help="replace an existing output file")
    g.add_argument("--pack-only", action="store_true",
                   help="write a WACZ from what an unfinished job has saved so far, without downloading; "
                        "the job can still be resumed")
    p.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    return p


def _size(count: int) -> str:
    size, unit = count / 1024, "KB"
    for bigger in ("MB", "GB", "TB"):
        if size < 1024:
            break
        size, unit = size / 1024, bigger
    return f"{size:.1f} {unit}"


def _show_estimate(store: Store, with_assets: bool) -> None:
    if not (estimate := store.get("estimate")):
        return
    known, unknown = estimate
    text = f"Estimated WACZ size: about {_size(known)}"
    if unknown:
        text += f", plus {unknown} of unknown size"
    if with_assets:
        text += " (not counting assets, which are found only while downloading)"
    print(text, file=sys.stderr)


class Progress:
    def __init__(self, store: Store):
        self.store, self.last = store, 0.0
        self.live = sys.stderr.isatty()

    def _due(self, final: bool) -> bool:
        """Checked before counting, which is slow for large jobs."""
        now = time.monotonic()
        if not final and now - self.last < (1 if self.live else 15):
            return False
        self.last = now
        return True

    def _show(self, text: str, final: bool) -> None:
        if self.live:  # trailing spaces cover a longer previous line
            print(f"\r{text}{' ' * 12}", end="\n" if final else "", file=sys.stderr, flush=True)
        else:
            print(text, file=sys.stderr, flush=True)

    def listing(self, final=False) -> None:
        if self._due(final):
            self._show(f"Listing captures: {self.store.count('main')} chosen", final)

    def downloading(self, final=False) -> None:
        if not self._due(final):
            return
        count = self.store.count
        text = f"Downloading: {count(None, 'pending')} left, {count(None, 'done')} saved"
        if count("asset"):
            text += f" (assets: {count('asset', 'done')})"
        bad = count(None, "failed", "skipped", "missing")
        self._show(text + (f", {bad} not retrieved" if bad else ""), final)


def _paused(seconds: float, reason: str) -> None:
    print(f"\nWayback is refusing requests; retrying in {seconds:.0f} seconds ({reason})", file=sys.stderr, flush=True)


def _main_page(store: Store) -> tuple[str, str] | None:
    """The shortest page URL, at its latest capture."""
    pages = [(r["saved_url"], r["saved_ts"]) for r in store.page_rows()]
    if not pages:
        return None
    url = min((u for u, _ in pages), key=lambda u: (len(u.split("://", 1)[-1]), u))
    return url, max(ts for u, ts in pages if u == url)


def _write_report(path: Path, problems) -> None:
    if not problems:
        path.unlink(missing_ok=True)
        return
    # The BOM makes Excel read the file as UTF-8.
    with open(path, "w", newline="", encoding="utf-8-sig") as fh:
        out = csv.writer(fh)
        out.writerow(["state", "kind", "timestamp", "url", "error"])
        out.writerows([r["state"], r["kind"], r["timestamp"], r["url"], r["error"]] for r in problems)


def _open_store(state: Path, query: Query) -> Store:
    resuming = (state / "state.db").exists()
    state.mkdir(parents=True, exist_ok=True)
    store = Store(state / "state.db")
    settings = asdict(query)
    settings = {k: list(v) if isinstance(v, tuple) else v for k, v in settings.items()}
    saved = store.get("query")
    if saved is None:
        store.set(query=settings)
    elif saved != settings:
        changed = ", ".join(k for k in settings if saved.get(k) != settings[k])
        store.close()
        raise JobError(f"{state} holds an unfinished job with different options ({changed}).\n"
                       "Use the original options to resume it, choose another output file, "
                       "or delete that folder to start over.")
    elif resuming:
        print("Resuming the unfinished job", file=sys.stderr)
        store.retry_unfinished()
    return store


def _package(store: Store, state: Path, output: Path, args: argparse.Namespace) -> None:
    print("Packaging...", file=sys.stderr)
    build_wacz(store, state / "archive", output,
               title=args.title or f"{store.get('query')['url']} (Wayback Machine)",
               description=args.description, main_page=_main_page(store))


def pack_only(args: argparse.Namespace, state: Path, output: Path) -> int:
    if not (state / "state.db").exists():
        raise JobError(f"there is no unfinished job at {state}")
    store = Store(state / "state.db")
    try:
        store.requeue_lost(state / "archive")
        store.freeze()
        saved = store.count(None, "done")
        left = store.count(None, "pending", "failed", "skipped")
        if not saved:
            raise JobError("nothing has been downloaded yet")
        _package(store, state, output, args)
    finally:
        store.close()
    print(f"Saved {output} (records: {saved}, {_size(output.stat().st_size)})")
    print(f"Not downloaded yet: {left}; run the same command without --pack-only to continue,\n"
          f"or delete {state} if this is enough")
    return OK


def export(args: argparse.Namespace, transport=None) -> int:
    output: Path = args.output
    if output.suffix.lower() != ".wacz":
        output = output.with_name(output.name + ".wacz")
    state = output.with_name(output.name + ".state")
    report = output.with_name(output.name + ".failures.csv")
    query = Query(args.url, args.start, args.end, tuple(args.mime), tuple(args.status),
                  args.collapse, args.limit, args.with_assets)
    if args.pack_only:
        return pack_only(args, state, output)
    if output.exists() and not state.exists() and not args.overwrite and not args.dry_run:
        raise JobError(f"{output} already exists; use --overwrite to replace it")

    client = WaybackClient(delay=args.delay, retries=args.retries, max_size=args.max_size * 1024**2,
                           proxy=args.proxy, user_agent=args.user_agent, transport=transport, on_pause=_paused)
    if args.dry_run:
        store = Store(":memory:")
    else:
        store = _open_store(state, query)
    progress = Progress(store)
    try:
        list_captures(client, store, query, progress.listing)
        progress.listing(final=True)
        if store.count("main"):
            _show_estimate(store, args.with_assets)
        if args.dry_run:
            for r in store.db.execute("SELECT timestamp, url FROM captures ORDER BY id"):
                print(r["timestamp"], r["url"])
            return OK
        if not store.count("main"):
            store.close()
            shutil.rmtree(state)
            raise JobError("no matching captures found")

        warc = WarcOutput(state / "archive", store, args.warc_size * 1024**2)
        try:
            download(client, store, warc, with_assets=args.with_assets, workers=args.workers,
                     report=progress.downloading)
        finally:
            warc.close()
            progress.downloading(final=True)

        problems = store.problems()
        _write_report(report, problems)
        if not store.count("main", "done"):
            raise JobError(f"no capture could be downloaded; see {report}")
        _package(store, state, output, args)
        retryable = store.count(None, "failed", "skipped")
        lost = store.count("main", "missing")
        absent = store.count("asset", "missing")
        saved = store.count(None, "done")
    finally:
        client.close()
        store.close()

    if not retryable:
        shutil.rmtree(state)
    print(f"Saved {output} (records: {saved}, {_size(output.stat().st_size)})")
    if absent:
        print(f"Assets not in the Wayback Machine: {absent}")
    if lost:
        print(f"Captures that could not be retrieved: {lost}")
    if retryable:
        print(f"Failed or over the size limit: {retryable}; run the same command again to retry")
    if problems:
        print(f"Details: {report}")
    return INCOMPLETE if retryable or lost else OK


def main(argv=None, transport=None) -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="replace")
    args = parser().parse_args(argv)
    try:
        return export(args, transport)
    except KeyboardInterrupt:
        print("\nInterrupted; run the same command again to resume", file=sys.stderr)
        return INTERRUPTED
    except (Unavailable, TransientError) as exc:
        print(f"The Wayback Machine is unavailable: {exc}\nProgress is saved; run the same command later to resume", file=sys.stderr)
    except (JobError, CaptureError, OSError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
    return ERROR
