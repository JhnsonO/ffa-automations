# ruff: noqa: BLE001, S110
"""Try the GoPro cloud original before YouTube for the relay's master fetches.

Used by .github/workflows/youtube-relay.yml ('Fetch pending YouTube masters').
The relay used to yt-dlp every missing master from YouTube. The file YouTube
was fed came from GoPro (gopro_uploader.upload_item), so the GoPro original is
the same file, and clip times are offsets into it.

Flow for one ref: uploaded.db (uploads.youtube_id -> media_id) -> GoPro
/media/<id>/download -> pick the *concat* variant (the one upload_item prefers)
and check it is plausible -> stream GoPro -> R2 multipart with no disk file ->
verify size. Anything unexpected returns a Fallback result and the caller runs
its unchanged yt-dlp path. This module never raises for expected failures.

Deliberately NOT done here:
  * no original.keep object (re-fetched copies expire; the app handles that);
  * no Playwright cookie refresh (an expired login is logged and we fall back);
  * no cookie file on disk: the login comes from the GOPRO_COOKIES secret in
    the environment, never from the checked-out gopro_cookies.json.
"""
from __future__ import annotations

import json
import logging
import math
import os
import re
import sqlite3
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass

log = logging.getLogger("relay_gopro_refetch")

MiB = 1024 * 1024
GiB = 1024 * MiB
MAX_PARTS = 10_000
MIN_PART_SIZE = 64 * MiB          # bounded memory: one part is buffered
MAX_PART_SIZE = 5 * GiB           # S3/R2 limit
MIN_PLAUSIBLE_BYTES = 100_000_000  # same floor as gopro_uploader.MIN_VIDEO_SIZE_BYTES
SIZE_FLOOR_RATIO = 0.9            # same 0.9 rule as get_concat_download_url / upload_item
CHUNK = 1 * MiB


@dataclass
class Result:
    ok: bool
    reason: str = ""      # why we fell back (or "done")
    bytes: int = 0
    defer: bool = False   # out of time: skip this run, do NOT start a slow yt-dlp


class SessionExpired(Exception):
    pass


class Fallback(Exception):
    """Expected, non-fatal: use YouTube instead."""


class Deferred(Fallback):
    """Out of time budget: leave it for the next run."""


def scrub(text: str) -> str:
    """Remove URLs: GoPro download links are signed and this repo's logs are public."""
    return re.sub(r"https?://\S+", "<url>", text)


# --------------------------------------------------------------------------
# uploaded.db lookup
# --------------------------------------------------------------------------
def lookup_media_id(db_path: str, youtube_id: str) -> str | None:
    if not youtube_id or not os.path.exists(db_path):
        return None
    try:
        con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
        try:
            rows = con.execute(
                "SELECT media_id FROM uploads WHERE youtube_id = ? AND media_id IS NOT NULL "
                "ORDER BY uploaded_at DESC",
                (youtube_id,),
            ).fetchall()
        finally:
            con.close()
    except sqlite3.Error as exc:
        log.warning("uploaded.db lookup failed (%s): %s", youtube_id, exc)
        return None
    ids = {r[0] for r in rows}
    if len(ids) != 1:  # none, or ambiguous
        return None
    return next(iter(ids))


# --------------------------------------------------------------------------
# variant choice (mirrors gopro_uploader.upload_item's choice, strictly)
# --------------------------------------------------------------------------
def _size(variant: dict) -> int:
    try:
        return int(variant.get("file_size") or variant.get("size") or 0)
    except (TypeError, ValueError):
        return 0


