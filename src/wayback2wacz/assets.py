"""Find a page's title and the files it needs, in archived HTML and CSS."""
from __future__ import annotations

import re
from html import unescape
from html.parser import HTMLParser
from typing import IO
from urllib.parse import urljoin, urlsplit

import httpx

from .client import REPLAY_URL
from .store import clean_url

HTML = {"text/html", "application/xhtml+xml"}
CSS = {"text/css"}
MAX_PARSE = 10 * 1024 * 1024

CSS_URL = re.compile(r"""url\(\s*(?:"([^"]*)"|'([^']*)'|([^)"'\s]*))\s*\)""", re.I)
CSS_IMPORT = re.compile(r"""@import\s+(?:"([^"]+)"|'([^']+)')""", re.I)
CSS_COMMENT = re.compile(r"/\*.*?\*/", re.S)
SRCSET = re.compile(r"\s*([^\s,]\S*[^\s,]|[^\s,])(?:\s+[^,]*)?(?:,|$)")
META_CHARSET = re.compile(rb"""<meta[^>]+charset\s*=\s*["']?\s*([\w-]+)""", re.I)

LINK_RELS = {"stylesheet", "icon", "apple-touch-icon", "apple-touch-icon-precomposed", "mask-icon",
             "manifest", "preload", "modulepreload"}
SRC_TAGS = {"img", "script", "iframe", "frame", "embed", "audio", "video", "source", "track", "input"}


def decode(data: bytes, content_type: str) -> str:
    declared = re.search(r"charset\s*=\s*[\"']?([\w-]+)", content_type, re.I)
    meta = META_CHARSET.search(data[:4096])
    names = [declared.group(1)] if declared else []
    names += [meta.group(1).decode()] if meta else []
    # Many old Chinese pages are GBK without saying so.
    for name in [*names, "utf-8", "gb18030"]:
        try:
            return data.decode("gb18030" if name.lower() in ("gb2312", "gbk") else name)
        except (LookupError, UnicodeDecodeError):
            continue
    return data.decode("latin-1")


def css_links(text: str) -> list[str]:
    text = CSS_COMMENT.sub("", text)
    return [next(filter(None, m), "") for pattern in (CSS_URL, CSS_IMPORT) for m in pattern.findall(text)]


class _Page(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.base, self.title, self.links = "", None, []
        self._inside = None

    def handle_starttag(self, tag, attrs):
        a = {k: v or "" for k, v in reversed(attrs)}  # the first duplicate wins
        if tag == "title" and self.title is None:
            self._inside, self.title = "title", ""
        elif tag == "style":
            self._inside = "style"
        elif tag == "base" and not self.base:
            self.base = a.get("href", "")
        elif tag == "link" and LINK_RELS & set(a.get("rel", "").lower().split()):
            self.links.append(a.get("href", ""))
        elif tag == "object":
            self.links.append(a.get("data", ""))
        elif tag == "image":  # SVG
            self.links.append(a.get("href") or a.get("xlink:href", ""))
        if tag in SRC_TAGS:
            self.links += [a.get("src", ""), a.get("data-src", "")]
        for name in ("srcset", "data-srcset", "imagesrcset"):
            self.links += SRCSET.findall(a.get(name, ""))
        self.links += [a.get("poster", ""), a.get("background", "")]
        self.links += css_links(a.get("style", ""))

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)
        if self._inside == tag:
            self._inside = None

    def handle_endtag(self, tag):
        if tag == self._inside:
            self._inside = None

    def handle_data(self, data):
        if self._inside == "title":
            self.title += data
        elif self._inside == "style":
            self.links += css_links(data)


def resolve(base: str, links: list[str]) -> list[str]:
    found = {}
    for link in links:
        link = re.sub(r"[\t\r\n]", "", unescape(link)).strip()
        if not link or link.startswith("#"):
            continue
        try:
            url = urljoin(base, link)
            parts = urlsplit(url)
            if parts.scheme not in ("http", "https") or not parts.hostname:
                continue
        except ValueError:
            continue
        if not REPLAY_URL.match(url):
            found[clean_url(url)] = None
    return list(found)


def inspect(url: str, mime: str, headers: list[tuple[str, str]], body: IO[bytes],
            length: int) -> tuple[str | None, list[str]]:
    """Return (title, asset URLs). The body is rewound afterwards."""
    if mime not in HTML | CSS or length > MAX_PARSE:
        return None, []
    values = {k.lower(): v for k, v in headers}
    data = body.read()
    body.seek(0)
    if "content-encoding" in values:
        try:
            data = httpx.Response(200, headers={"content-encoding": values["content-encoding"]},
                                  content=data).content
        except httpx.DecodingError:
            return None, []
    text = decode(data, values.get("content-type", ""))
    if mime in CSS:
        return None, resolve(url, css_links(text))
    page = _Page()
    try:
        page.feed(text)
        page.close()
    except AssertionError:
        pass  # html.parser gives up on some malformed markup; keep what was found
    title = " ".join(page.title.split()) if page.title else None
    return title, resolve(urljoin(url, page.base) if page.base else url, page.links)
