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
        raise argparse.ArgumentTypeError("日期格式应为 2015、2015-06 或 2015-06-30")
    return digits


def _positive(value: str) -> int:
    if not value.isdigit() or int(value) < 1:
        raise argparse.ArgumentTypeError("必须是正整数")
    return int(value)


def _delay(value: str) -> float:
    try:
        number = float(value)
    except ValueError:
        number = -1
    if not 0 <= number < 3600:
        raise argparse.ArgumentTypeError("必须是 0 到 3600 之间的秒数")
    return number


def parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="wayback2wacz", description="把 Wayback Machine 的存档保存为 WACZ 文件")
    p.add_argument("url", help='网址；整站用 "*.example.org"，目录用 "example.org/*"')
    p.add_argument("-o", "--output", required=True, type=Path, help="输出的 .wacz 文件")
    g = p.add_argument_group("选择存档")
    g.add_argument("--from", dest="start", type=_date, metavar="日期", help="起始日期，如 2015 或 2015-06-30")
    g.add_argument("--to", dest="end", type=_date, metavar="日期", help="结束日期（包含）")
    g.add_argument("--mime", action="append", default=[], metavar="类型", help='只要这种类型，如 "image/*"；可重复')
    g.add_argument("--status", action="append", default=[], metavar="状态码", help='只要这种状态码，如 200 或 "30?"；可重复')
    g.add_argument("--collapse", choices=COLLAPSE, default="none",
                   help="每个网址按内容或时间段去重，保留最早一份；latest 则只留最新的正常存档，"
                        "相当于最新的整站快照（默认 none，全部保留）")
    g.add_argument("--limit", type=_positive, metavar="N", help="最多选取 N 份存档（不含补全的素材）")
    g.add_argument("--with-assets", action="store_true", help="补全页面用到的图片、样式、脚本等，包括外站的")
    g.add_argument("--dry-run", action="store_true", help="只列出会下载的存档，不下载")
    g = p.add_argument_group("下载")
    g.add_argument("--workers", type=_positive, default=2, metavar="N", help="并发下载数（默认 2）")
    g.add_argument("--delay", type=_delay, default=1.0, metavar="秒",
                   help="两次请求的最小间隔（默认 1；太快会被 Wayback 暂时封锁）")
    g.add_argument("--retries", type=_positive, default=6, metavar="N", help="临时错误的重试次数（默认 6）")
    g.add_argument("--max-size", type=_positive, default=1024, metavar="MB", help="跳过更大的文件（默认 1024）")
    g.add_argument("--warc-size", type=_positive, default=1024, metavar="MB", help="单个 WARC 的大致上限（默认 1024）")
    g.add_argument("--proxy", metavar="URL", help="代理，如 socks5://127.0.0.1:1080")
    g.add_argument("--user-agent", default=USER_AGENT, metavar="UA", help="请求使用的 User-Agent")
    g = p.add_argument_group("输出")
    g.add_argument("--title", help="WACZ 的标题")
    g.add_argument("--description", default="", help="WACZ 的说明（Markdown）")
    g.add_argument("--overwrite", action="store_true", help="允许覆盖已有的输出文件")
    p.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    return p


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
            self._show(f"查询存档：已选 {self.store.count('main')} 份", final)

    def downloading(self, final=False) -> None:
        if not self._due(final):
            return
        count = self.store.count
        text = f"下载：剩余 {count(None, 'pending')}，已保存 {count(None, 'done')}"
        if count("asset"):
            text += f"（素材 {count('asset', 'done')}）"
        bad = count(None, "failed", "skipped", "missing")
        self._show(text + (f"，未取得 {bad}" if bad else ""), final)


def _paused(seconds: float, reason: str) -> None:
    print(f"\nWayback 暂时拒绝请求，等待 {seconds:.0f} 秒后重试（{reason}）", file=sys.stderr, flush=True)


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
        raise JobError(f"{state} 里有另一个未完成的任务（不同的条件：{changed}）。\n"
                       "请用原来的参数继续，或换一个输出文件名，或删除该目录后重新开始。")
    elif resuming:
        print("继续上次未完成的任务", file=sys.stderr)
        store.retry_unfinished()
    return store


def export(args: argparse.Namespace, transport=None) -> int:
    output: Path = args.output
    if output.suffix.lower() != ".wacz":
        output = output.with_name(output.name + ".wacz")
    state = output.with_name(output.name + ".state")
    report = output.with_name(output.name + ".failures.csv")
    query = Query(args.url, args.start, args.end, tuple(args.mime), tuple(args.status),
                  args.collapse, args.limit, args.with_assets)
    if output.exists() and not state.exists() and not args.overwrite and not args.dry_run:
        raise JobError(f"{output} 已存在；加 --overwrite 可覆盖")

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
        if args.dry_run:
            for r in store.db.execute("SELECT timestamp, url FROM captures ORDER BY id"):
                print(r["timestamp"], r["url"])
            return OK
        if not store.count("main"):
            store.close()
            shutil.rmtree(state)
            raise JobError("没有找到符合条件的存档")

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
            raise JobError(f"一份存档都没有下载成功，详见 {report}")
        print("打包中…", file=sys.stderr)
        build_wacz(store, state / "archive", output,
                   title=args.title or f"{args.url} (Wayback Machine)",
                   description=args.description, main_page=_main_page(store))
        retryable = store.count(None, "failed", "skipped")
        lost = store.count("main", "missing")
        absent = store.count("asset", "missing")
        saved = store.count(None, "done")
    finally:
        client.close()
        store.close()

    if not retryable:
        shutil.rmtree(state)
    print(f"已保存 {output}（{saved} 条记录，{output.stat().st_size / 1024**2:.1f} MB）")
    if absent:
        print(f"{absent} 个素材在 Wayback 中没有存档")
    if lost:
        print(f"{lost} 份存档无法取得")
    if retryable:
        print(f"{retryable} 份下载失败或超过大小上限；再次运行同一命令可重试")
    if problems:
        print(f"清单：{report}")
    return INCOMPLETE if retryable or lost else OK


def main(argv=None, transport=None) -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="replace")
    args = parser().parse_args(argv)
    try:
        return export(args, transport)
    except KeyboardInterrupt:
        print("\n已中断；再次运行同一命令可继续", file=sys.stderr)
        return INTERRUPTED
    except (Unavailable, TransientError) as exc:
        print(f"Wayback Machine 暂时不可用：{exc}\n进度已保存，稍后再次运行同一命令可继续", file=sys.stderr)
    except (JobError, CaptureError, OSError) as exc:
        print(f"错误：{exc}", file=sys.stderr)
    return ERROR