def choose_concat_variant(variations: list[dict], item_size: int = 0) -> dict:
    """upload_item takes the 'concat' variant when it passes the 0.9 size check,
    else 'source', else the largest. Only the full concat is safe to substitute,
    so anything else raises Fallback. Duration is not exposed by the API."""
    usable = [v for v in variations if v.get("available") and v.get("url")]
    concat = [v for v in usable if v.get("label") == "concat"]
    if not concat:
        raise Fallback("no available concat variant (upload_item may have used another)")
    if len(concat) > 1:
        raise Fallback("several concat variants; cannot be sure which one went to YouTube")
    best = concat[0]
    size = _size(best)
    sources = [_size(v) for v in usable if v.get("label") == "source"]
    expected = max([item_size, *sources])
    if size < MIN_PLAUSIBLE_BYTES:
        raise Fallback(f"concat variant size implausible ({size} bytes)")
    if expected and size < SIZE_FLOOR_RATIO * expected:
        raise Fallback(f"concat variant {size} bytes is under 90% of expected {expected}")
    return best


def choose_part_size(total: int) -> int:
    ps = max(MIN_PART_SIZE, math.ceil(total / 9000 / MiB) * MiB)  # headroom under 10,000
    if ps > MAX_PART_SIZE or math.ceil(total / ps) > MAX_PARTS:
        raise Fallback(f"{total} bytes does not fit in {MAX_PARTS} parts")
    return ps


# --------------------------------------------------------------------------
# resumable reader
# --------------------------------------------------------------------------
def _range_start(value: str) -> int | None:
    # "bytes 123-456/789"
    try:
        return int(value.split()[1].split("-")[0])
    except (IndexError, ValueError):
        return None


class RangeReader:
    """Delivers the body in exact-size pieces; after a dropped connection it
    reopens with Range from the first byte not yet received."""

    def __init__(self, open_range: Callable, total: int, first, *, max_retries=5,
                 sleep=time.sleep, retry_errors=(OSError,)):
        self._open = open_range
        self.total = total
        self._resp = first
        self._it: Iterator[bytes] | None = None
        self._left = b""
        self.net = 0  # bytes received from the network so far
        self._max = max_retries
        self._sleep = sleep
        self._errors = retry_errors

    def _close(self):
        if self._resp is not None:
            try:
                self._resp.close()
            except Exception:
                pass
        self._resp, self._it = None, None

    def _ensure(self):
        if self._resp is None:
            resp = self._open(self.net)
            if resp.status_code != 206:
                try:
                    resp.close()
                except Exception:
                    pass
                raise Fallback(f"server did not honour Range resume (HTTP {resp.status_code})")
            start = _range_start(resp.headers.get("Content-Range", ""))
            if start is not None and start != self.net:
                resp.close()
                raise Fallback("server resumed at the wrong offset")
            self._resp = resp
        if self._it is None:
            self._it = iter(self._resp.iter_content(CHUNK))

    def read(self, n: int) -> bytes:
        buf = bytearray(self._left[:n])
        self._left = self._left[n:]
        attempts = 0
        while len(buf) < n:
            try:
                self._ensure()
                chunk = next(self._it, None)
                if chunk is None:
                    if self.net >= self.total:
                        break  # genuine end of body
                    raise ConnectionError("connection closed early")
                self.net += len(chunk)
                take = n - len(buf)
                buf += chunk[:take]
                self._left = chunk[take:]
            except Fallback:
                raise
            except self._errors as exc:
                attempts += 1
                self._close()
                if attempts > self._max:
                    raise
                wait = min(60, 2 ** attempts)
                log.warning("GoPro stream dropped at byte %d (%s); resume %d/%d in %ds",
                            self.net, type(exc).__name__, attempts, self._max, wait)
                self._sleep(wait)
        if self.net > self.total:
            raise Fallback("GoPro sent more bytes than Content-Length")
        return bytes(buf)

    def at_end(self) -> bool:
        return not self._left and self.net >= self.total

    def close(self):
        self._close()


