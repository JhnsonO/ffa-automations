"""Offline tests for relay_gopro_refetch (fakes only: no GoPro, R2 or YouTube)."""
import sqlite3
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import relay_gopro_refetch as r  # noqa: E402

BIG = 200_000_000  # above the plausibility floor
KEY = "cache/youtube/abc123/master.mp4"
DUR = 3600_000  # ms the app says YouTube has


def make_db(tmp_path, rows):
    p = tmp_path / "uploaded.db"
    p.unlink(missing_ok=True)
    con = sqlite3.connect(p)
    con.execute("CREATE TABLE uploads (media_id TEXT PRIMARY KEY, filename TEXT, captured_at TEXT,"
                " youtube_id TEXT, uploaded_at TEXT, checked_filename TEXT)")
    con.executemany("INSERT INTO uploads (media_id, youtube_id, uploaded_at, filename) VALUES (?,?,?,?)", rows)
    con.commit()
    con.close()
    return str(p)


class FakeResp:
    def __init__(self, data, status=200, start=0, total=None, drop_after=None, etag='"e1"',
                 chunk=50_000_000, content_range=True):
        self.status_code = status
        self.headers = {"Content-Length": str(len(data))}
        if etag:
            self.headers["ETag"] = etag
        if status == 206 and content_range:
            tot = total if total is not None else start + len(data)
            self.headers["Content-Range"] = f"bytes {start}-{start + len(data) - 1}/{tot}"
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
    def __init__(self, stored_size=None, head_fails=False, delete_fails=False):
        self.parts, self.completed, self.aborted, self.deleted = {}, None, False, False
        self.stored_size, self.created = stored_size, False
        self.head_fails, self.delete_fails = head_fails, delete_fails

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
        if self.head_fails:
            raise RuntimeError("boom")
        n = sum(len(b) for b in self.parts.values())
        return {"ContentLength": n if self.stored_size is None else self.stored_size}

    def delete_object(self, **kw):
        if self.delete_fails:
            raise RuntimeError("boom")
        self.deleted = True


class FakeGoPro:
    retry_errors = (OSError,)

    def __init__(self, data=b"x" * BIG, variations=None, login_exc=None, drops=(), item_size=0,
                 duration=3600.0, etag='"e1"', resume_etag=None, resume_total=None,
                 resume_status=206, expire_on=()):
        self.data, self.drops, self._item = data, list(drops), item_size
        self.login_exc, self.logins = login_exc, 0
        self.duration, self.etag = duration, etag
        self.resume_etag = resume_etag or etag
        self.resume_total, self.resume_status = resume_total, resume_status
        self.expire_on = list(expire_on)  # open-call indexes that answer 403
        self.calls, self.validators, self.urls_given = [], [], 0
        self._vars = variations if variations is not None else [
            {"label": "concat", "available": True, "url": "https://u/c", "file_size": len(data)},
            {"label": "source", "available": True, "url": "https://u/s", "file_size": len(data)},
        ]

    def login(self):
        self.logins += 1
        if self.login_exc:
            raise self.login_exc

    def item_size(self, media_id):
        return self._item

    def variations(self, media_id):
        self.urls_given += 1
        return self._vars

    def probe_duration(self, url):
        return self.duration

    def open_range(self, url, offset, validator=None):
        idx = len(self.calls)
        self.calls.append(offset)
        self.validators.append(validator)
        if idx in self.expire_on:
            raise r.LinkExpired()
        body = self.data[offset:]
        drop = self.drops.pop(0) if self.drops else None
        if offset == 0:
            return FakeResp(body, 200, drop_after=drop, etag=self.etag)
        if self.resume_status != 206:
            return FakeResp(self.data, self.resume_status, drop_after=drop, etag=self.resume_etag)
        return FakeResp(body, 206, start=offset, total=self.resume_total, drop_after=drop,
                        etag=self.resume_etag)


ROWS = (("m1", "abc123", "2026-01-01", "GX010123.MP4"),)


def refetcher(tmp_path, gopro, s3=None, rows=ROWS, **kw):
    s3 = s3 or FakeS3()
    db = make_db(tmp_path, rows)
    return r.GoProRefetcher(db, s3, "bkt", gopro, sleep=lambda s: None, **kw), s3


def go(f, ref="abc123", dur=DUR):
    return f.fetch(ref, KEY, dur)


def test_mapping_found_streams_to_r2(tmp_path):
    f, s3 = refetcher(tmp_path, FakeGoPro())
    res = go(f)
    assert res.ok and res.bytes == BIG
    assert s3.completed and not s3.aborted
    assert sum(len(b) for b in s3.parts.values()) == BIG
    assert len(s3.parts) == 3


