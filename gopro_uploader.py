#!/usr/bin/env python3
"""FFA GoPro Cloud → YouTube uploader."""

import hashlib
import json
import logging
import os

from ffa_notify import notify_uploaded
import re
import sqlite3
import sys
import time
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlparse
from zoneinfo import ZoneInfo

import requests
from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow
from googleapiclient.discovery import build
from googleapiclient.http import MediaFileUpload

BASE_DIR = Path(__file__).parent
DB_PATH = BASE_DIR / "uploaded.db"
LOG_PATH = BASE_DIR / "logs" / "uploader.log"
CREDS_PATH = BASE_DIR / "youtube_credentials.json"
TOKEN_PATH = BASE_DIR / "youtube_token.json"
COOKIE_PATH = BASE_DIR / "gopro_cookies.json"
DOWNLOAD_DIR = BASE_DIR / "downloads"
DOWNLOAD_DIR.mkdir(exist_ok=True)
LOG_PATH.parent.mkdir(exist_ok=True)

GOPRO_API = "https://api.gopro.com"
GOPRO_HEADERS = {"Accept": "application/vnd.gopro.jk.media+json; version=2.0.0"}
YT_SCOPES = ["https://www.googleapis.com/auth/youtube.upload", "https://www.googleapis.com/auth/youtube.readonly", "https://www.googleapis.com/auth/drive"]
MIN_VIDEO_SIZE_BYTES = 100_000_000
SUSPICIOUS_CAPTURE_GAP_DAYS = int(os.environ.get("SUSPICIOUS_CAPTURE_GAP_DAYS") or 14)
GOPRO_FALLBACK_SCAN_PAGES = int(os.environ.get("GOPRO_FALLBACK_SCAN_PAGES") or 10)

LOOKBACK_DAYS = int(os.environ.get("LOOKBACK_DAYS") or 0)
MANUAL_GOPRO_FILENAME = (os.environ.get("MANUAL_GOPRO_FILENAME") or "").strip()
DIRECT_UPLOAD_URL = (os.environ.get("DIRECT_UPLOAD_URL") or "").strip()
DIRECT_UPLOAD_FILENAME = (os.environ.get("DIRECT_UPLOAD_FILENAME") or "").strip()

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    handlers=[logging.FileHandler(LOG_PATH, encoding="utf-8"), logging.StreamHandler(sys.stdout)],
)
if sys.platform == "win32":
    import io
    sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")
log = logging.getLogger(__name__)


def init_db():
    con = sqlite3.connect(DB_PATH)
    con.execute("""
        CREATE TABLE IF NOT EXISTS uploads (
            media_id TEXT PRIMARY KEY,
            filename TEXT,
            captured_at TEXT,
            youtube_id TEXT,
            uploaded_at TEXT
        )
    """)
    con.execute("""
        CREATE TABLE IF NOT EXISTS failed_uploads (
            media_id TEXT PRIMARY KEY,
            failed_at TEXT,
            reason TEXT,
            fail_count INTEGER DEFAULT 1
        )
    """)
    # Migrate existing DBs that don't have fail_count column
    try:
        con.execute("ALTER TABLE failed_uploads ADD COLUMN fail_count INTEGER DEFAULT 1")
        con.commit()
    except Exception:
        pass  # Column already exists
    con.commit()
    return con


def parse_gopro_datetime(value):
    if not value:
        return None
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00")).astimezone(timezone.utc)
    except Exception:
        return None


def parse_gopro_captured_at(value):
    """GoPro captured_at is the camera's LOCAL wall-clock time mislabelled
    with a 'Z'. Reinterpret it as Europe/London and convert to real UTC
    (otherwise every BST recording reads one hour ahead)."""
    if not value:
        return None
    try:
        naive = datetime.fromisoformat(str(value).replace("Z", "+00:00")).replace(tzinfo=None)
        return naive.replace(tzinfo=ZoneInfo("Europe/London")).astimezone(timezone.utc)
    except Exception:
        return None


def datetime_to_gopro_z(dt):
    if not dt:
        return ""
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def media_discovery_datetime(item):
    """Date used to decide whether a file recently appeared in GoPro Cloud."""
    return (
        parse_gopro_datetime(item.get("created_at"))
        or parse_gopro_datetime(item.get("updated_at"))
        or parse_gopro_captured_at(item.get("captured_at"))
    )


def effective_media_datetime(item):
    """Date used for titles/descriptions/DB when camera captured_at looks wrong."""
    captured = parse_gopro_captured_at(item.get("captured_at"))
    created = parse_gopro_datetime(item.get("created_at"))
    updated = parse_gopro_datetime(item.get("updated_at"))
    now = datetime.now(timezone.utc)

    if captured and created:
        if captured > now + timedelta(days=1):
            return created, "captured_at is in the future, using GoPro Cloud created_at"
        if created - captured > timedelta(days=SUSPICIOUS_CAPTURE_GAP_DAYS):
            return created, f"captured_at is more than {SUSPICIOUS_CAPTURE_GAP_DAYS} days before created_at, using GoPro Cloud created_at"
        return captured, ""

    if captured:
        return captured, ""
    if created:
        return created, "captured_at missing, using GoPro Cloud created_at"
    if updated:
        return updated, "captured_at/created_at missing, using updated_at"
    return now, "all GoPro date fields missing, using current time"


def effective_media_date_string(item):
    dt, _ = effective_media_datetime(item)
    return datetime_to_gopro_z(dt)