# --------------------------------------------------------------------------
# GoPro -> R2 multipart
# --------------------------------------------------------------------------
def stream_to_r2(s3, bucket: str, key: str, open_range: Callable, *, sleep=time.sleep,
                 clock=time.monotonic, deadline: float | None = None,
                 min_total: int = MIN_PLAUSIBLE_BYTES, max_retries: int = 5,
                 retry_errors=(OSError,)) -> int:
    """Stream open_range(offset) into s3://bucket/key. Returns bytes written.

    open_range(offset) -> response-like (status_code, headers, iter_content, close);
    offset 0 may answer 200, a resume must answer 206. Raises Fallback for
    expected problems (nothing is left in R2); other errors also abort the
    multipart before propagating."""
    first = open_range(0)
    if first.status_code not in (200, 206):
        first.close()
        raise Fallback(f"GoPro download returned HTTP {first.status_code}")
    try:
        total = int(first.headers.get("Content-Length") or 0)
    except ValueError:
        total = 0
    if total < min_total:
        first.close()
        raise Fallback(f"Content-Length missing or implausible ({total})")
    part_size = choose_part_size(total)
    reader = RangeReader(open_range, total, first, max_retries=max_retries, sleep=sleep,
                         retry_errors=retry_errors)
    upload_id = s3.create_multipart_upload(Bucket=bucket, Key=key, ContentType="video/mp4")["UploadId"]
    try:
        parts, sent, number = [], 0, 1
        while sent < total:
            if deadline is not None and clock() > deadline:
                raise Deferred("time budget for this run used up; will retry next run")
            data = reader.read(min(part_size, total - sent))
            if not data:
                raise Fallback("GoPro stream ended before Content-Length")
            for attempt in range(1, 4):
                try:
                    etag = s3.upload_part(Bucket=bucket, Key=key, UploadId=upload_id,
                                          PartNumber=number, Body=data)["ETag"]
                    break
                except retry_errors as exc:
                    if attempt == 3:
                        raise
                    log.warning("R2 part %d failed (%s); retry", number, type(exc).__name__)
                    sleep(2 * attempt)
            parts.append({"PartNumber": number, "ETag": etag})
            sent += len(data)
            number += 1
        if sent != total or not reader.at_end():
            raise Fallback(f"byte count mismatch (sent {sent}, Content-Length {total})")
        s3.complete_multipart_upload(Bucket=bucket, Key=key, UploadId=upload_id,
                                     MultipartUpload={"Parts": parts})
    except BaseException:
        try:
            s3.abort_multipart_upload(Bucket=bucket, Key=key, UploadId=upload_id)
        except Exception as exc:  # never mask the real error
            log.warning("could not abort multipart for %s: %s", key, exc)
        raise
    finally:
        reader.close()
    # Final check against what R2 now holds.
    try:
        stored = int(s3.head_object(Bucket=bucket, Key=key)["ContentLength"])
    except Exception as exc:
        stored = -1
        log.warning("head_object after upload failed: %s", exc)
    if stored != total:
        try:
            s3.delete_object(Bucket=bucket, Key=key)
        except Exception:
            pass
        raise Fallback(f"stored size {stored} != Content-Length {total}; object removed")
    return total


