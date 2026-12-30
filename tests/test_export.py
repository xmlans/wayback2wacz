"""End-to-end exports against an in-memory Wayback Machine."""
import _thread
import gzip
import io
import json
import pathlib
import re
import threading
import time
import types
import zipfile
from datetime import datetime
from email.utils import format_datetime

import httpx
import pytest
from cdxj_indexer.main import CDXJIndexer
from warcio.archiveiterator import ArchiveIterator

from wayback2wacz import cli
from wayback2wacz.warcout import urlkey

PNG = b"\x89PNG fake"


class FakeWayback:
    def __init__(self):
        self.captures, self.requests, self.broken = {}, [], set()

    def add(self, ts, url, body=b"", mime="text/html", status=200, **headers):
        self.captures[url, ts] = (status, mime, body, headers)
        return self

    def __call__(self, request):
        self.requests.append(str(request.url))
        if request.url.path.startswith("/cdx/"):
            prefix = request.url.params["url"].rstrip("*")
            rows = [[urlkey(u), ts, u, m, str(s), str(hash(b)), str(len(b))]
                    for (u, ts), (s, m, b, _) in self.captures.items() if u.split("://")[1].startswith(prefix)]
            head = ["urlkey", "timestamp", "original", "mimetype", "statuscode", "digest", "length"]
            return httpx.Response(200, json=[head, *sorted(rows)] if rows else [])
        ts, url = re.match(r"https://web\.archive\.org/web/(\d{14})id_/(.*)", str(request.url)).groups()
        if url in self.broken:
            return httpx.Response(200, text="Temporarily Offline")
        times = [t for u, t in self.captures if u == url]
        if not times:
            return httpx.Response(404)
        near = min(times, key=lambda t: abs(int(t) - int(ts)))
        if near != ts:
            return httpx.Response(302, headers={"location": f"https://web.archive.org/web/{near}id_/{url}"})
        status, mime, body, headers = self.captures[url, ts]
        date = datetime.strptime(ts + "+0000", "%Y%m%d%H%M%S%z")
        return httpx.Response(status, stream=httpx.ByteStream(body), headers={
            "memento-datetime": format_datetime(date).replace("+0000", "GMT"),
            **({"content-type": mime} if mime else {}),
            "content-length": str(len(body)), "link": f'<{url}>; rel="original"', **headers})

    def run(self, *args):
        return cli.main([*map(str, args), "--delay", "0"], transport=httpx.MockTransport(self))


@pytest.fixture(autouse=True)
def no_backoff(monkeypatch):
    monkeypatch.setattr("wayback2wacz.client.MAX_PAUSE", 0)
    monkeypatch.setattr("wayback2wacz.client.BLOCKED_PAUSE", 0)


@pytest.fixture
def site():
    page = b'<title>Home</title><link rel=stylesheet href="http://cdn.net/s.css"><img src="/gone.png">'
    return (FakeWayback()
            .add("20150101000000", "http://e.com/", page)
            .add("20160101000000", "http://e.com/", page + b"v2")
            .add("20150102000000", "http://e.com/z", gzip.compress(b"<title>Zip</title>"), **{"content-encoding": "gzip"})
            .add("20150103000000", "http://e.com/old", b"", status=301, location="https://web.archive.org/web/20150103000000id_/http://e.com/")
            .add("20150104000000", "http://e.com/i.png", PNG, "image/png")
            .add("20150110000000", "http://cdn.net/s.css", b"a{b:url(d.png)}", "text/css")
            .add("20150111000000", "http://cdn.net/d.png", PNG, "image/png"))


def read(path):
    with zipfile.ZipFile(path) as z:
        assert z.testzip() is None
        files = {n: z.read(n) for n in z.namelist()}
        stored = {n for n in files if z.getinfo(n).compress_type == zipfile.ZIP_STORED}
    index = [line.split(" ", 2) for line in gzip.decompress(files["indexes/index.cdx.gz"]).decode().splitlines()]
    return files, stored, [(k, ts, json.loads(j)) for k, ts, j in index]