def already_uploaded(con, media_id, filename=None, include_filename_fallback=True):
    row = con.execute("SELECT youtube_id FROM uploads WHERE media_id=?", (media_id,)).fetchone()
    if row:
        return True
    if filename and include_filename_fallback:
        row = con.execute("SELECT media_id, youtube_id FROM uploads WHERE filename=?", (filename,)).fetchone()
        if row:
            return True
        row = con.execute("SELECT media_id, youtube_id FROM uploads WHERE media_id=?", (f"filename:{filename}",)).fetchone()
        if row:
            return True
    return False


def db_upload_rows_for_filename(con, filename):
    if not filename:
        return []
    rows = con.execute(
        "SELECT media_id, filename, captured_at, youtube_id, uploaded_at FROM uploads WHERE filename=? OR media_id=? ORDER BY uploaded_at DESC",
        (filename, f"filename:{filename}"),
    ).fetchall()
    return rows


def recently_failed(con, media_id):
    row = con.execute("SELECT failed_at, reason, fail_count FROM failed_uploads WHERE media_id=?", (media_id,)).fetchone()
    if not row:
        return False
    failed_at = datetime.fromisoformat(row[0])
    reason = row[1] or ""
    fail_count = row[2] or 1
    # 3+ consecutive failures -> 24h cooldown regardless of reason
    if fail_count >= 3:
        cooldown = timedelta(hours=24)
    # Transient GoPro-side failures (timeout, no URL, download error) -> 1h
    elif reason in ("no download URL", "download failed"):
        cooldown = timedelta(hours=1)
    # YouTube upload failure -> 6h
    else:
        cooldown = timedelta(hours=6)
    return (datetime.now(timezone.utc) - failed_at) < cooldown


def mark_uploaded(con, media_id, filename, captured_at, youtube_id):
    con.execute("DELETE FROM failed_uploads WHERE media_id=?", (media_id,))
    con.execute(
        "INSERT OR REPLACE INTO uploads (media_id, filename, captured_at, youtube_id, uploaded_at) VALUES (?,?,?,?,?)",
        (media_id, filename, captured_at, youtube_id, datetime.now(timezone.utc).isoformat()),
    )
    con.commit()


def mark_failed(con, media_id, reason):
    existing = con.execute("SELECT fail_count FROM failed_uploads WHERE media_id=?", (media_id,)).fetchone()
    fail_count = (existing[0] or 0) + 1 if existing else 1
    con.execute(
        "INSERT OR REPLACE INTO failed_uploads (media_id, failed_at, reason, fail_count) VALUES (?,?,?,?)",
        (media_id, datetime.now(timezone.utc).isoformat(), reason, fail_count)
    )
    con.commit()


def load_cookies_from_file():
    if not COOKIE_PATH.exists():
        return {}
    return json.loads(COOKIE_PATH.read_text())


def refresh_cookies_via_playwright():
    email = os.environ.get("GOPRO_EMAIL")
    password = os.environ.get("GOPRO_PASSWORD")
    if not email or not password:
        log.error("GOPRO_EMAIL / GOPRO_PASSWORD env vars not set — cannot refresh cookies")
        return False
    try:
        from playwright.sync_api import sync_playwright, TimeoutError as PlaywrightTimeout
    except ImportError:
        log.error("Playwright not installed")
        return False

    log.info("Refreshing GoPro cookies via Playwright...")
    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True, args=["--no-sandbox", "--disable-dev-shm-usage"])
            context = browser.new_context(user_agent="Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36")
            page = context.new_page()

            def screenshot_and_log(label):
                try:
                    path = f"/tmp/gopro_login_{label}.png"
                    page.screenshot(path=path)
                    log.info(f"Screenshot saved: {path}")
                    # Log visible button/input text to help debug selectors
                    buttons = page.query_selector_all("button, input[type='submit']")
                    for b in buttons[:10]:
                        log.info(f"  Visible element: tag={b.evaluate('el => el.tagName')} text={b.inner_text()[:60]!r} type={b.get_attribute('type')!r} class={b.get_attribute('class')!r}")
                except Exception as se:
                    log.warning(f"Screenshot failed: {se}")

            page.goto("https://gopro.com/login", wait_until="domcontentloaded", timeout=30000)
            # Wait for JS to hydrate — networkidle never fires due to analytics/tracking iframes
            page.wait_for_timeout(4000)

            # Try multiple email selectors — GoPro updates their login page frequently
            email_selectors = ["input#email", "input[type='email']", "input[name='email']",
                               "input[autocomplete='email']", "input[autocomplete='username']",
                               "input[placeholder*='email' i]", "input[placeholder*='username' i]"]
            email_field = None
            for sel in email_selectors:
                try:
                    page.wait_for_selector(sel, timeout=5000)
                    email_field = sel
                    log.info(f"Found email field: {sel}")
                    break
                except PlaywrightTimeout:
                    continue
            if not email_field:
                screenshot_and_log("no_email_field")
                log.error("Could not find email input on GoPro login page")
                browser.close()
                return False
            page.fill(email_field, email)
            page.wait_for_timeout(500)

            # GoPro may use a two-step flow: email first, then "Continue", then password
            continue_selectors = ["button:has-text('Continue')", "button:has-text('Next')",
                                  "button[type='submit']:not([style*='display: none'])"]
            for sel in continue_selectors:
                try:
                    el = page.query_selector(sel)
                    if el and el.is_visible():
                        el.click()
                        log.info(f"Clicked continue button: {sel}")
                        page.wait_for_timeout(2000)
                        break
                except Exception:
                    continue

            password_selectors = ["input#password", "input[type='password']", "input[name='password']",
                                  "input[autocomplete='current-password']"]
            password_field = None
            for sel in password_selectors:
                try:
                    page.wait_for_selector(sel, timeout=6000)
                    password_field = sel
                    log.info(f"Found password field: {sel}")
                    break
                except PlaywrightTimeout:
                    continue
            if not password_field:
                screenshot_and_log("no_password_field")
                log.error("Could not find password input on GoPro login page")
                browser.close()
                return False
            page.fill(password_field, password)
            page.wait_for_timeout(500)

            # Dismiss cookie consent banner if present — it can intercept clicks
            for consent_sel in ["button:has-text('Accept All Cookies')", "button:has-text('Accept All')", "button#onetrust-accept-btn-handler"]:
                try:
                    el = page.query_selector(consent_sel)
                    if el and el.is_visible():
                        el.click()
                        log.info(f"Dismissed cookie consent: {consent_sel}")
                        page.wait_for_timeout(500)
                        break
                except Exception:
                    continue

            submit_selectors = [
                # Exact class seen in logs — most reliable
                "button.Login_loginButton__iaFNb",
                # Case-insensitive text variants
                "button:has-text('LOGIN')",
                "button:has-text('Log In')", "button:has-text('Sign In')",
                "button:has-text('Login')", "button:has-text('Continue')",
                # Type-based
                "button[type='submit']", "input[type='submit']",
                # Last resort — any visible button in the form
                "form button:visible",
            ]
            clicked = False
            for sel in submit_selectors:
                try:
                    el = page.query_selector(sel)
                    if el and el.is_visible():
                        el.click()
                        clicked = True
                        log.info(f"Clicked submit: {sel}")
                        break
                except Exception:
                    continue
            if not clicked:
                screenshot_and_log("no_submit_button")
                log.error("Could not find submit button on GoPro login page")
                browser.close()
                return False

            try:
                page.wait_for_url(lambda url: "gopro.com/login" not in url, timeout=30000)
            except PlaywrightTimeout:
                screenshot_and_log("login_timeout")
                log.error(f"Playwright login failed — still on: {page.url}")
                browser.close()
                return False
            if "plus.gopro.com" not in page.url:
                page.goto("https://plus.gopro.com", wait_until="domcontentloaded", timeout=20000)
            cookies = context.cookies()
            browser.close()
        cookie_dict = {c["name"]: c["value"] for c in cookies}
        COOKIE_PATH.write_text(json.dumps(cookie_dict, indent=2))
        log.info(f"Cookie refresh successful — {len(cookie_dict)} cookies saved")
        return True
    except Exception as e:
        log.error(f"Playwright cookie refresh failed: {e}")
        return False


