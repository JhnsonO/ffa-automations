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
import signal
import sqlite3
import subprocess
import threading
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
DURATION_TOLERANCE_S = 1.0
MAX_UNFINISHED_TRIES = 2          # then YouTube for good (until a GoPro fetch succeeds)
ATTEMPT_CAP_SECONDS = 45 * 60     # one GoPro attempt never holds the job longer
# Only ordinary GoPro camera files: GX/GH/GP/GL + digits + .MP4. Excludes .360
# (YouTube got the stitched output; GS... is 360 footage), manual/direct uploads, joined or trimmed files.
STANDARD_FILENAME = re.compile(r"^(?!GS)G[A-Z0-9]{1,3}\d{4,}\.mp4$", re.IGNORECASE)


@dataclass
class Result:
    ok: bool
    reason: str = ""      # why we fell back (or "done")
    bytes: int = 0
    defer: bool = False   # attempt hit its time cap (counts as an unfinished try)


class SessionExpired(Exception):
    pass


class Fallback(Exception):
    """Expected, non-fatal: use YouTube instead."""


class Deferred(Fallback):
    """Out of time budget: leave it for the next run."""


def scrub(text: str) -> str:
    """Last-resort URL/query remover. Reasons use exception *types* only; this is a backstop."""
    text = re.sub(r"https?://\S+", "<url>", text)
    return re.sub(r"\S*\?\S*(Signature|Expires|Key-Pair-Id|X-Amz|token|sig)=\S*", "<url>", text, flags=re.I)


def _why(exc: BaseException) -> str:
    """Safe description of an exception: type and HTTP status only, never its text."""
    code = getattr(getattr(exc, "response", None), "status_code", None)
    return f"{type(exc).__name__}" + (f" (HTTP {code})" if code else "")


# --------------------------------------------------------------------------
# uploaded.db lookup
# --------------------------------------------------------------------------
def lookup_media(db_path: str, youtube_id: str) -> tuple[str, str] | None:
    """(media_id, filename) for a YouTube id, or None if absent/ambiguous/unreadable."""
    if not youtube_id or not os.path.exists(db_path):
        return None
    try:
        con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
        try:
            rows = con.execute(
                "SELECT media_id, filename FROM uploads WHERE youtube_id = ? AND media_id IS NOT NULL",
                (youtube_id,),
            ).fetchall()
        finally:
            con.close()
    except sqlite3.Error as exc:
        log.warning("uploaded.db lookup failed (%s): %s", youtube_id, _why(exc))
        return None
    if len(set(rows)) != 1:  # none, or ambiguous
        return None
    return rows[0]