def check(path, tmp_path, monkeypatch):
    """Independent checks: official validator, rebuilt index, and every indexed offset."""
    import wacz.validate
    from wacz.main import main as wacz_main

    # wacz splits paths on "/", so give it POSIX paths on Windows too.
    class Posix:
        def __init__(self, root): self.root = pathlib.Path(root)
        def glob(self, pattern): return [p.as_posix() for p in self.root.glob(pattern)]
    with monkeypatch.context() as m:
        m.setattr(wacz.validate, "pathlib", types.SimpleNamespace(Path=Posix))
        assert wacz_main(["validate", "-f", str(path)]) == 0

    files, stored, index = read(path)
    warcs = sorted(n for n in files if n.startswith("archive/"))
    assert {*warcs, "indexes/index.cdx.gz"} <= stored
    folder = tmp_path / "unpacked"
    folder.mkdir(exist_ok=True)
    rebuilt = io.StringIO()
    for name in warcs:
        target = folder / name.split("/")[1]
        target.write_bytes(files[name])
        CDXJIndexer(rebuilt, str(target)).process_all()
    # The reference indexer also lists the warcinfo record, under the key "-".
    expected = [line for line in rebuilt.getvalue().splitlines() if not line.startswith("- ")]
    ours = gzip.decompress(files["indexes/index.cdx.gz"]).decode().splitlines()
    assert ours == sorted(expected, key=str.encode)
    for _, _, fields in index:
        data = files["archive/" + fields["filename"]][int(fields["offset"]):][:int(fields["length"])]
        record = next(iter(ArchiveIterator(io.BytesIO(data), check_digests="raise")))
        record.content_stream().read()
        assert record.rec_headers["WARC-Target-URI"] == fields["url"]
    return files, index


def test_full_export_with_assets(site, tmp_path, monkeypatch, capsys):
    out = tmp_path / "site.wacz"
    assert site.run("e.com/*", "-o", out, "--with-assets") == cli.OK
    files, index = check(out, tmp_path, monkeypatch)
    assert sorted((f["url"], ts) for _, ts, f in index) == sorted(site.captures)
    pages = [json.loads(line) for line in files["pages/pages.jsonl"].splitlines()]
    assert [(p["url"], p["title"]) for p in pages[1:]] == [
        ("http://e.com/", "Home"), ("http://e.com/z", "Zip"), ("http://e.com/", "Home")]
    package = json.loads(files["datapackage.json"])
    assert (package["mainPageUrl"], package["mainPageDate"]) == ("http://e.com/", "2016-01-01T00:00:00Z")
    assert not (tmp_path / "site.wacz.state").exists()
    assert "http://e.com/gone.png" in (tmp_path / "site.wacz.failures.csv").read_text("utf-8-sig")
    assert "Assets not in the Wayback Machine: 2" in capsys.readouterr().out


def test_without_assets_only_matching_urls(site, tmp_path):
    out = tmp_path / "a.wacz"
    assert site.run("e.com/*", "-o", out, "--mime", "text/*", "--status", "200", "--collapse", "yearly") == 0
    assert [(f["url"], ts[:4]) for _, ts, f in read(out)[2]] == [
        ("http://e.com/", "2015"), ("http://e.com/", "2016"), ("http://e.com/z", "2015")]


def test_latest_builds_one_snapshot_from_different_years(tmp_path, monkeypatch):
    site = (FakeWayback()
            .add("20100101000000", "http://e.com/", b"<title>old</title>")
            .add("20190101000000", "https://e.com/", b"<title>new</title>")
            .add("20230101000000", "http://e.com/", b"gone", status=404)
            .add("20120101000000", "http://e.com/a", b"<title>A</title>")
            .add("20110101000000", "http://e.com/moved", status=301, location="/x")
            .add("20130101000000", "http://e.com/moved", mime="", status=301, location="/y"))
    out = tmp_path / "a.wacz"
    assert site.run("e.com/*", "-o", out, "--collapse", "latest") == cli.OK
    files, index = check(out, tmp_path, monkeypatch)
    assert [(f["url"], ts[:4]) for _, ts, f in index] == [
        ("https://e.com/", "2019"), ("http://e.com/a", "2012"), ("http://e.com/moved", "2013")]