def make_session(cookies):
    session = requests.Session()
    session.cookies.update(cookies)
    return session


def gopro_get(session, path, params=None, attempts=4):
    # api.gopro.com occasionally stalls on /media/search (seen 2026-11-03: read timeout
    # on the first call). Retry network-level failures with backoff; HTTP errors
    # (e.g. 401 for cookie refresh) are raised immediately and handled by callers.
    for attempt in range(1, attempts + 1):
        try:
            r = session.get(f"{GOPRO_API}{path}", headers=GOPRO_HEADERS, params=params, timeout=(10, 60))
            break
        except (requests.exceptions.ReadTimeout, requests.exceptions.ConnectTimeout, requests.exceptions.ConnectionError) as e:
            if attempt == attempts:
                raise
            wait = 5 * 2 ** (attempt - 1)
            log.warning(f"GoPro API {path} network error ({type(e).__name__}); retry {attempt}/{attempts - 1} in {wait}s")
            time.sleep(wait)
    r.raise_for_status()
    return r.json()


def get_authenticated_gopro_session():
    session = make_session(load_cookies_from_file())
    try:
        gopro_get(session, "/media/search", params={"fields": "id", "per_page": 1, "page": 1, "type": "Video"})
        return session
    except requests.exceptions.HTTPError as e:
        if e.response is not None and e.response.status_code == 401:
            log.warning("GoPro cookies returned 401 — refreshing via Playwright")
            if not refresh_cookies_via_playwright():
                log.error("Cookie refresh failed — giving up")
                sys.exit(1)
            return make_session(load_cookies_from_file())
        raise


def scan_cutoff_string(con=None):
    if LOOKBACK_DAYS > 0:
        cutoff = (datetime.now(timezone.utc) - timedelta(days=LOOKBACK_DAYS)).strftime("%Y-%m-%dT%H:%M:%S.000Z")
        log.info(f"GoPro scan cutoff: last {LOOKBACK_DAYS} day(s), after {cutoff}")
        return cutoff
    if con is not None:
        row = con.execute("SELECT MAX(captured_at) FROM uploads").fetchone()
        cutoff = row[0] if row and row[0] else (datetime.now(timezone.utc) - timedelta(days=2)).strftime("%Y-%m-%dT%H:%M:%S.000Z")
        log.info(f"GoPro scan cutoff: after {cutoff}")
        return cutoff
    cutoff = (datetime.now(timezone.utc) - timedelta(days=2)).strftime("%Y-%m-%dT%H:%M:%S.000Z")
    log.info(f"GoPro scan cutoff: defaulting to after {cutoff}")
    return cutoff


