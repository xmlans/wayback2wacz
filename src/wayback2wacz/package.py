"""Turn the downloaded WARC files into a single WACZ 1.1.1 file."""
from __future__ import annotations

import gzip
import hashlib
import json
import os
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from typing import BinaryIO, Iterator

from . import __version__
from .store import Store

LINES_PER_BLOCK = 300
CHUNK = 1024 * 1024


def iso(ts: str) -> str:
    return datetime.strptime(ts, "%Y%m%d%H%M%S").strftime("%Y-%m-%dT%H:%M:%SZ")


def cdxj_lines(store: Store) -> Iterator[str]:
    for r in store.index_rows():
        fields = {"url": r["saved_url"], "mime": r["mime"], "status": str(r["status"]),
                  "digest": r["digest"], "length": str(r["length"]), "offset": str(r["offset"]),
                  "filename": r["warc"]}
        if not r["mime"]:
            del fields["mime"]
        yield f"{r['urlkey']} {r['saved_ts']} {json.dumps(fields)}\n"


def page_lines(store: Store) -> Iterator[str]:
    yield json.dumps({"format": "json-pages-1.0", "id": "pages", "title": "All Pages"}) + "\n"
    for r in store.page_rows():
        page = {"id": hashlib.sha1(f"{r['saved_ts']}/{r['saved_url']}".encode()).hexdigest()[:20],
                "url": r["saved_url"], "ts": iso(r["saved_ts"]), "title": r["title"] or r["saved_url"]}
        yield json.dumps(page, ensure_ascii=False) + "\n"


class _Entry:
    """A file inside the ZIP that is hashed while it is written."""

    def __init__(self, out: BinaryIO):
        self._out, self._hash, self.size = out, hashlib.sha256(), 0

    def write(self, data: bytes) -> None:
        self._out.write(data)
        self._hash.update(data)
        self.size += len(data)

    @property
    def digest(self) -> str:
        return "sha256:" + self._hash.hexdigest()


class _Package:
    def __init__(self, path: Path):
        self.zip = zipfile.ZipFile(path, "w")
        self.now = datetime.now(timezone.utc)
        self.resources: list[dict] = []

    def add(self, name: str, chunks, *, compress: bool, size: int = 0) -> str:
        info = zipfile.ZipInfo(name, self.now.timetuple()[:6])
        info.compress_type = zipfile.ZIP_DEFLATED if compress else zipfile.ZIP_STORED
        info.external_attr = 0o644 << 16
        info.file_size = size  # lets zipfile choose ZIP64 for large WARCs
        with self.zip.open(info, "w") as out:
            entry = _Entry(out)
            for chunk in chunks:
                entry.write(chunk)
        self.resources.append({"name": name.rsplit("/", 1)[-1], "path": name,
                               "hash": entry.digest, "bytes": entry.size})
        return entry.digest


def _read(path: Path, size: int) -> Iterator[bytes]:
    with open(path, "rb") as fh:
        while size and (chunk := fh.read(min(size, CHUNK))):
            size -= len(chunk)
            yield chunk


def _index_blocks(store: Store, idx: list[str]) -> Iterator[bytes]:
    """Yield gzip blocks of CDXJ lines, adding one lookup line per block to idx."""
    idx.append("!meta 0 " + json.dumps({"format": "cdxj-gzip-1.0", "filename": "index.cdx.gz"}) + "\n")
    offset, block = 0, []

    def flush() -> bytes:
        data = gzip.compress("".join(block).encode(), mtime=0)
        prefix = block[0].split("{", 1)[0].strip()
        idx.append(f"{prefix} " + json.dumps({
            "offset": offset, "length": len(data),
            "digest": "sha256:" + hashlib.sha256(data).hexdigest()}) + "\n")
        return data

    for line in cdxj_lines(store):
        block.append(line)
        if len(block) == LINES_PER_BLOCK:
            data = flush()
            yield data
            offset, block = offset + len(data), []
    if block:
        yield flush()


def build_wacz(store: Store, archive: Path, output: Path, *, title: str, description: str,
               main_page: tuple[str, str] | None) -> None:
    partial = output.with_name(output.name + ".part")
    package = _Package(partial)
    with package.zip:
        # Stop at the last recorded capture: a running or crashed job may have written more.
        for name, size in sorted(store.warc_sizes().items()):
            package.add(f"archive/{name}", _read(archive / name, size), compress=False, size=size)
        idx: list[str] = []
        package.add("indexes/index.cdx.gz", _index_blocks(store, idx), compress=False)
        package.add("indexes/index.idx", (line.encode() for line in idx), compress=True)
        package.add("pages/pages.jsonl", (line.encode() for line in page_lines(store)), compress=True)

        datapackage = {
            "profile": "data-package", "wacz_version": "1.1.1", "title": title,
            "description": description, "created": package.now.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "software": f"wayback2wacz {__version__}", "resources": list(package.resources)}
        if main_page:
            datapackage["mainPageUrl"], datapackage["mainPageDate"] = main_page[0], iso(main_page[1])
        data = json.dumps(datapackage, ensure_ascii=False, indent=2).encode()
        digest = package.add("datapackage.json", [data], compress=True)
        package.add("datapackage-digest.json",
                    [json.dumps({"path": "datapackage.json", "hash": digest}).encode()], compress=True)
    os.replace(partial, output)
