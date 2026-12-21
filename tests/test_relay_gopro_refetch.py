"""Offline tests for relay_gopro_refetch (fakes only: no GoPro, R2 or YouTube)."""
import sqlite3
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import relay_gopro_refetch as r  # noqa: E402

BIG = 200_000_000  # above the plausibility floor
KEY = "cache/youtube/abc123/master.mp4"


def make_db(tmp_path, rows):
    p = tmp_path / "uploaded.db"
    con = sqlite3.connect(p)
    con.execute("CREATE TABLE uploads (media_id TEXT PRIMARY KEY, filename TEXT, captured_at TEXT,"
                " youtube_id TEXT, uploaded_at TEXT, checked_filename TEXT)")
    con.executemany("INSERT INTO uploads (media_id, youtube_id, uploaded_at) VALUES (?,?,?)", rows)
    con.commit()
    con.close()
    return str(p)


class FakeResp:
    def __init__(self, data, status=200, start=0, drop_after=None, chunk=50_000_000):
        self.status_code = status
        self.headers = {"Content-Length": str(len(data))}
        if status == 206:
            self.headers["Content-Range"] = f"bytes {start}-{start + len(data) - 1}/{start + len(data)}"
        self._data, self._drop, self._chunk = data, drop_after, chunk
        self.closed = False

    def iter_content(self, n):
        sent = 0
        while sent < len(self._data):
            if self._drop is not None and sent >= self._drop:
                raise ConnectionError("reset")
            piece = self._data[sent:sent + self._chunk]
            sent += len(piece)
            yield piece

    def close(self):
        self.closed = True


class FakeS3:
    def __init__(self, stored_size=None):
        self.parts, self.completed, self.aborted, self.deleted = {}, None, False, False
        self.stored_size, self.created = stored_size, False

    def create_multipart_upload(self, **kw):
        self.created = True
        return {"UploadId": "u1"}

    def upload_part(self, Body, PartNumber, **kw):
        self.parts[PartNumber] = bytes(Body)
        return {"ETag": f"e{PartNumber}"}

    def complete_multipart_upload(self, MultipartUpload, **kw):
        self.completed = MultipartUpload["Parts"]

    def abort_multipart_upload(self, **kw):
        self.aborted = True

    def head_object(self, **kw):
        n = sum(len(b) for b in self.parts.values())
        return {"ContentLength": n if self.stored_size is None else self.stored_size}

    def delete_object(self, **kw):
        self.deleted = True


def server(data, drops=()):
    """open_range(offset) for a server holding `data`; `drops` = list of
    byte counts after which successive responses fail."""
    calls = []
    drops = list(drops)

    def open_range(offset):
        calls.append(offset)
        body = data[offset:]
        drop = drops.pop(0) if drops else None
        return FakeResp(body, 206 if offset else 200, start=offset, drop_after=drop)
    open_range.calls = calls
    return open_range


class FakeGoPro:
    retry_errors = (OSError,)

    def __init__(self, data=b"x" * BIG, variations=None, login_exc=None, drops=(), item_size=0):
        self.data, self.drops, self._item = data, drops, item_size
        self.login_exc = login_exc
        self.logins = 0
        self._vars = variations if variations is not None else [
            {"label": "concat", "available": True, "url": "https://u/c", "file_size": len(data)},
            {"label": "source", "available": True, "url": "https://u/s", "file_size": len(data)},
        ]
        self.srv = server(data, drops)

    def login(self):
        self.logins += 1
        if self.login_exc:
            raise self.login_exc

    def item_size(self, media_id):
        return self._item

    def variations(self, media_id):
        return self._vars

    def open_range(self, url, offset):
        return self.srv(offset)


def refetcher(tmp_path, gopro, s3=None, rows=(("m1", "abc123", "2026-01-01"),), **kw):
    s3 = s3 or FakeS3()
    db = make_db(tmp_path, rows)
    return r.GoProRefetcher(db, s3, "bkt", gopro, sleep=lambda s: None, **kw), s3


def test_mapping_found_streams_to_r2(tmp_path):
    g = FakeGoPro()
    f, s3 = refetcher(tmp_path, g)
    res = f.fetch("abc123", KEY)
    assert res.ok and res.bytes == BIG
    assert s3.completed and not s3.aborted
    assert sum(len(b) for b in s3.parts.values()) == BIG
    assert len(s3.parts) == 3  # 64 MiB parts, last one short


def test_no_original_keep_written(tmp_path):
    class Spy(FakeS3):
        def put_object(self, **kw):
            raise AssertionError("original.keep must not be written")
    f, s3 = refetcher(tmp_path, FakeGoPro(), Spy())
    assert f.fetch("abc123", KEY).ok


def test_mapping_not_found_falls_back_without_gopro_call(tmp_path):
    g = FakeGoPro()
    f, s3 = refetcher(tmp_path, g)
    res = f.fetch("zzz", KEY)
    assert not res.ok and "mapping" in res.reason
    assert g.logins == 0 and not s3.created


def test_ambiguous_mapping_falls_back(tmp_path):
    f, _ = refetcher(tmp_path, FakeGoPro(), rows=(("m1", "abc123", "a"), ("m2", "abc123", "b")))
    assert not f.fetch("abc123", KEY).ok


def test_gopro_failure_falls_back_and_aborts_multipart(tmp_path):
    class Boom(FakeGoPro):
        def open_range(self, url, offset):
            raise RuntimeError("500 from gopro")
    f, s3 = refetcher(tmp_path, Boom())
    res = f.fetch("abc123", KEY)
    assert not res.ok and "RuntimeError" in res.reason and not s3.created


