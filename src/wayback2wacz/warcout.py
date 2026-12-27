"""Append captures to size-limited, resumable WARC files."""
from __future__ import annotations

from datetime import timezone
from pathlib import Path

from warcio.statusandheaders import StatusAndHeaders
from warcio.warcwriter import WARCWriter

from . import __version__
from .client import BASE, Capture
from .store import Store, clean_url


def urlkey(url: str) -> str:
    import surt  # slow to import, so only when needed

    try:
        return surt.surt(url)
    except Exception:  # surt raises assorted errors for malformed URLs
        return url


class WarcOutput:
    def __init__(self, folder: Path, store: Store, max_size: int):
        self.folder, self.max_size = folder, max_size
        folder.mkdir(parents=True, exist_ok=True)
        # After a crash or power cut, either side may be ahead of the other.
        for name in store.warc_sizes():
            path = folder / name
            store.requeue_beyond(name, path.stat().st_size if path.exists() else 0)
        sizes = store.warc_sizes()
        for path in folder.glob("data-*.warc.gz"):
            with open(path, "r+b") as fh:
                fh.truncate(sizes.get(path.name, 0))
        self.number = max((int(name[5:10]) for name in sizes), default=0)
        self._file = None

    def _writer(self) -> WARCWriter:
        if self._file and self._file.tell() >= self.max_size:
            self.close()
            self.number += 1
        if not self._file:
            self.name = f"data-{self.number:05d}.warc.gz"
            self._file = open(self.folder / self.name, "ab")
            writer = self._warc = WARCWriter(self._file, gzip=True)
            if self._file.tell() == 0:
                writer.write_record(writer.create_warcinfo_record(self.name, {
                    "software": f"wayback2wacz/{__version__}",
                    "format": "WARC File Format 1.0",
                    "description": "Captures exported from the Internet Archive Wayback Machine",
                }))
        return self._warc

    def write(self, capture: Capture) -> dict:
        """Write one response record and return its index fields."""
        writer = self._writer()
        url = clean_url(capture.url)
        date = capture.date.astimezone(timezone.utc)
        ts = date.strftime("%Y%m%d%H%M%S")
        record = writer.create_warc_record(
            url, "response", payload=capture.body, length=capture.length,
            warc_headers_dict={"WARC-Date": date.strftime("%Y-%m-%dT%H:%M:%SZ"),
                               "WARC-Source-URI": f"{BASE}/web/{ts}id_/{capture.url}"},
            http_headers=StatusAndHeaders(f"{capture.status} {capture.reason}".strip(),
                                          capture.headers, protocol="HTTP/1.1"))
        offset = self._file.tell()
        writer.write_record(record)
        self._file.flush()
        return {
            "saved_url": url, "saved_ts": ts, "urlkey": urlkey(url), "status": capture.status,
            "mime": mime_type(capture.headers),
            "digest": record.rec_headers.get_header("WARC-Payload-Digest"),
            "warc": self.name, "offset": offset, "length": self._file.tell() - offset,
        }

    def close(self) -> None:
        if self._file:
            self._file.close()
            self._file = None


def mime_type(headers: list[tuple[str, str]]) -> str:
    value = next((v for k, v in headers if k.lower() == "content-type"), "")
    return value.split(";", 1)[0].strip().lower()