def test_failures_are_reported_then_retried(site, tmp_path, monkeypatch):
    out = tmp_path / "a.wacz"
    site.broken.add("http://e.com/z")
    assert site.run("e.com/*", "-o", out, "--retries", 1) == cli.INCOMPLETE
    assert "http://e.com/z" in (tmp_path / "a.wacz.failures.csv").read_text("utf-8-sig")
    assert len(read(out)[2]) == 4
    site.broken.clear()
    site.requests.clear()
    assert site.run("e.com/*", "-o", out) == cli.OK
    assert len(site.requests) == 1  # only the failed capture, no new listing
    assert len(check(out, tmp_path, monkeypatch)[1]) == 5
    assert sorted(p.name for p in tmp_path.iterdir()) == ["a.wacz", "unpacked"]


def test_resume_after_crash_discards_partial_record(site, tmp_path, monkeypatch):
    from wayback2wacz.warcout import WarcOutput
    out, real, calls = tmp_path / "a.wacz", WarcOutput.write, []

    def crash_on_third(self, capture):
        calls.append(1)
        if len(calls) == 3:
            self._writer()
            self._file.write(b"half a record")
            raise OSError("disk full")
        return real(self, capture)
    with monkeypatch.context() as m:
        m.setattr(WarcOutput, "write", crash_on_third)
        assert site.run("e.com/*", "-o", out) == cli.ERROR
    assert not out.exists()
    assert site.run("e.com/*", "-o", out) == cli.OK
    assert len(check(out, tmp_path, monkeypatch)[1]) == 5


def test_resume_after_power_cut_redownloads_lost_records(site, tmp_path, monkeypatch):
    out = tmp_path / "a.wacz"
    site.broken.add("http://e.com/z")
    site.run("e.com/*", "-o", out, "--retries", 1)
    site.broken.clear()
    warc = tmp_path / "a.wacz.state/archive/data-00000.warc.gz"
    warc.write_bytes(warc.read_bytes()[:-20])
    site.requests.clear()
    assert site.run("e.com/*", "-o", out) == cli.OK
    assert len(site.requests) == 2  # the failed capture and the truncated one
    assert len(check(out, tmp_path, monkeypatch)[1]) == 5


def test_pack_only_then_resume(site, tmp_path, monkeypatch, capsys):
    from wayback2wacz.warcout import WarcOutput
    out, real, calls = tmp_path / "a.wacz", WarcOutput.write, []
    assert site.run("e.com/*", "-o", out, "--pack-only") == cli.ERROR
    assert list(tmp_path.iterdir()) == []

    def stop_after_three(self, capture):
        calls.append(1)
        if len(calls) == 4:
            self._writer()
            self._file.write(b"half a record")
            raise OSError("stopped")
        return real(self, capture)
    with monkeypatch.context() as m:
        m.setattr(WarcOutput, "write", stop_after_three)
        assert site.run("e.com/*", "-o", out, "--with-assets", "--workers", 1) == cli.ERROR
    site.requests.clear()
    assert site.run("e.com/*", "-o", out, "--pack-only") == cli.OK  # other options do not matter
    assert site.requests == [] and "Not downloaded yet: 6" in capsys.readouterr().out
    assert len(check(out, tmp_path, monkeypatch)[1]) == 3
    assert site.run("e.com/*", "-o", out, "--with-assets") == cli.OK
    assert len(check(out, tmp_path, monkeypatch)[1]) == 7