def fetch_recent_media_with_order(session, cutoff, order_by):
    fields = "id,captured_at,created_at,updated_at,filename,file_size,type"
    all_media = []
    page = 1
    max_pages = None if order_by == "created_at" else GOPRO_FALLBACK_SCAN_PAGES

    while True:
        data = gopro_get(session, "/media/search", params={
            "fields": fields,
            "order_by": order_by,
            "order": "desc",
            "per_page": 50,
            "page": page,
            "type": "Video",
        })
        items = data.get("_embedded", {}).get("media", [])
        log.info(f"GoPro page {page} ordered by {order_by}: {len(items)} video item(s) returned")
        if not items:
            break

        for item in items:
            filename = item.get("filename", "")
            media_id = item.get("id", "")
            captured_at = item.get("captured_at", "")
            created_at = item.get("created_at", "")
            updated_at = item.get("updated_at", "")
            discovery_at = datetime_to_gopro_z(media_discovery_datetime(item))
            effective_at, effective_reason = effective_media_datetime(item)
            effective_at_str = datetime_to_gopro_z(effective_at)
            file_size = int(item.get("file_size", 0) or 0)

            log.info(
                "GoPro candidate: %s | id=%s | captured_at=%s | created_at=%s | updated_at=%s | discovery_at=%s | effective_at=%s | size=%.2f GB",
                filename or "(no filename)",
                media_id or "(no id)",
                captured_at or "(none)",
                created_at or "(none)",
                updated_at or "(none)",
                discovery_at or "(none)",
                effective_at_str or "(none)",
                file_size / 1e9,
            )
            if effective_reason:
                log.warning(f"Correcting suspicious GoPro date for {filename or media_id}: {effective_reason}. captured_at={captured_at or '(none)'}, created_at={created_at or '(none)'}, effective_at={effective_at_str}")

            if discovery_at and discovery_at < cutoff:
                if order_by == "created_at":
                    log.info(f"Stopping scan at {filename or media_id} because discovery_at {discovery_at} is older than cutoff {cutoff}")
                    return all_media
                log.info(f"Skipping old discovery date in fallback scan: {filename or media_id} discovery_at={discovery_at} cutoff={cutoff}")
                continue

            all_media.append(item)

        pages = data.get("_pages", {})
        if page >= pages.get("total_pages", 1):
            break
        if max_pages and page >= max_pages:
            log.warning(f"Stopping fallback scan after {max_pages} page(s). Increase GOPRO_FALLBACK_SCAN_PAGES if needed.")
            break
        page += 1

    return all_media


def fetch_recent_media(session, con=None):
    cutoff = scan_cutoff_string(con)
    try:
        return fetch_recent_media_with_order(session, cutoff, "created_at")
    except requests.exceptions.HTTPError as e:
        status = e.response.status_code if e.response is not None else "unknown"
        log.warning(f"GoPro order_by=created_at failed with HTTP {status}; falling back to captured_at scan without early captured_at cutoff")
        return fetch_recent_media_with_order(session, cutoff, "captured_at")


def fetch_media_by_filename(session, filename, max_pages=10):
    wanted = filename.strip().lower()
    log.info(f"Manual GoPro filename mode: searching for exact filename {filename}")
    for page in range(1, max_pages + 1):
        data = gopro_get(session, "/media/search", params={
            "fields": "id,captured_at,created_at,updated_at,filename,file_size,type",
            "order_by": "created_at",
            "order": "desc",
            "per_page": 50,
            "page": page,
            "type": "Video",
        })
        items = data.get("_embedded", {}).get("media", [])
        log.info(f"Manual filename search page {page}: {len(items)} video item(s) returned")
        for item in items:
            if (item.get("filename") or "").lower() == wanted:
                effective_at, reason = effective_media_datetime(item)
                log.info(
                    "Found manual GoPro file: %s | id=%s | captured_at=%s | created_at=%s | effective_at=%s | size=%.2f GB",
                    item.get("filename"),
                    item.get("id"),
                    item.get("captured_at"),
                    item.get("created_at"),
                    datetime_to_gopro_z(effective_at),
                    int(item.get("file_size", 0) or 0) / 1e9,
                )
                if reason:
                    log.warning(f"Manual file has suspicious GoPro date: {reason}")
                return item
        pages = data.get("_pages", {})
        if page >= pages.get("total_pages", 1):
            break
    log.error(f"Manual GoPro filename not found in recent Cloud pages: {filename}")
    return None


def describe_media_filter(con, item):
    media_id = item.get("id", "")
    filename = item.get("filename", "")
    captured_at = item.get("captured_at", "")
    created_at = item.get("created_at", "")
    effective_at = effective_media_date_string(item)
    file_size = int(item.get("file_size", 0) or 0)
    reasons = []
    if already_uploaded(con, media_id, filename, include_filename_fallback=False):
        rows = db_upload_rows_for_filename(con, filename)
        details = "; ".join([f"db_media_id={r[0]}, youtube_id={r[3]}, uploaded_at={r[4]}" for r in rows[:3]])
        reasons.append(f"already uploaded by exact GoPro media_id ({details or 'media_id matched'})")
    else:
        filename_rows = db_upload_rows_for_filename(con, filename)
        if filename_rows:
            details = "; ".join([f"db_media_id={r[0]}, youtube_id={r[3]}, uploaded_at={r[4]}" for r in filename_rows[:3]])
            log.warning(f"Filename reuse detected for {filename}: DB has older filename match, but media_id is different so this will NOT block upload. {details}")
    if recently_failed(con, media_id):
        reasons.append("recently failed — within cooldown window (1h transient / 6h upload / 24h after 3 failures)")
    if file_size <= MIN_VIDEO_SIZE_BYTES:
        reasons.append(f"file below 100MB filter ({file_size / 1e6:.1f} MB)")
    # Skip if GoPro updated the file within the last 30 minutes — still processing
    updated_at = item.get("updated_at", "")
    if updated_at:
        try:
            from datetime import datetime, timezone, timedelta
            updated_dt = datetime.fromisoformat(updated_at.replace("Z", "+00:00"))
            age_minutes = (datetime.now(timezone.utc) - updated_dt).total_seconds() / 60
            if age_minutes < 30:
                reasons.append(f"GoPro file still processing — updated_at only {age_minutes:.1f} min ago (< 30 min threshold)")
        except Exception:
            pass
    summary = f"{filename or '(no filename)'} | id={media_id or '(no id)'} | captured_at={captured_at or '(no date)'} | created_at={created_at or '(no created_at)'} | effective_at={effective_at or '(no effective date)'} | size={file_size / 1e9:.2f} GB"
    return reasons, summary