def test_no_original_keep_written(tmp_path):
    class Spy(FakeS3):
        def put_object(self, **kw):
            raise AssertionError("original.keep must not be written")
    f, _ = refetcher(tmp_path, FakeGoPro(), Spy())
    assert go(f).ok


def test_mapping_not_found_falls_back_without_gopro_call(tmp_path):
    g = FakeGoPro()
    f, s3 = refetcher(tmp_path, g)
    res = go(f, "zzz")
    assert not res.ok and "mapping" in res.reason
    assert g.logins == 0 and not s3.created


def test_ambiguous_mapping_falls_back(tmp_path):
    rows = (("m1", "abc123", "a", "GX010123.MP4"), ("m2", "abc123", "b", "GX010123.MP4"))
    f, _ = refetcher(tmp_path, FakeGoPro(), rows=rows)
    assert not go(f).ok


@pytest.mark.parametrize("name", ["GS010404.360", "1J5rJcbPh5Xx8allwUybS7EqlnM9aXFn7.360",
                                  "manual_upload_20260101_120000.mp4", "joined.mp4", "", None,
                                  "GX010123.MOV", "GS010404.MP4", "gs010404.mp4"])
def test_non_standard_files_never_use_gopro(tmp_path, name):
    g = FakeGoPro()
    f, s3 = refetcher(tmp_path, g, rows=(("m1", "abc123", "x", name),))
    res = go(f)
    assert not res.ok and "standard" in res.reason
    assert g.logins == 0 and not s3.created


@pytest.mark.parametrize("name", ["GX010123.MP4", "GH010001.mp4", "GOPR1234.MP4", "GP012345.MP4"])
def test_standard_gopro_names_allowed(tmp_path, name):
    f, _ = refetcher(tmp_path, FakeGoPro(), rows=(("m1", "abc123", "x", name),))
    assert go(f).ok


@pytest.mark.parametrize("dur", [None, 0])
def test_missing_duration_uses_youtube(tmp_path, dur):
    g = FakeGoPro()
    f, s3 = refetcher(tmp_path, g)
    res = go(f, dur=dur)
    assert not res.ok and "duration" in res.reason and not s3.created and g.logins == 0


def test_duration_mismatch_falls_back_before_any_multipart(tmp_path):
    f, s3 = refetcher(tmp_path, FakeGoPro(duration=3500.0))
    res = go(f)
    assert not res.ok and "duration" in res.reason and not s3.created


def test_duration_within_one_second_ok_and_unprobeable_falls_back(tmp_path):
    f, _ = refetcher(tmp_path, FakeGoPro(duration=3600.9))
    assert go(f).ok
    f, s3 = refetcher(tmp_path, FakeGoPro(duration=None))
    res = go(f)
    assert not res.ok and not s3.created


def test_gopro_failure_falls_back(tmp_path):
    class Boom(FakeGoPro):
        def open_range(self, url, offset, validator=None):
            raise RuntimeError("500 from gopro https://x/y?Signature=SECRET")
    f, s3 = refetcher(tmp_path, Boom())
    res = go(f)
    assert not res.ok and "RuntimeError" in res.reason and not s3.created
    assert "SECRET" not in res.reason


def test_reasons_never_contain_signed_query_strings(tmp_path):
    import requests

    class Boom(FakeGoPro):
        def open_range(self, url, offset, validator=None):
            raise requests.exceptions.ConnectionError(
                "HTTPSConnectionPool(host='cdn', port=443): Max retries exceeded with url: "
                "/p/file.mp4?Signature=TOPSECRET&Expires=1 (Caused by ...)")
    f, _ = refetcher(tmp_path, Boom())
    res = go(f)
    assert "TOPSECRET" not in res.reason and "Signature" not in res.reason
    assert "TOPSECRET" not in r.scrub("Max retries exceeded with url: /p?Signature=TOPSECRET&x=1")


def test_retries_exhausted_aborts_multipart(tmp_path):
    f, s3 = refetcher(tmp_path, FakeGoPro(drops=[0] * 20))
    res = go(f)
    assert not res.ok and s3.aborted and s3.completed is None


