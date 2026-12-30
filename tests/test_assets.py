from io import BytesIO

import pytest

from wayback2wacz.assets import inspect
from wayback2wacz.store import RevisitResolver, clean_url, wanted

HTML_PAGE = """<html><head><base href="/dir/"><title> A &amp;
 B </title><link rel="Stylesheet" href="s.css"><link rel="canonical" href="no.html">
<style>body{background:url('bg.png')} /* url(no.png) */ @import "i.css";</style></head>
<body style="background:url(st.png)" background="old.gif"><a href="no2.html">x</a>
<img src="a.png?x=1&amp;y=2" srcset="b.png 1x, c,d.png 2x"><img src="data:image/png;base64,AA==">
<script src="//cdn.example.net/x.js">var a = '<img src="no3.png">';</script>
<iframe src="f.html"></iframe><video poster="p.jpg"></video><img src="http://[bad"></body></html>"""


def names(mime, text, headers=()):
    data = text if isinstance(text, bytes) else text.encode()
    return inspect("http://e.com/a/b", mime, list(headers), BytesIO(data), len(data))


def test_html():
    title, links = names("text/html", HTML_PAGE)
    assert title == "A & B"
    d = "http://e.com/dir/"
    assert set(links) == {d + n for n in ("s.css", "bg.png", "i.css", "st.png", "old.gif", "a.png?x=1&y=2",
                                          "b.png", "c,d.png", "f.html", "p.jpg")} | {"http://cdn.example.net/x.js"}


def test_css_and_other_types():
    assert names("text/css", "@import url(x.css); a{b:url( \"../y.png\" )}")[1] == [
        "http://e.com/a/x.css", "http://e.com/y.png"]
    assert names("image/png", b"\x89") == (None, [])


@pytest.mark.parametrize("data, headers", [
    ("<title>中文</title>".encode("gbk"), []),
    ("<meta charset=gb2312><title>中文</title>".encode("gbk"), []),
    ("<title>中文</title>".encode("big5"), [("Content-Type", "text/html; charset=big5")]),
    ("<title>中文</title>".encode(), [("content-type", "text/html; charset=nonsense")]),
])
def test_title_charsets(data, headers):
    assert names("text/html", data, headers)[0] == "中文"


@pytest.mark.parametrize("url, expected", [
    ("http://e.com:80/a#b", "http://e.com/a"), ("https://e.com:443", "https://e.com/"),
    ("http://e.com:8080/", "http://e.com:8080/"), ("http://e.com:80?x", "http://e.com/?x"),
    ("https://e.com:80/", "https://e.com:80/"), ("http://e.com/x:80/", "http://e.com/x:80/")])
def test_clean_url(url, expected):
    assert clean_url(url) == expected


def test_revisits_take_type_from_earlier_row():
    def row(key, digest, mime, status):
        return {"urlkey": key, "digest": digest, "mimetype": mime, "statuscode": status, "length": "1"}
    r = RevisitResolver()
    r.resolve(row("a", "D", "image/png", "200"))
    assert not wanted(r.resolve(row("a", "D", "warc/revisit", "-")), ["text/*"], [])
    assert wanted(r.resolve(row("a", "D", "warc/revisit", "-")), ["image/*"], ["2*"])
    assert wanted(r.resolve(row("b", "D", "warc/revisit", "-")), ["text/*"], ["200"])  # unknown: kept