def get_new_items(con):
    session = get_authenticated_gopro_session()
    media_items = fetch_recent_media(session, con=con)
    log.info(f"GoPro scan found {len(media_items)} video item(s) before local filtering")
    new_items = []
    for item in media_items:
        reasons, summary = describe_media_filter(con, item)
        if reasons:
            log.info(f"Filtered out: {summary} — {'; '.join(reasons)}")
        else:
            log.info(f"Accepted for upload: {summary}")
            new_items.append(item)
    log.info(f"GoPro scan accepted {len(new_items)} new video(s) after filtering")
    return session, new_items


def get_concat_download_url(session, media_id, expected_size=0):
    label_preference = ["concat", "source"]

    def log_variants(variations):
        if not variations:
            log.warning(f"GoPro download variants for {media_id}: none returned")
            return
        log.info(f"GoPro download variants for {media_id}:")
        for i, v in enumerate(variations, start=1):
            log.info(
                "  variant %s: label=%s | quality=%s | available=%s | width=%s | height=%s | size=%s | has_url=%s",
                i,
                v.get("label", ""),
                v.get("quality", ""),
                v.get("available", ""),
                v.get("width", ""),
                v.get("height", ""),
                v.get("file_size") or v.get("size") or "",
                bool(v.get("url")),
            )

    def quality_score(variant):
        quality = str(variant.get("quality") or "").lower()
        k_match = re.search(r"(\d+(?:\.\d+)?)\s*k", quality)
        if k_match:
            return int(float(k_match.group(1)) * 1000)
        p_match = re.search(r"(\d{3,5})\s*p", quality)
        if p_match:
            return int(p_match.group(1))

        numeric_fields = []
        for key in ["height", "width"]:
            try:
                numeric_fields.append(int(variant.get(key) or 0))
            except (TypeError, ValueError):
                pass
        if numeric_fields:
            return max(numeric_fields)

        nums = [int(n) for n in re.findall(r"\d+", quality)]
        return max(nums) if nums else 0

    def label_score(variant):
        label = str(variant.get("label") or "").lower()
        if label == "concat":
            return 3
        if label == "source":
            return 2
        return 1

    def size_score(variant):
        try:
            return int(variant.get("file_size") or variant.get("size") or 0)
        except (TypeError, ValueError):
            return 0

    try:
        data = gopro_get(session, f"/media/{media_id}/download")
        variations = data.get("_embedded", {}).get("variations", [])

        for label in label_preference:
            candidates = [v for v in variations if v.get("label") == label and v.get("available") and v.get("url")]
            if not candidates:
                continue
            best = max(candidates, key=lambda v: (quality_score(v), size_score(v)))
            best_size = size_score(best)
            if expected_size and best_size and best_size < 0.9 * expected_size:
                log.warning(
                    f"Best '{label}' variant for {media_id} is suspiciously small "
                    f"({best_size/1e9:.2f} GB vs GoPro-reported {expected_size/1e9:.2f} GB) — "
                    f"skipping, trying next label preference"
                )
                continue
            log.info(
                f"Using GoPro download variant: label={label} quality={best.get('quality','')} "
                f"size={best_size/1e9:.2f} GB"
            )
            return best["url"]

        available = [v for v in variations if v.get("available") and v.get("url")]
        if not available:
            log.warning(f"No downloadable GoPro variant found for {media_id}")
            log_variants(variations)
            return None

        log.warning(f"No preferred label variant passed the size check for {media_id}; falling back to largest available variant")
        log_variants(variations)
        best = max(available, key=lambda v: (quality_score(v), label_score(v), size_score(v)))
        log.info(
            "Using fallback GoPro download variant: label=%s quality=%s width=%s height=%s size=%s",
            best.get("label", ""),
            best.get("quality", ""),
            best.get("width", ""),
            best.get("height", ""),
            best.get("file_size") or best.get("size") or "",
        )
        return best["url"]
    except Exception as e:
        log.error(f"Failed to get download URL for {media_id}: {e}")
        return None


def download_video(url, dest_path, max_retries=3):
    for attempt in range(1, max_retries + 1):
        if attempt > 1:
            wait = 30 * attempt
            log.info(f"Download retry {attempt}/{max_retries} in {wait}s...")
            time.sleep(wait)
            dest_path.unlink(missing_ok=True)
        log.info(f"Downloading to {dest_path.name} (attempt {attempt})...")
        try:
            with requests.get(url, stream=True, timeout=60) as r:
                r.raise_for_status()
                total = int(r.headers.get("content-length", 0))
                downloaded = 0
                start_time = time.time()
                _last_dl_print = 0
                with open(dest_path, "wb") as f:
                    for chunk in r.iter_content(chunk_size=1024 * 1024):
                        if not chunk:
                            continue
                        f.write(chunk)
                        downloaded += len(chunk)
                        elapsed = time.time() - start_time
                        speed = downloaded / elapsed if elapsed > 0 else 0
                        if total and speed > 0:
                            remaining = (total - downloaded) / speed
                            mins, secs = divmod(int(remaining), 60)
                            pct = downloaded / total * 100
                            if elapsed - _last_dl_print >= 2:
                                _last_dl_print = elapsed
                                print(f"  {pct:.1f}% ({downloaded/1e9:.2f}/{total/1e9:.2f} GB) — {speed/1e6:.1f} MB/s — ETA: {mins}m {secs}s", flush=True)
                print()
            log.info(f"Download complete: {dest_path.stat().st_size / 1e9:.2f} GB")
            return True
        except Exception as e:
            log.error(f"Download error (attempt {attempt}/{max_retries}): {e}")
            if attempt == max_retries:
                dest_path.unlink(missing_ok=True)
                return False
    return False