def test_dropped_connection_is_resumed_with_range_and_if_range(tmp_path):
    data = bytes(range(256)) * (BIG // 256)
    g = FakeGoPro(data=data, drops=[70_000_000, 30_000_000])
    f, s3 = refetcher(tmp_path, g)
    assert go(f).ok
    assert b"".join(s3.parts[i] for i in sorted(s3.parts)) == data
    assert g.calls[0] == 0 and len(g.calls) == 3 and g.calls[1] > 0
    assert g.validators[1] == '"e1"'  # If-Range sent


@pytest.mark.parametrize("kw,why", [
    (dict(resume_etag='"other"'), "ETag"),
    (dict(resume_total=BIG + 5), "Content-Range"),
    (dict(resume_status=200), "resume refused"),
])
def test_resume_never_splices_different_files(tmp_path, kw, why):
    g = FakeGoPro(drops=[70_000_000], **kw)
    f, s3 = refetcher(tmp_path, g)
    res = go(f)
    assert not res.ok and why in res.reason
    assert s3.aborted and s3.completed is None


def test_resume_without_validator_falls_back(tmp_path):
    g = FakeGoPro(drops=[70_000_000], etag=None)
    f, s3 = refetcher(tmp_path, g)
    res = go(f)
    assert not res.ok and "resume safely" in res.reason and s3.aborted


def test_resume_missing_content_range_falls_back(tmp_path):
    class NoCR(FakeGoPro):
        def open_range(self, url, offset, validator=None):
            if offset:
                self.calls.append(offset)
                return FakeResp(self.data[offset:], 206, start=offset, content_range=False)
            return super().open_range(url, offset, validator)
    f, s3 = refetcher(tmp_path, NoCR(drops=[70_000_000]))
    assert not go(f).ok and s3.aborted


def test_truncated_body_aborts_without_completing(tmp_path):
    class Short(FakeGoPro):
        def open_range(self, url, offset, validator=None):
            resp = FakeResp(self.data, 200)
            resp.headers["Content-Length"] = str(len(self.data) + 5)
            return resp
    f, s3 = refetcher(tmp_path, Short())
    res = go(f)
    assert not res.ok and s3.aborted and s3.completed is None


def test_size_mismatch_detected_before_multipart_exists(tmp_path):
    v = [{"label": "concat", "available": True, "url": "u", "file_size": BIG * 3}]
    f, s3 = refetcher(tmp_path, FakeGoPro(variations=v))
    res = go(f)
    assert not res.ok and not s3.created and not s3.deleted


def test_confirmed_wrong_stored_size_removes_object(tmp_path):
    f, s3 = refetcher(tmp_path, FakeGoPro(), FakeS3(stored_size=BIG - 1))
    res = go(f)
    assert not res.ok and s3.deleted


def test_failed_head_keeps_good_file(tmp_path):
    f, s3 = refetcher(tmp_path, FakeGoPro(), FakeS3(head_fails=True))
    res = go(f)
    assert res.ok and s3.completed and not s3.deleted


def test_failed_delete_is_reported_honestly(tmp_path):
    f, s3 = refetcher(tmp_path, FakeGoPro(), FakeS3(stored_size=BIG - 1, delete_fails=True))
    res = go(f)
    assert not res.ok and "REMOVAL FAILED" in res.reason


def test_expired_login_falls_back_once_per_run(tmp_path):
    g = FakeGoPro(login_exc=r.SessionExpired("401"))
    f, s3 = refetcher(tmp_path, g)
    a, b = go(f), go(f)
    assert not a.ok and "expired" in a.reason and not b.ok
    assert g.logins == 1 and not s3.created


def test_expired_link_gets_one_fresh_link_and_resumes(tmp_path):
    data = bytes(range(256)) * (BIG // 256)
    g = FakeGoPro(data=data, drops=[70_000_000], expire_on=[1])  # 2nd open (the resume) is 403
    f, s3 = refetcher(tmp_path, g)
    res = go(f)
    assert res.ok and b"".join(s3.parts[i] for i in sorted(s3.parts)) == data
    assert g.urls_given == 2


def test_expired_link_twice_only_affects_that_ref_not_the_run(tmp_path):
    rows = (("m1", "abc123", "a", "GX010123.MP4"), ("m2", "def456", "b", "GX010124.MP4"))
    g = FakeGoPro(expire_on=[0, 1])
    f, _ = refetcher(tmp_path, g, rows=rows)
    a = go(f)
    assert not a.ok and "link expired" in a.reason
    b = go(f, "def456")
    assert b.ok and g.logins == 1  # next ref still uses GoPro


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
    res = go(f)
    assert not res.ok and why in res.reason and not s3.created


def test_item_size_check_rejects_small_concat(tmp_path):
    f, _ = refetcher(tmp_path, FakeGoPro(item_size=BIG * 2))
    assert not go(f).ok


class Tries:
    def __init__(self):
        self.n = {}

    def parts(self):
        return (lambda ref: self.n.get(ref, 0),
                lambda ref: self.n.__setitem__(ref, self.n.get(ref, 0) + 1),
                lambda ref: self.n.pop(ref, None))


def test_attempt_cap_defers_then_bounded_tries_then_youtube(tmp_path):
    t = {"now": 0.0}

    def slow_clock():
        t["now"] += 100  # every check advances time past the cap
        return t["now"]
    tries = Tries()
    f, s3 = refetcher(tmp_path, FakeGoPro(), clock=slow_clock, attempt_cap=150, tries=tries.parts())
    first = go(f)
    assert not first.ok and first.defer and s3.aborted and tries.n["abc123"] == 1
    second = go(f)
    assert second.defer and tries.n["abc123"] == 2
    third = go(f)  # bounded: no third GoPro attempt, plain fallback to YouTube
    assert not third.ok and not third.defer and "too many" in third.reason


def test_success_and_clean_fallback_clear_try_counter(tmp_path):
    tries = Tries()
    f, _ = refetcher(tmp_path, FakeGoPro(), tries=tries.parts())
    assert go(f).ok and "abc123" not in tries.n
    f, _ = refetcher(tmp_path, FakeGoPro(duration=1.0), tries=tries.parts())
    assert not go(f).ok and "abc123" not in tries.n


def test_no_attempt_when_job_nearly_out_of_time(tmp_path):
    g = FakeGoPro()
    f, s3 = refetcher(tmp_path, g, clock=lambda: 100.0, job_deadline=100.0 + 300)
    res = go(f)
    assert not res.ok and "job time" in res.reason and not s3.created


def test_part_retry_covers_botocore_style_errors(tmp_path):
    class Flaky(FakeS3):
        n = 0

        def upload_part(self, **kw):
            Flaky.n += 1
            if Flaky.n == 1:
                raise RuntimeError("EndpointConnectionError-like, not an OSError")
            return super().upload_part(**kw)
    f, s3 = refetcher(tmp_path, FakeGoPro(), Flaky())
    assert go(f).ok


def test_sigterm_handler_raises_systemexit_so_multipart_aborts(tmp_path):
    import signal
    old = signal.getsignal(signal.SIGTERM)
    try:
        r.install_sigterm_abort()
        handler = signal.getsignal(signal.SIGTERM)
        with pytest.raises(SystemExit):
            handler(signal.SIGTERM, None)
    finally:
        signal.signal(signal.SIGTERM, old)

    class Killed(FakeGoPro):
        def open_range(self, url, offset, validator=None):
            resp = super().open_range(url, offset, validator)
            resp.iter_content = lambda n: (_ for _ in ()).throw(SystemExit(143))
            return resp
    f, s3 = refetcher(tmp_path, Killed())
    with pytest.raises(SystemExit):
        go(f)
    assert s3.aborted


def test_part_size_keeps_60gb_under_10000_parts():
    for total in (20e9, 52e9, 60e9, 120e9):
        ps = r.choose_part_size(int(total))
        assert -(-int(total) // ps) < r.MAX_PARTS
        assert ps >= r.MIN_PART_SIZE
    with pytest.raises(r.Fallback):
        r.choose_part_size(60 * 1024**4)


def test_lookup_is_read_only_and_missing_db(tmp_path):
    assert r.lookup_media_id(str(tmp_path / "nope.db"), "abc123") is None
    db = make_db(tmp_path, [("m1", "abc123", "x", "GX010123.MP4")])
    assert r.lookup_media_id(db, "abc123") == "m1"
    assert r.lookup_media_id(db, "") is None


def test_youtube_success_resets_unfinished_try_counter(tmp_path):
    tries = Tries()
    tries.n["abc123"] = 2
    f, _ = refetcher(tmp_path, FakeGoPro(), tries=tries.parts())
    assert "too many" in go(f).reason
    f.note_youtube_success("abc123")
    assert "abc123" not in tries.n
    assert go(f).ok  # GoPro is eligible again


def test_preflight_warnings_are_plain_and_secret_free(tmp_path):
    missing = r.preflight_warnings(str(tmp_path / "none.db"), which=lambda n: None)
    assert len(missing) == 2 and all(w.startswith("::warning::") for w in missing)
    assert not any("http" in w or "=" in w for w in missing)
    db = make_db(tmp_path, [])
    assert r.preflight_warnings(db, which=lambda n: "/usr/bin/ffprobe") == []