def test_failure_mid_stream_aborts_multipart(tmp_path):
    # drops forever -> retries exhausted -> abort, fall back
    g = FakeGoPro(drops=[0] * 20)
    f, s3 = refetcher(tmp_path, g)
    res = f.fetch("abc123", KEY)
    assert not res.ok
    assert s3.aborted and s3.completed is None


def test_dropped_connection_is_resumed_with_range(tmp_path):
    data = bytes(range(256)) * (BIG // 256)
    g = FakeGoPro(data=data, drops=[70_000_000, 30_000_000])
    f, s3 = refetcher(tmp_path, g)
    res = f.fetch("abc123", KEY)
    assert res.ok
    assert b"".join(s3.parts[i] for i in sorted(s3.parts)) == data  # no gap, no repeat
    assert g.srv.calls[0] == 0 and len(g.srv.calls) == 3 and g.srv.calls[1] > 0


def test_server_ignoring_range_falls_back(tmp_path):
    class NoRange(FakeGoPro):
        def open_range(self, url, offset):
            resp = FakeResp(self.data[offset:], 200, drop_after=(10_000_000 if offset == 0 else None))
            return resp
    f, s3 = refetcher(tmp_path, NoRange())
    res = f.fetch("abc123", KEY)
    assert not res.ok and "Range" in res.reason and s3.aborted


def test_truncated_body_aborts(tmp_path):
    class Short(FakeGoPro):
        def open_range(self, url, offset):
            resp = FakeResp(self.data, 200)
            resp.headers["Content-Length"] = str(len(self.data) + 5)  # promises more than it sends
            return resp
    f, s3 = refetcher(tmp_path, Short(drops=[]))
    res = f.fetch("abc123", KEY)
    assert not res.ok and s3.aborted and s3.completed is None


def test_wrong_stored_size_removes_object(tmp_path):
    f, s3 = refetcher(tmp_path, FakeGoPro(), FakeS3(stored_size=BIG - 1))
    res = f.fetch("abc123", KEY)
    assert not res.ok and "stored size" in res.reason and s3.deleted


def test_variant_size_mismatch_removes_object(tmp_path):
    v = [{"label": "concat", "available": True, "url": "u", "file_size": BIG * 3}]
    f, s3 = refetcher(tmp_path, FakeGoPro(variations=v))
    res = f.fetch("abc123", KEY)
    assert not res.ok and s3.deleted


def test_expired_login_falls_back_once_per_run(tmp_path):
    g = FakeGoPro(login_exc=r.SessionExpired("401"))
    f, s3 = refetcher(tmp_path, g)
    a = f.fetch("abc123", KEY)
    b = f.fetch("abc123", KEY)
    assert not a.ok and "expired" in a.reason and not b.ok
    assert g.logins == 1 and not s3.created


@pytest.mark.parametrize("variations,why", [
    ([{"label": "source", "available": True, "url": "u", "file_size": BIG}], "concat"),
    ([{"label": "concat", "available": False, "url": "u", "file_size": BIG}], "concat"),
    ([{"label": "concat", "available": True, "url": "u", "file_size": 5_000}], "implausible"),
    ([{"label": "concat", "available": True, "url": "u", "file_size": BIG},
      {"label": "source", "available": True, "url": "u2", "file_size": BIG * 2}], "90%"),
    ([{"label": "concat", "available": True, "url": "u", "file_size": BIG},
      {"label": "concat", "available": True, "url": "u2", "file_size": BIG}], "several"),
])
def test_non_concat_or_implausible_variant_falls_back(tmp_path, variations, why):
    f, s3 = refetcher(tmp_path, FakeGoPro(variations=variations))
    res = f.fetch("abc123", KEY)
    assert not res.ok and why in res.reason and not s3.created


def test_item_size_check_rejects_small_concat(tmp_path):
    f, s3 = refetcher(tmp_path, FakeGoPro(item_size=BIG * 2))
    assert not f.fetch("abc123", KEY).ok


def test_time_budget_defers_instead_of_falling_back(tmp_path):
    t = {"now": 0.0}
    f, s3 = refetcher(tmp_path, FakeGoPro(), clock=lambda: t["now"], budget_seconds=10)
    t["now"] = 11
    res = f.fetch("abc123", KEY)
    assert not res.ok and res.defer


def test_part_size_keeps_60gb_under_10000_parts():
    for total in (20e9, 52e9, 60e9, 120e9):
        ps = r.choose_part_size(int(total))
        assert -(-int(total) // ps) < r.MAX_PARTS
        assert ps >= r.MIN_PART_SIZE
    with pytest.raises(r.Fallback):
        r.choose_part_size(60 * 1024**4)


def test_lookup_is_read_only_and_missing_db(tmp_path):
    assert r.lookup_media_id(str(tmp_path / "nope.db"), "abc123") is None
    db = make_db(tmp_path, [("m1", "abc123", "x")])
    assert r.lookup_media_id(db, "abc123") == "m1"
    assert r.lookup_media_id(db, "") is None


def test_error_reasons_never_contain_signed_urls(tmp_path):
    class Boom(FakeGoPro):
        def open_range(self, url, offset):
            raise RuntimeError("403 Client Error for url: https://cdn.example/x?Signature=SECRET&Key=1 done")
    f, _ = refetcher(tmp_path, Boom())
    res = f.fetch("abc123", KEY)
    assert "SECRET" not in res.reason and "https://" not in res.reason