def lookup_media_id(db_path: str, youtube_id: str) -> str | None:
    found = lookup_media(db_path, youtube_id)
    return found[0] if found else None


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
    so anything else raises Fallback."""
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
def _content_range(value: str) -> tuple[int, int] | None:
    # "bytes 123-456/789" -> (start 123, total 789)
    m = re.match(r"^bytes (\d+)-\d+/(\d+)$", (value or "").strip())
    return (int(m.group(1)), int(m.group(2))) if m else None


class RangeReader:
    """Delivers the body in exact-size pieces. After a dropped connection it
    reopens with Range + If-Range (same ETag/Last-Modified), and requires a 206
    whose Content-Range starts at the right byte with the same total. No
    validator, or any mismatch -> Fallback (never splice two files)."""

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
        h = first.headers
        self.validator = h.get("ETag") or h.get("Last-Modified")
        self._etag = h.get("ETag")

    def _close(self):
        if self._resp is not None:
            try:
                self._resp.close()
            except Exception:
                pass
        self._resp, self._it = None, None

    def _ensure(self):
        if self._resp is None:
            if not self.validator:
                raise Fallback("no ETag/Last-Modified: cannot resume safely")
            resp = self._open(self.net, self.validator)
            try:
                if resp.status_code != 206:
                    raise Fallback(f"resume refused or file changed (HTTP {resp.status_code})")
                cr = _content_range(resp.headers.get("Content-Range", ""))
                if cr is None or cr[0] != self.net or cr[1] != self.total:
                    raise Fallback("resume Content-Range does not match (start/total)")
                etag = resp.headers.get("ETag")
                if self._etag and etag and etag != self._etag:
                    raise Fallback("ETag changed at resume")
            except BaseException:
                try:
                    resp.close()
                except Exception:
                    pass
                raise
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


def install_sigterm_abort() -> None:
    """Turn SIGTERM (job timeout/cancel) into SystemExit so the multipart is aborted."""
    if threading.current_thread() is threading.main_thread():
        try:
            signal.signal(signal.SIGTERM, lambda signum, frame: (_ for _ in ()).throw(SystemExit(143)))
        except (ValueError, OSError):
            pass


# --------------------------------------------------------------------------
# GoPro -> R2 multipart
# --------------------------------------------------------------------------
def stream_to_r2(s3, bucket: str, key: str, open_range: Callable, *, sleep=time.sleep,
                 clock=time.monotonic, deadline: float | None = None,
                 min_total: int = MIN_PLAUSIBLE_BYTES, max_retries: int = 5,
                 retry_errors=(OSError,), expected_size: int = 0,
                 verify: Callable[[int], None] | None = None) -> int:
    """Stream open_range(offset, validator=None) into s3://bucket/key. Returns bytes.

    Checks that must pass BEFORE any multipart exists: Content-Length plausible,
    within 1% of expected_size, and verify(total) (e.g. duration) not raising.
    Total bytes are checked again before completing, so a bad file never becomes
    visible at `key`. Raises Fallback/Deferred for expected problems."""
    first = open_range(0, None)
    if first.status_code not in (200, 206):
        first.close()
        raise Fallback(f"GoPro download returned HTTP {first.status_code}")
    try:
        total = int(first.headers.get("Content-Length") or 0)
    except ValueError:
        total = 0
    try:
        if total < min_total:
            raise Fallback(f"Content-Length missing or implausible ({total})")
        if expected_size and abs(total - expected_size) > 0.01 * expected_size:
            raise Fallback(f"Content-Length {total} differs from listed size {expected_size}")
        part_size = choose_part_size(total)
        if verify:
            verify(total)
    except BaseException:
        first.close()
        raise
    reader = RangeReader(open_range, total, first, max_retries=max_retries, sleep=sleep,
                         retry_errors=retry_errors)
    upload_id = s3.create_multipart_upload(Bucket=bucket, Key=key, ContentType="video/mp4")["UploadId"]
    try:
        parts, sent, number = [], 0, 1
        while sent < total:
            if deadline is not None and clock() > deadline:
                raise Deferred("attempt time cap reached")
            data = reader.read(min(part_size, total - sent))
            if not data:
                raise Fallback("GoPro stream ended before Content-Length")
            for attempt in range(1, 4):
                try:
                    etag = s3.upload_part(Bucket=bucket, Key=key, UploadId=upload_id,
                                          PartNumber=number, Body=data)["ETag"]
                    break
                except Exception as exc:  # botocore errors are not all OSError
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
            log.warning("could not abort multipart for %s: %s", key, type(exc).__name__)
        raise
    finally:
        reader.close()
    # Post-check. Only a *confirmed* mismatch deletes; a failed HEAD never does.
    stored = None
    for attempt in range(3):
        try:
            stored = int(s3.head_object(Bucket=bucket, Key=key)["ContentLength"])
            break
        except Exception as exc:
            log.warning("head_object after upload failed (%s)", type(exc).__name__)
            sleep(1 + attempt)
    if stored is None:
        log.warning("could not confirm stored size for %s; keeping object (parts verified)", key)
    elif stored != total:
        removed = True
        try:
            s3.delete_object(Bucket=bucket, Key=key)
        except Exception:
            removed = False
        raise Fallback(f"stored size {stored} != {total}; " + ("object removed" if removed else "REMOVAL FAILED"))
    return total


# --------------------------------------------------------------------------
# orchestration
# --------------------------------------------------------------------------
class GoProRefetcher:
    """One per relay run. `gopro` supplies: login(), item_size(media_id),
    variations(media_id), open_range(url, offset, validator), probe_duration(url),
    retry_errors. Tests pass fakes. `tries` is an optional pair of callables
    (get(ref)->int, bump(ref)->int, clear(ref)) persisted across runs."""

    def __init__(self, db_path: str, s3, bucket: str, gopro, *, sleep=time.sleep,
                 clock=time.monotonic, attempt_cap: float = ATTEMPT_CAP_SECONDS,
                 job_deadline: float | None = None, tries=None):
        self.db_path, self.s3, self.bucket, self.gopro = db_path, s3, bucket, gopro
        self._sleep, self._clock = sleep, clock
        self._cap, self._job_deadline = attempt_cap, job_deadline
        self._tries = tries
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
                self._login_state = f"GoPro login failed: {_why(exc)}"
                log.error("%s", self._login_state)
        return None if self._login_state == "ok" else self._login_state

    def fetch(self, youtube_id: str, storage_key: str, duration_ms: int | None = None) -> Result:
        found = lookup_media(self.db_path, youtube_id)
        if not found:
            return Result(False, "no GoPro mapping in uploaded.db")
        media_id, filename = found
        if not STANDARD_FILENAME.match(filename or ""):
            return Result(False, "not a standard GoPro .MP4 (YouTube copy may be processed)")
        if not duration_ms or duration_ms <= 0:
            return Result(False, "no duration from the app to verify against")
        if self._tries and self._tries[0](youtube_id) >= MAX_UNFINISHED_TRIES:
            return Result(False, "too many unfinished GoPro attempts; using YouTube")
        bad = self._login()
        if bad:
            return Result(False, bad)
        now = self._clock()
        deadline = now + self._cap
        if self._job_deadline is not None:
            deadline = min(deadline, self._job_deadline)
            if self._job_deadline - now < 10 * 60:
                return Result(False, "not enough job time left for a GoPro attempt")
        if self._tries:
            self._tries[1](youtube_id)
        res = self._attempt(media_id, storage_key, duration_ms, deadline)
        if self._tries and not res.defer:
            self._tries[2](youtube_id)  # success or a clean fallback: not an unfinished try
        return res

    def note_youtube_success(self, youtube_id: str) -> None:
        """A YouTube fetch worked: forget earlier unfinished GoPro tries (best effort)."""
        if self._tries:
            try:
                self._tries[2](youtube_id)
            except Exception:
                pass

    def _attempt(self, media_id, storage_key, duration_ms, deadline) -> Result:
        state = {"url": None, "refreshes": 1, "size": 0}

        def pick():
            item_size = 0
            try:
                item_size = int(self.gopro.item_size(media_id) or 0)
            except Exception:
                pass
            variant = choose_concat_variant(self.gopro.variations(media_id), item_size)
            return variant["url"], _size(variant)

        def open_range(offset, validator=None):
            while True:
                try:
                    return self.gopro.open_range(state["url"], offset, validator)
                except LinkExpired:
                    if state["refreshes"] <= 0:
                        raise Fallback("GoPro download link expired again") from None
                    state["refreshes"] -= 1
                    log.warning("GoPro download link expired; requesting a fresh one")
                    state["url"], state["size"] = pick()

        def verify(total):
            got = self.gopro.probe_duration(state["url"])
            want = duration_ms / 1000.0
            if got is None:
                raise Fallback("could not read the GoPro file's duration")
            if abs(got - want) > DURATION_TOLERANCE_S:
                raise Fallback(f"duration differs from YouTube's ({got:.1f}s vs {want:.1f}s)")

        try:
            state["url"], state["size"] = pick()
            n = stream_to_r2(self.s3, self.bucket, storage_key, open_range,
                             sleep=self._sleep, clock=self._clock, deadline=deadline,
                             retry_errors=self.gopro.retry_errors,
                             expected_size=state["size"], verify=verify)
            log.info("GoPro original stored at %s (%.2f GB)", storage_key, n / 1e9)
            return Result(True, "done", n)
        except SessionExpired:
            self._login_state = "GoPro login expired mid-run"
            return Result(False, self._login_state)
        except Fallback as exc:
            return Result(False, scrub(str(exc)), defer=isinstance(exc, Deferred))
        except Exception as exc:
            return Result(False, f"GoPro fetch error: {_why(exc)}")


def preflight_warnings(db_path: str, which=None) -> list[str]:
    """GitHub ::warning:: lines for conditions that silently disable GoPro-first."""
    import shutil
    which = which or shutil.which
    out = []
    if not os.path.exists(db_path):
        out.append("::warning::GoPro-first disabled: uploaded.db missing (checkout or load step failed); using YouTube only")
    if not which("ffprobe"):
        out.append("::warning::GoPro-first disabled: ffprobe not installed on the runner; using YouTube only")
    return out


class LinkExpired(Exception):
    """The signed media URL (not the login) was refused with 401/403."""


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
        # keep urllib3/requests from ever logging request URLs (signed queries)
        for name in ("urllib3", "requests"):
            logging.getLogger(name).setLevel(logging.CRITICAL)

    def login(self):
        raw = (self._env.get("GOPRO_COOKIES") or "").strip()
        try:
            cookies = json.loads(raw) if raw else {}
        except ValueError:
            cookies = {}
        if not cookies:
            raise SessionExpired("no GOPRO_COOKIES secret")
        os.makedirs("logs", exist_ok=True)  # gopro_uploader opens logs/uploader.log on import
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

    def open_range(self, url, offset, validator=None):
        headers = {}
        if offset:
            headers["Range"] = f"bytes={offset}-"
            if validator:
                headers["If-Range"] = validator
        resp = self._requests.get(url, stream=True, headers=headers, timeout=(10, 60))
        if resp.status_code in (401, 403):
            resp.close()
            raise LinkExpired()
        return resp

    def probe_duration(self, url):
        """Duration in seconds via ffprobe on the signed URL. Output is captured
        and never printed; any failure returns None."""
        try:
            out = subprocess.run(
                ["ffprobe", "-v", "error", "-show_entries", "format=duration",
                 "-of", "default=noprint_wrappers=1:nokey=1", url],
                capture_output=True, text=True, timeout=180, check=True,
            )
            return float(out.stdout.strip().splitlines()[-1])
        except Exception:
            return None
