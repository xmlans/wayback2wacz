import pytest

from wayback2wacz.job import Query, list_captures
from wayback2wacz.store import Store


def row(key, ts, status="200", digest="D", mime="text/html", length="100"):
    return {"urlkey": key, "timestamp": ts, "original": f"http://{key}/", "mimetype": mime,
            "statuscode": status, "digest": digest, "length": length}


ROWS = [row("a", "2001"), row("a", "2002", "404"), row("b", "2001"), row("b", "2003"),
        row("b", "2004", "-", mime="warc/revisit"), row("b", "2005", "302"), row("c", "2001", "404"),
        row("c", "2002", "404")]
LATEST = [("http://a/", "2001"), ("http://b/", "2004"), ("http://c/", "2002")]


class Listing:
    """Serves ROWS in batches; optionally fails once at one of them."""

    def __init__(self, size, fail_at=None):
        self.size, self.fail_at = size, fail_at

    def list_captures(self, url, start, end, resume):
        at = int(resume or 0)
        while True:
            if at == self.fail_at:
                self.fail_at = None
                raise ConnectionError
            upto = at + self.size
            yield ROWS[at:upto], str(upto) if upto < len(ROWS) else None
            if upto >= len(ROWS):
                return
            at = upto


def queued(store):
    return [tuple(r) for r in store.db.execute("SELECT url, timestamp FROM captures ORDER BY id")]


@pytest.mark.parametrize("size", range(1, 10))
def test_latest_does_not_depend_on_batch_boundaries(size):
    store = Store(":memory:")
    list_captures(Listing(size), store, Query("x", collapse="latest"))
    assert queued(store) == LATEST


@pytest.mark.parametrize("fail_at", [1, 2, 3, 6, 7])
def test_latest_survives_interrupted_listing(tmp_path, fail_at):
    listing = Listing(1, fail_at)
    store = Store(tmp_path / "s.db")
    with pytest.raises(ConnectionError):
        list_captures(listing, store, Query("x", collapse="latest"))
    store.close()
    store = Store(tmp_path / "s.db")
    list_captures(listing, store, Query("x", collapse="latest"))
    assert queued(store) == LATEST
    store.close()


def test_latest_with_limit():
    store = Store(":memory:")
    list_captures(Listing(3), store, Query("x", collapse="latest", limit=2))
    assert queued(store) == LATEST[:2]


def test_size_estimate(tmp_path):
    rows = [row("a", "2001", length="1000"), row("a", "2002", "-", mime="warc/revisit", length="50"),
            row("b", "2001", "-", mime="warc/revisit", length="60"), row("c", "2001", length="-")]

    class Rows(Listing):
        def list_captures(self, url, start, end, resume):
            yield rows[:1], "1"
            yield rows[1:], None
    store = Store(":memory:")
    list_captures(Rows(1), store, Query("x"))
    assert store.get("estimate") == [2000, 2]  # an unchanged capture is stored in full
    store = Store(":memory:")
    list_captures(Rows(1), store, Query("x", collapse="yearly", limit=1))
    assert store.get("estimate") == [1000, 0]
    store = Store(":memory:")
    store.set(resume="1")  # listing begun by a version without estimates
    store.add_main(rows, "none", None, resume=None)
    assert store.get("estimate") is None