# --------------------------------------------------------------------------
# orchestration
# --------------------------------------------------------------------------
class GoProRefetcher:
    """One per relay run. `gopro` supplies: login(), item_size(media_id),
    variations(media_id), open_range_factory(url). Tests pass fakes."""

    def __init__(self, db_path: str, s3, bucket: str, gopro, *, sleep=time.sleep,
                 clock=time.monotonic, budget_seconds: float = 70 * 60):
        self.db_path, self.s3, self.bucket, self.gopro = db_path, s3, bucket, gopro
        self._sleep, self._clock = sleep, clock
        self._deadline = clock() + budget_seconds
        self._login_state: str | None = None  # None=untried, "ok", or failure reason

    def _login(self) -> str | None:
        if self._login_state is None:
            try:
                self.gopro.login()
                self._login_state = "ok"
            except SessionExpired:
                self._login_state = "GoPro login expired (needs fresh GOPRO_COOKIES secret)"
                log.error("GoPro login expired: refresh the GOPRO_COOKIES secret. "
                          "Not attempting a browser login from the relay; using YouTube.")
            except Exception as exc:
                self._login_state = f"GoPro login failed: {type(exc).__name__}"
                log.error("%s", self._login_state)
        return None if self._login_state == "ok" else self._login_state

    def fetch(self, youtube_id: str, storage_key: str) -> Result:
        media_id = lookup_media_id(self.db_path, youtube_id)
        if not media_id:
            return Result(False, "no GoPro mapping in uploaded.db")
        if self._clock() > self._deadline:
            return Result(False, "GoPro time budget used up", defer=True)
        bad = self._login()
        if bad:
            return Result(False, bad)
        try:
            item_size = 0
            try:
                item_size = int(self.gopro.item_size(media_id) or 0)
            except Exception:
                pass
            variant = choose_concat_variant(self.gopro.variations(media_id), item_size)
            url = variant["url"]
            vsize = _size(variant)
            n = stream_to_r2(self.s3, self.bucket, storage_key,
                             lambda off: self.gopro.open_range(url, off),
                             sleep=self._sleep, clock=self._clock, deadline=self._deadline,
                             retry_errors=self.gopro.retry_errors)
            if vsize and abs(n - vsize) > 0.01 * vsize:
                try:
                    self.s3.delete_object(Bucket=self.bucket, Key=storage_key)
                except Exception:
                    pass
                return Result(False, f"downloaded {n} bytes but variant listed {vsize}; removed")
            log.info("GoPro original for %s stored at %s (%.2f GB)", youtube_id, storage_key, n / 1e9)
            return Result(True, "done", n)
        except SessionExpired:
            self._login_state = "GoPro login expired mid-run"
            return Result(False, self._login_state)
        except Fallback as exc:
            return Result(False, str(exc), defer=isinstance(exc, Deferred))
        except Exception as exc:
            return Result(False, f"GoPro fetch error: {type(exc).__name__}: {scrub(str(exc))[:200]}")


class RealGoPro:
    """Thin adapter over gopro_uploader. The login comes from the GOPRO_COOKIES
    environment variable (the secret), not from gopro_cookies.json on disk."""

    def __init__(self, env=None):
        import requests
        self._requests = requests
        self.retry_errors = (requests.exceptions.RequestException, OSError)
        self._env = os.environ if env is None else env
        self._u = None
        self._session = None

    def login(self):
        raw = (self._env.get("GOPRO_COOKIES") or "").strip()
        try:
            cookies = json.loads(raw) if raw else {}
        except ValueError:
            cookies = {}
        if not cookies:
            raise SessionExpired("no GOPRO_COOKIES secret")
        import gopro_uploader as u  # heavy import (google libs); only when needed
        self._u = u
        self._session = u.make_session(cookies)
        try:
            u.gopro_get(self._session, "/media/search",
                        params={"fields": "id", "per_page": 1, "page": 1, "type": "Video"})
        except self._requests.exceptions.HTTPError as exc:
            if exc.response is not None and exc.response.status_code in (401, 403):
                raise SessionExpired(str(exc.response.status_code)) from None
            raise

    def item_size(self, media_id):
        data = self._u.gopro_get(self._session, f"/media/{media_id}")
        return int(data.get("file_size") or 0)

    def variations(self, media_id):
        data = self._u.gopro_get(self._session, f"/media/{media_id}/download")
        return data.get("_embedded", {}).get("variations", [])

    def open_range(self, url, offset):
        headers = {"Range": f"bytes={offset}-"} if offset else {}
        resp = self._requests.get(url, stream=True, headers=headers, timeout=(10, 60))
        if resp.status_code in (401, 403) and offset:
            resp.close()
            raise SessionExpired("download URL expired during resume")
        return resp