def get_youtube_service():
    creds = None
    if TOKEN_PATH.exists():
        creds = Credentials.from_authorized_user_file(str(TOKEN_PATH), YT_SCOPES)
    if not creds or not creds.valid:
        if creds and creds.expired and creds.refresh_token:
            log.info("Refreshing YouTube token...")
            creds.refresh(Request())
        else:
            flow = InstalledAppFlow.from_client_secrets_file(str(CREDS_PATH), YT_SCOPES)
            creds = flow.run_local_server(port=8080)
        TOKEN_PATH.write_text(creds.to_json())
    return build("youtube", "v3", credentials=creds)



def get_drive_service():
    """Get Google Drive service using the user OAuth token (same as YouTube)."""
    try:
        creds = None
        if TOKEN_PATH.exists():
            creds = Credentials.from_authorized_user_file(str(TOKEN_PATH), YT_SCOPES)
        if not creds or not creds.valid:
            if creds and creds.expired and creds.refresh_token:
                creds.refresh(Request())
        return build("drive", "v3", credentials=creds, cache_discovery=False)
    except Exception as e:
        log.warning(f"Could not initialise Drive service: {e}")
        return None


FFA_DRIVE_FOLDER_ID_FILE = BASE_DIR / ".ffa_drive_folder_id"


def get_ffa_drive_folder_id() -> str:
    if FFA_DRIVE_FOLDER_ID_FILE.exists():
        return FFA_DRIVE_FOLDER_ID_FILE.read_text().strip()
    return ""


def upload_source_to_drive(drive_svc, file_path: Path) -> str:
    """Upload a GoPro source file to Drive: FFA/Sources/. Returns file ID or empty string."""
    if not drive_svc:
        return ""
    try:
        ffa_id = get_ffa_drive_folder_id()
        if not ffa_id:
            log.warning("Drive: .ffa_drive_folder_id not set — cannot upload source")
            return ""

        # Find or create Sources subfolder inside the shared FFA folder
        def find_or_create(name, parent_id):
            q = f"name='{name}' and mimeType='application/vnd.google-apps.folder' and trashed=false and '{parent_id}' in parents"
            res = drive_svc.files().list(
                q=q, fields="files(id)", supportsAllDrives=True, includeItemsFromAllDrives=True
            ).execute()
            if res["files"]:
                return res["files"][0]["id"]
            meta = {"name": name, "mimeType": "application/vnd.google-apps.folder", "parents": [parent_id]}
            return drive_svc.files().create(
                body=meta, fields="id", supportsAllDrives=True
            ).execute()["id"]

        sources_id = find_or_create("Sources", ffa_id)

        # Skip if already uploaded
        existing = drive_svc.files().list(
            q=f"name='{file_path.name}' and '{sources_id}' in parents and trashed=false",
            fields="files(id)"
        ).execute()
        if existing["files"]:
            log.info(f"Drive: {file_path.name} already in FFA/Sources — skipping")
            return existing["files"][0]["id"]

        log.info(f"Uploading source to Drive: FFA/Sources/{file_path.name}")
        media = MediaFileUpload(str(file_path), mimetype="video/mp4", resumable=True)
        uploaded = drive_svc.files().create(
            body={"name": file_path.name, "parents": [sources_id]},
            media_body=media,
            fields="id",
            supportsAllDrives=True,
        ).execute()
        log.info(f"Drive upload complete: {file_path.name} -> {uploaded['id']}")
        return uploaded["id"]
    except Exception as e:
        log.warning(f"Drive source upload failed for {file_path.name}: {e}")
        return ""


def upload_to_youtube(service, video_path, title, description, gopro_filename="", max_retries=3):
    log.info(f"Uploading to YouTube: {title} ({gopro_filename})")
    body = {
        "snippet": {
            "title": title,
            "description": description,
            "tags": ["FFA", "Football For All", "Leicester", "grassroots football"],
            "categoryId": "17",
        },
        "status": {"privacyStatus": "unlisted", "selfDeclaredMadeForKids": False},
    }
    for attempt in range(1, max_retries + 1):
        if attempt > 1:
            wait = 30 * attempt
            log.info(f"Retry {attempt}/{max_retries} in {wait}s...")
            time.sleep(wait)
        try:
            media = MediaFileUpload(str(video_path), chunksize=50 * 1024 * 1024, resumable=True)
            request = service.videos().insert(part="snippet,status", body=body, media_body=media)
            response = None
            upload_start = time.time()
            _last_ul_print = 0
            while response is None:
                status, response = request.next_chunk()
                if status:
                    progress = status.progress()
                    elapsed = time.time() - upload_start
                    speed = progress / elapsed if elapsed > 0 else 0
                    eta = f"{int((1-progress)/speed//60)}m {int((1-progress)/speed%60)}s" if speed > 0 else "calculating..."
                    if elapsed - _last_ul_print >= 2:
                        _last_ul_print = elapsed
                        print(f"  [{gopro_filename}] {int(progress*100)}% — ETA: {eta}", flush=True)
            print()
            vid_id = response.get("id")
            log.info(f"YouTube upload complete: https://youtu.be/{vid_id}")
            return vid_id
        except Exception as e:
            log.error(f"YouTube upload error (attempt {attempt}/{max_retries}): {e}")
            if attempt == max_retries:
                return None
    return None