def test_pack_only_while_the_job_is_running(site, tmp_path, monkeypatch):
    out, seen = tmp_path / "a.wacz", []
    real = cli.Progress.downloading

    def pack_midway(self, final=False):
        real(self, final)
        if not seen and self.store.count(None, "done") == 2:
            seen.append(site.run("e.com/*", "-o", out, "--pack-only"))
            assert len(check(out, tmp_path, monkeypatch)[1]) == 2
    monkeypatch.setattr(cli.Progress, "downloading", pack_midway)
    assert site.run("e.com/*", "-o", out) == cli.OK
    assert seen == [cli.OK] and len(check(out, tmp_path, monkeypatch)[1]) == 5


def test_outage_aborts_and_keeps_progress(tmp_path):
    site = FakeWayback()
    for i in range(20):
        site.add("20150101000000", f"http://e.com/{i}", b"x")
    site.broken = {u for u, _ in site.captures}
    out = tmp_path / "a.wacz"
    assert site.run("e.com/*", "-o", out, "--retries", 1) == cli.ERROR
    assert len(site.requests) < 20
    site.broken = set()
    assert site.run("e.com/*", "-o", out) == cli.OK
    assert len(read(out)[2]) == 20


def test_many_records_split_into_warcs_and_index_blocks(tmp_path, monkeypatch):
    site = FakeWayback()
    for i in range(700):
        site.add("20150101000000", f"http://e.com/{i}", b"x")
    real = cli.WarcOutput
    monkeypatch.setattr(cli, "WarcOutput", lambda folder, store, size: real(folder, store, 100_000))
    out = tmp_path / "a.wacz"
    assert site.run("e.com/*", "-o", out, "--workers", 4) == cli.OK
    files, index = check(out, tmp_path, monkeypatch)
    assert len(index) == 700 and len([n for n in files if n.startswith("archive/")]) > 1
    header, *blocks = files["indexes/index.idx"].decode().splitlines()
    assert header.startswith("!meta 0 ") and len(blocks) == 3
    for line in blocks:
        key, ts, info = line.split(" ", 2)
        info = json.loads(info)
        block = gzip.decompress(files["indexes/index.cdx.gz"][info["offset"]:][:info["length"]]).decode()
        assert block.startswith(f"{key} {ts} ")


def test_guards(site, tmp_path, capsys):
    out = tmp_path / "a.wacz"
    assert site.run("nothing.com/*", "-o", out) == cli.ERROR
    assert list(tmp_path.iterdir()) == []
    assert site.run("e.com/*", "-o", out, "--dry-run", "--limit", 2) == cli.OK
    shown = capsys.readouterr()
    assert "Estimated WACZ size" in shown.err and len(shown.out.splitlines()) == 2 and list(tmp_path.iterdir()) == []
    site.broken.add("http://e.com/z")
    site.run("e.com/*", "-o", out, "--retries", 1)
    assert site.run("e.com/*", "-o", out, "--collapse", "digest") == cli.ERROR  # different job
    site.broken.clear()
    assert site.run("e.com/*", "-o", out) == cli.OK
    assert site.run("e.com/*", "-o", out) == cli.ERROR  # would overwrite
    assert site.run("e.com/*", "-o", out, "--overwrite", "--max-size", 1) == cli.OK


def test_ctrl_c_stops_promptly_during_backoff_and_resumes(site, tmp_path, monkeypatch):
    out = tmp_path / "a.wacz"
    monkeypatch.setattr("wayback2wacz.client.BLOCKED_PAUSE", 30)
    refuse = True

    def handler(request):
        if refuse and request.url.path.startswith("/web/"):
            threading.Timer(0.5, _thread.interrupt_main).start()
            raise httpx.ConnectError("refused")
        return site(request)
    args = ["e.com/*", "-o", str(out), "--delay", "0"]
    start = time.monotonic()
    assert cli.main([*args, "--workers", "1"], transport=httpx.MockTransport(handler)) == cli.INTERRUPTED
    assert time.monotonic() - start < 10
    assert not out.exists()
    refuse = False
    assert cli.main(args, transport=httpx.MockTransport(handler)) == cli.OK
    assert len(read(out)[2]) == 5
