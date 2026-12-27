import httpx
import pytest

from wayback2wacz.client import CaptureError, TransientError, WaybackClient

MEMENTO = {"memento-datetime": "Wed, 01 Jan 2020 23:00:31 GMT",
           "link": '<http://example.com/>; rel="original"'}


def client(*responses, **kw):
    queue, seen = list(responses), []

    def handler(request):
        seen.append(request)
        item = queue.pop(0)
        if isinstance(item, Exception):
            raise item
        # Real transports return unread streams; content= would be pre-read.
        return httpx.Response(item.status_code, headers=item.headers, stream=httpx.ByteStream(item.content))
    c = WaybackClient(transport=httpx.MockTransport(handler), sleep=lambda s: None, **{"delay": 0, **kw})
    c.seen = seen
    return c


def test_fetch_restores_original_headers():
    c = client(httpx.Response(200, content=b"hi", headers={
        **MEMENTO, "content-type": "text/html", "x-archive-orig-server": "ECS",
        "x-archive-orig-content-length": "99", "content-security-policy": "x"}))
    cap = c.fetch("http://example.com/", "20200101230031")
    assert cap.body.read() == b"hi" and cap.date.year == 2020
    assert cap.headers == [("server", "ECS"), ("content-type", "text/html"), ("content-length", "2")]


def test_offline_page_is_retried_not_archived():
    offline = httpx.Response(200, text="<h1>Temporarily Offline</h1>")
    c = client(offline, httpx.ConnectError("x"), httpx.Response(200, content=b"ok", headers=MEMENTO))
    assert c.fetch("http://example.com/", "20200101230031").body.read() == b"ok"


def test_archived_error_status_is_a_capture():
    c = client(httpx.Response(503, content=b"", headers=MEMENTO))
    assert c.fetch("http://example.com/", "20200101230031").status == 503


def test_follows_wayback_redirect_but_keeps_archived_one():
    c = client(
        httpx.Response(302, headers={"location": "https://web.archive.org/web/20191231234501id_/http://www.example.com/"}),
        httpx.Response(301, headers={**MEMENTO, "location": "https://web.archive.org/web/20200101230031id_/https://example.com/a"}))
    cap = c.fetch("http://example.com/", "20200101000000")
    assert "20191231234501id_/http://www.example.com/" in str(c.seen[1].url)
    assert cap.status == 301 and ("location", "https://example.com/a") in cap.headers


def test_missing_oversized_and_exhausted():
    with pytest.raises(CaptureError):
        client(httpx.Response(404)).fetch("http://e.com/", "20200101000000")
    with pytest.raises(CaptureError):
        client(httpx.Response(200, content=b"12345", headers=MEMENTO), max_size=4).fetch("http://e.com/", "20200101000000")
    with pytest.raises(TransientError):
        client(httpx.Response(429), httpx.Response(429), retries=1).fetch("http://e.com/", "20200101000000")


def test_refused_connection_waits_long_and_says_so():
    pauses = []
    c = client(httpx.ConnectError("refused"), httpx.ConnectError("refused"), httpx.Response(404), delay=1,
               on_pause=lambda s, why: pauses.append((s, why)))
    with pytest.raises(CaptureError):
        c.fetch("http://e.com/", "20200101000000")
    assert pauses == [(60, "refused"), (120, "refused")]
    assert c.delay == 4  # doubled each time


def test_cdx_resume_key_paging():
    head = ["urlkey", "timestamp"]
    c = client(httpx.Response(200, json=[head, ["a", "1"], [], ["KEY"]]),
               httpx.Response(200, text="<html>offline"),
               httpx.Response(200, json=[head, ["b", "2"]]))
    got = list(c.list_captures("example.com"))
    assert got == [([{"urlkey": "a", "timestamp": "1"}], "KEY"), ([{"urlkey": "b", "timestamp": "2"}], None)]
    assert c.seen[2].url.params["resumeKey"] == "KEY"