def _session_day_and_date(captured_at):
    """Return (day_name, 'D Mon YYYY', is_monday) in Europe/London, or None if unparseable."""
    try:
        dt = datetime.fromisoformat(captured_at.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        dt = dt.astimezone(ZoneInfo("Europe/London"))
        return dt.strftime("%A"), f"{dt.day} {dt.strftime('%b %Y')}", dt.weekday() == 0
    except Exception:
        return None


def make_title(filename, captured_at, camera_label=""):
    # camera_label is intentionally ignored: titles are camera-neutral. POV/player
    # suffixes (e.g. " | POVCam: Amani") are added manually in YouTube Studio.
    parts = _session_day_and_date(captured_at)
    when = f"{parts[0]} {parts[1]}" if parts else captured_at[:10]
    return f"Football Session in Leicester | {when} | FFA Leicester"


def make_description(filename, captured_at, camera_label=""):
    # camera_label is intentionally ignored: descriptions are camera-neutral.
    parts = _session_day_and_date(captured_at)
    when = f"{parts[0]} {parts[1]}" if parts else captured_at[:10]
    is_monday = parts[2] if parts else False
    monday_section = "\n\nThis is part of the FFA Monday League — our weekly competitive kickabout with individual player standings.\nCheck the league table: https://www.officialffa.co.uk/mnl\n" if is_monday else ""
    return (
        f"Watch FFA's community football session in Leicester on {when}.\n\n"
        f"Want to play with FFA? See upcoming sessions and book your place:\nhttps://www.officialffa.co.uk/book\n\n"
        f"FFA runs organised community football sessions and tournaments in Leicester. Players of different levels are welcome.\n"
        f"{monday_section}\nShop FFA merch: https://www.officialffa.co.uk/store\n\n"
        f"Follow us:\nInstagram: https://www.instagram.com/_official_ffa\nTikTok: https://www.tiktok.com/@official_ffa\n\n"
        f"#FFA #FFALeicester #FootballForAll #Leicester #GrassrootsFootball #5aside #MondayLeague"
    )


def filename_from_direct_url(url):
    name = Path(urlparse(url).path).name
    return name if name and "." in name else f"manual_upload_{datetime.now(timezone.utc).strftime('%Y%m%d_%H%M%S')}.mp4"


def upload_source_to_r2(yt_id: str, file_path: Path) -> bool:
    """Best-effort: save the original to R2 at the key ffa-media's worker
    reads (cache/youtube/<id>/master.mp4) so renders skip YouTube.
    No-op unless the S3_* env vars are set. Never raises."""
    endpoint = os.environ.get("S3_ENDPOINT_URL")
    bucket = os.environ.get("S3_BUCKET")
    key_id = os.environ.get("S3_ACCESS_KEY_ID") or os.environ.get("AWS_ACCESS_KEY_ID")
    secret = os.environ.get("S3_SECRET_ACCESS_KEY") or os.environ.get("AWS_SECRET_ACCESS_KEY")
    if not (endpoint and bucket and key_id and secret and yt_id):
        log.info("R2: not configured - skipping original upload")
        return False
    try:
        import boto3

        s3 = boto3.client(
            "s3", endpoint_url=endpoint, aws_access_key_id=key_id,
            aws_secret_access_key=secret, region_name="auto",
        )
        key = f"cache/youtube/{re.sub(r'[^A-Za-z0-9._-]', '_', yt_id)}/master.mp4"
        try:
            s3.head_object(Bucket=bucket, Key=key)
            log.info(f"R2: {key} already present - skipping")
            return True
        except Exception:
            pass
        log.info(f"Uploading original to R2: {key}")
        s3.upload_file(str(file_path), bucket, key, ExtraArgs={"ContentType": "video/mp4"})
        s3.put_object(Bucket=bucket, Key=key.rsplit("/", 1)[0] + "/original.keep", Body=b"")
        log.info(f"R2 upload complete: {key}")
        return True
    except Exception as e:
        log.warning(f"R2 original upload failed for {file_path.name}: {e}")
        return False


def upload_item(con, yt, session, item, camera_label="", force=False):
    media_id = item["id"]
    filename = item["filename"]
    original_captured_at = item.get("captured_at", "")
    created_at = item.get("created_at", "")
    effective_at, effective_reason = effective_media_datetime(item)
    upload_date = datetime_to_gopro_z(effective_at)
    file_size = int(item.get("file_size", 0) or 0)

    log.info(f"Processing: {filename} ({upload_date[:10]}) Camera {camera_label or '-'} — {file_size/1e9:.1f} GB")
    if effective_reason:
        log.warning(f"Using corrected date for {filename}: {effective_reason}. original_captured_at={original_captured_at or '(none)'}, created_at={created_at or '(none)'}, upload_date={upload_date}")

    dl_url = get_concat_download_url(session, media_id, expected_size=file_size)
    if not dl_url:
        log.warning(f"Skipping {filename} — no download URL")
        mark_failed(con, media_id, "no download URL")
        return
    dest = DOWNLOAD_DIR / filename
    if not download_video(dl_url, dest):
        mark_failed(con, media_id, "download failed")
        return
    if file_size:
        actual_size = dest.stat().st_size
        if actual_size < 0.9 * file_size:
            log.error(
                f"Downloaded file for {filename} is {actual_size/1e9:.2f} GB but GoPro reports "
                f"{file_size/1e9:.2f} GB — wrong/truncated variant, aborting upload"
            )
            mark_failed(con, media_id, "downloaded file smaller than GoPro-reported size")
            dest.unlink(missing_ok=True)
            return
    if force:
        log.warning(f"Manual force upload enabled for {filename}; skipping DB/filename duplicate blockers")
    description = make_description(filename, upload_date, camera_label)
    description += f"\n\nFFA_MEDIA_ID:{media_id}\nFFA_FILENAME:{filename}\nFFA_CAPTURED_AT:{original_captured_at}\nFFA_CREATED_AT:{created_at}\nFFA_EFFECTIVE_AT:{upload_date}"
    yt_id = upload_to_youtube(yt, dest, make_title(filename, upload_date, camera_label), description, gopro_filename=filename)
    if yt_id:
        mark_uploaded(con, media_id, filename, upload_date, yt_id)
        upload_source_to_r2(yt_id, dest)
        notify_uploaded(yt_id, make_title(filename, upload_date, camera_label))
        upload_source_to_drive(get_drive_service(), dest)
        dest.unlink(missing_ok=True)
        log.info(f"Done: {filename} Camera {camera_label or '-'} -> https://youtu.be/{yt_id}")
    else:
        mark_failed(con, media_id, "youtube upload failed")
        log.error(f"Upload failed for {filename} — will retry after 6h (or 24h after 3 failures)")


def run_direct_upload(con):
    if not DIRECT_UPLOAD_URL:
        return False
    filename = DIRECT_UPLOAD_FILENAME or filename_from_direct_url(DIRECT_UPLOAD_URL)
    captured_at = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    url_hash = hashlib.sha256(DIRECT_UPLOAD_URL.encode("utf-8")).hexdigest()[:16]
    media_id = f"direct:{filename}:{url_hash}"
    log.info("=" * 60)
    log.info("Manual direct URL upload mode enabled")
    log.info(f"Direct URL filename: {filename}")
    if already_uploaded(con, media_id, filename):
        log.warning(f"Skipping manual upload for {filename} — already in uploaded.db")
        return True
    dest = DOWNLOAD_DIR / filename
    if not download_video(DIRECT_UPLOAD_URL, dest):
        mark_failed(con, media_id, "direct URL download failed")
        log.error(f"Manual upload failed for {filename} — could not download direct URL")
        return True
    description = make_description(filename, captured_at, "Manual")
    description += f"\n\nFFA_MEDIA_ID:{media_id}\nFFA_FILENAME:{filename}\nFFA_DIRECT_UPLOAD_URL:{DIRECT_UPLOAD_URL}"
    yt_id = upload_to_youtube(yt, dest, make_title(filename, captured_at, "Manual"), description, gopro_filename=filename)
    if yt_id:
        mark_uploaded(con, media_id, filename, captured_at, yt_id)
        notify_uploaded(yt_id, make_title(filename, captured_at, "Manual"))
        dest.unlink(missing_ok=True)
        log.info(f"Manual upload done: {filename} -> https://youtu.be/{yt_id}")
    else:
        mark_failed(con, media_id, "direct URL youtube upload failed")
    return True


def run_manual_gopro_filename(con):
    if not MANUAL_GOPRO_FILENAME:
        return False
    session = get_authenticated_gopro_session()
    item = fetch_media_by_filename(session, MANUAL_GOPRO_FILENAME)
    if not item:
        return True
    reasons, summary = describe_media_filter(con, item)
    if reasons:
        log.warning(f"Manual filename matched but would normally be filtered: {summary} — {'; '.join(reasons)}")
        if any("file below 100MB" in r for r in reasons):
            log.error("Manual upload stopped because the matched file is below the 100MB safety filter")
            return True
        for row in db_upload_rows_for_filename(con, item.get("filename")):
            log.warning(f"Manual DB match: media_id={row[0]} filename={row[1]} captured_at={row[2]} youtube_id={row[3]} uploaded_at={row[4]}")
        log.info("Manual filename override will force upload unless it is below 100MB")
    yt = get_youtube_service()
    upload_item(con, yt, session, item, camera_label="Manual", force=True)
    return True


def run():
    con = init_db()
    if run_direct_upload(con):
        return
    if run_manual_gopro_filename(con):
        return

    session, new_items = get_new_items(con)
    if not new_items:
        log.info("No new GoPro videos accepted for upload after filtering. See filter logs above for details.")
        return

    # If a specific media_id was requested (scanner-driven, one video per run),
    # filter to just that item. Ignore everything else.
    media_id_override = os.environ.get("MEDIA_ID_OVERRIDE", "").strip()
    if media_id_override:
        matched = [item for item in new_items if item.get("id", "") == media_id_override]
        if not matched:
            log.info(f"MEDIA_ID_OVERRIDE={media_id_override} not found in accepted items — nothing to do.")
            return
        new_items = matched
        log.info(f"MEDIA_ID_OVERRIDE set — restricting to single video: {media_id_override}")

    log.info("=" * 60)
    log.info(f"FFA GoPro -> YouTube uploader starting — {len(new_items)} new video(s)")
    yt = get_youtube_service()
    camera_labels = "ABCDEFGH"
    day_counters = defaultdict(int)
    for item in new_items:
        date_key = effective_media_date_string(item)[:10]
        cam_index = day_counters[date_key]
        camera_label = camera_labels[cam_index] if cam_index < len(camera_labels) else str(cam_index + 1)
        day_counters[date_key] += 1
        upload_item(con, yt, session, item, camera_label=camera_label)
    log.info("All done.")


if __name__ == "__main__":
    run()




