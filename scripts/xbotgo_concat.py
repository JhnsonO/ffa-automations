#!/usr/bin/env python3
"""
XbotGo Concat + Upload
- Downloads all clips for a group_prefix from Google Drive XbotGo/Inbox/
- group_prefix is a session key from the scanner (its first clip's start,
  YYYY-MM-DD-HH-MM-SS). By hand it can also be YYYY-MM-DD or YYYY-MM-DD-HH,
  which take every clip from that day or hour
- Concatenates with FFmpeg (stream copy, no re-encode)
- Uploads concatenated file to Google Drive XbotGo/Done/
- Uploads to YouTube
- Logs to xbotgo.db
- Cleans up source clips from Drive Inbox
"""

import logging
import os
import re
import sqlite3
import subprocess
import sys

sys.path.insert(0, str(__import__('pathlib').Path(__file__).resolve().parent.parent))
from ffa_notify import notify_uploaded, session_time_label, upload_source_to_r2  # noqa: E402
from xbotgo_sessions import (  # noqa: E402
    DRIVE_FIELDS, clip_start, duration_ms, group_sessions, is_session_key,
)
import base64
import json
import urllib.request
import time
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from googleapiclient.discovery import build
from googleapiclient.http import MediaFileUpload

BASE_DIR   = Path(__file__).parent.parent
DB_PATH    = BASE_DIR / "xbotgo.db"
CREDS_PATH = BASE_DIR / "youtube_credentials.json"
TOKEN_PATH = BASE_DIR / "youtube_token.json"
WORK_DIR   = BASE_DIR / "xbotgo_work"
WORK_DIR.mkdir(exist_ok=True)

YT_SCOPES = [
    "https://www.googleapis.com/auth/youtube.upload",
    "https://www.googleapis.com/auth/youtube.readonly",
    "https://www.googleapis.com/auth/drive",
]

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    handlers=[logging.StreamHandler(sys.stdout)],
)
log = logging.getLogger(__name__)


# ── Auth ──────────────────────────────────────────────────────────────────────

def get_credentials():
    creds = None
    if TOKEN_PATH.exists():
        creds = Credentials.from_authorized_user_file(str(TOKEN_PATH), YT_SCOPES)
    if not creds or not creds.valid:
        if creds and creds.expired and creds.refresh_token:
            log.info("Refreshing credentials...")
            creds.refresh(Request())
            TOKEN_PATH.write_text(creds.to_json())
        else:
            log.error("Credentials invalid and cannot be refreshed non-interactively")
            sys.exit(1)
    return creds


def get_drive_service(creds):
    return build("drive", "v3", credentials=creds, cache_discovery=False)


def get_youtube_service(creds):
    return build("youtube", "v3", credentials=creds)


# ── DB ────────────────────────────────────────────────────────────────────────

def init_db():
    con = sqlite3.connect(DB_PATH)
    con.execute("""
        CREATE TABLE IF NOT EXISTS scan_state (
            group_prefix TEXT PRIMARY KEY,
            file_count   INTEGER,
            last_seen    TEXT
        )
    """)
    con.execute("""
        CREATE TABLE IF NOT EXISTS xbotgo_uploads (
            group_prefix TEXT PRIMARY KEY,
            filename     TEXT,
            youtube_id   TEXT,
            uploaded_at  TEXT,
            file_count   INTEGER
        )
    """)
    con.execute("""
        CREATE TABLE IF NOT EXISTS uploaded_clips (
            name        TEXT PRIMARY KEY,
            session_key TEXT
        )
    """)
    con.commit()
    return con


def merge_latest_db(con):
    """Add rows saved to the repo since this job started. Two sessions from one
    night upload side by side, and each saves the whole file at the end: without
    this, the last to finish would wipe the other's record. Never raises."""
    token, repo = os.environ.get("GH_PAT", ""), os.environ.get("REPO", "")
    if not (token and repo):
        return
    latest = WORK_DIR / "latest_xbotgo.db"
    try:
        req = urllib.request.Request(
            f"https://api.github.com/repos/{repo}/contents/xbotgo.db",
            headers={"Authorization": f"token {token}"},
        )
        with urllib.request.urlopen(req, timeout=30) as r:
            latest.write_bytes(base64.b64decode(json.loads(r.read())["content"]))
        merge_db_file(con, latest)
    except Exception as e:  # noqa: BLE001
        log.warning(f"Could not merge the latest xbotgo.db: {e}")
    finally:
        latest.unlink(missing_ok=True)


def merge_db_file(con, path):
    other = sqlite3.connect(path)
    try:
        tables = {r[0] for r in other.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        for table, marks in (("xbotgo_uploads", "?,?,?,?,?"), ("uploaded_clips", "?,?")):
            if table in tables:
                con.executemany(
                    f"INSERT OR IGNORE INTO {table} VALUES ({marks})",
                    other.execute(f"SELECT * FROM {table}").fetchall(),
                )
        if "scan_state" in tables:  # the scanner owns this one: take its copy
            con.execute("DELETE FROM scan_state")
            con.executemany(
                "INSERT INTO scan_state VALUES (?,?,?)",
                other.execute("SELECT * FROM scan_state").fetchall(),
            )
        con.commit()
    finally:
        other.close()


def mark_uploaded(con, group_prefix, filename, youtube_id, file_count, clip_names=()):
    con.executemany(
        "INSERT OR REPLACE INTO uploaded_clips (name, session_key) VALUES (?,?)",
        [(name, group_prefix) for name in clip_names],
    )
    con.execute(
        "INSERT OR REPLACE INTO xbotgo_uploads (group_prefix, filename, youtube_id, uploaded_at, file_count) VALUES (?,?,?,?,?)",
        (group_prefix, filename, youtube_id, datetime.now(timezone.utc).isoformat(), file_count)
    )
    con.commit()


# ── Drive helpers ─────────────────────────────────────────────────────────────

def find_or_create_folder(drive, name, parent_id):
    q = f"name='{name}' and mimeType='application/vnd.google-apps.folder' and trashed=false and '{parent_id}' in parents"
    res = drive.files().list(q=q, fields="files(id)", supportsAllDrives=True, includeItemsFromAllDrives=True).execute()
    if res["files"]:
        return res["files"][0]["id"]
    meta = {"name": name, "mimeType": "application/vnd.google-apps.folder", "parents": [parent_id]}
    return drive.files().create(body=meta, fields="id", supportsAllDrives=True).execute()["id"]


def get_xbotgo_root(drive):
    # Search without 'root' constraint first — user may have created folder inside a subfolder
    q = "name='XbotGo' and mimeType='application/vnd.google-apps.folder' and trashed=false"
    res = drive.files().list(q=q, fields="files(id,name,parents)", pageSize=10).execute()
    log.info(f"XbotGo folder search results: {res['files']}")
    if res["files"]:
        return res["files"][0]["id"]
    log.info("XbotGo folder not found — creating it")
    meta = {"name": "XbotGo", "mimeType": "application/vnd.google-apps.folder"}
    return drive.files().create(body=meta, fields="id").execute()["id"]


def list_all_inbox_clips(drive, inbox_id):
    """List ALL files in Inbox (no MIME filter — let filename suffix decide), sorted by name."""
    q = f"'{inbox_id}' in parents and trashed=false"
    results = []
    page_token = None
    while True:
        params = dict(q=q, fields=DRIVE_FIELDS, pageSize=100,
                      supportsAllDrives=True, includeItemsFromAllDrives=True)
        if page_token:
            params["pageToken"] = page_token
        res = drive.files().list(**params).execute()
        results.extend(res.get("files", []))
        page_token = res.get("nextPageToken")
        if not page_token:
            break
    for f in results:
        log.info(f"  Inbox file: {f['name']} | {f['mimeType']}")
    # Keep only files with .mp4 extension
    mp4s = [f for f in results if f["name"].lower().endswith(".mp4")]
    log.info(f"Total in Inbox: {len(results)}, MP4s: {len(mp4s)}")
    return sorted(mp4s, key=lambda f: f["name"])


def filter_clips_by_prefix(all_clips, group_prefix):
    """
    Filter clips whose filename contains group_prefix.
    Uses 'in' not 'startswith' to handle Drive adding 'Copy of ' prefix.
    group_prefix can be:
      - YYYY-MM-DD       -> matches all clips from that date
      - YYYY-MM-DD-HH    -> matches only clips from that hour
    """
    matched = [c for c in all_clips if group_prefix in c["name"]]
    # Playing order. By name, Drive's "Copy of ..." would jump ahead.
    matched.sort(key=lambda c: (clip_start(c["name"]) or datetime.max, c["name"]))
    log.info(f"Prefix '{group_prefix}' matched {len(matched)}/{len(all_clips)} clips in Inbox")
    return matched


def pick_clips(drive, con, all_clips, group_prefix, redo=False):
    """The clips to join: the session's when given a session key, else every
    clip from that day or hour. Clips already in a video are skipped unless
    redo (skip_duplicate=true), when they were put back on purpose."""
    if not is_session_key(group_prefix):
        return filter_clips_by_prefix(all_clips, group_prefix)
    done = set() if redo else {row[0] for row in con.execute("SELECT name FROM uploaded_clips")}
    waiting = [c for c in all_clips if c["name"] not in done]
    groups = group_sessions(waiting, lambda clip: duration_ms(drive, clip))
    log.info(f"Sessions in Inbox: { {k: len(v) for k, v in groups.items()} }")
    return groups.get(group_prefix, [])


def download_clip(drive, file_id, dest_path):
    import io
    from googleapiclient.http import MediaIoBaseDownload

    request = drive.files().get_media(fileId=file_id)
    with open(dest_path, "wb") as fh:
        downloader = MediaIoBaseDownload(fh, request, chunksize=50 * 1024 * 1024)
        done = False
        while not done:
            status, done = downloader.next_chunk()
            if status:
                log.info(f"  {dest_path.name}: {int(status.progress() * 100)}%")
    log.info(f"  Downloaded: {dest_path.name} ({dest_path.stat().st_size / 1e6:.1f} MB)")


def upload_to_drive(drive, local_path, parent_id, filename):
    log.info(f"Uploading {filename} to Drive Done/...")
    media = MediaFileUpload(str(local_path), mimetype="video/mp4", resumable=True)
    file_meta = {"name": filename, "parents": [parent_id]}
    uploaded = drive.files().create(body=file_meta, media_body=media, fields="id").execute()
    log.info(f"Drive upload complete: {filename} -> {uploaded['id']}")
    return uploaded["id"]


def delete_drive_file(drive, file_id, name):
    try:
        drive.files().delete(fileId=file_id).execute()
        log.info(f"Deleted from Drive Inbox: {name}")
    except Exception as e:
        log.warning(f"Could not delete {name} from Drive: {e}")


# ── FFmpeg concat ─────────────────────────────────────────────────────────────

def concatenate_clips(clip_paths, output_path):
    concat_list = WORK_DIR / "concat_list.txt"
    with open(concat_list, "w") as f:
        for p in clip_paths:
            f.write(f"file '{p}'\n")

    log.info(f"Concatenating {len(clip_paths)} clips -> {output_path.name}")
    cmd = [
        "ffmpeg", "-y",
        "-f", "concat",
        "-safe", "0",
        "-i", str(concat_list),
        "-c", "copy",
        str(output_path)
    ]
    result = subprocess.run(cmd, capture_output=True, text=True)
    if result.returncode != 0:
        log.error(f"FFmpeg concat failed:\n{result.stderr[-2000:]}")
        raise RuntimeError(f"FFmpeg concat failed with exit code {result.returncode}")

    size_mb = output_path.stat().st_size / 1e6
    log.info(f"Concat complete: {output_path.name} ({size_mb:.1f} MB)")
    return output_path


# ── Title / description ───────────────────────────────────────────────────────

def parse_prefix_dt(group_prefix):
    """Parse a session key, YYYY-MM-DD-HH or YYYY-MM-DD into a datetime."""
    for fmt in ["%Y-%m-%d-%H-%M-%S", "%Y-%m-%d-%H", "%Y-%m-%d"]:
        try:
            return datetime.strptime(group_prefix, fmt)
        except ValueError:
            continue
    return None


def _day_and_date(group_prefix):
    """(day name, 'D Mon YYYY', is_monday), worded the same way as the GoPro uploads."""
    dt = parse_prefix_dt(group_prefix)
    if not dt:
        return "", group_prefix, False
    return dt.strftime("%A"), f"{dt.day} {dt.strftime('%b %Y')}", dt.weekday() == 0


def make_title(group_prefix, clip_names=()):
    day_name, date_str, _ = _day_and_date(group_prefix)
    when = f"{day_name} {date_str}".strip()
    starts = [s for s in map(clip_start, clip_names) if s]
    time_part = f" | {session_time_label(min(starts))}" if starts else ""
    # "FOLLOWcam" stays on the end: the app reads it to name the camera.
    return f"Football Session in Leicester | {when} | FFA Leicester{time_part} | FOLLOWcam"


def recorded_at_tags(clip_names):
    """Tag lines telling FFA Media when filming started (not when we uploaded).

    XbotGo names clips with the phone's local time: 2026-06-19-18-13-01_<ms>.mp4
    """
    starts = []
    for name in clip_names:
        m = re.search(r"(\d{4}-\d{2}-\d{2}-\d{2}-\d{2}-\d{2})", name)
        if not m:
            continue
        try:
            local = datetime.strptime(m.group(1), "%Y-%m-%d-%H-%M-%S")
        except ValueError:
            continue
        starts.append(local.replace(tzinfo=ZoneInfo("Europe/London")))
    if not starts:
        return ""
    stamp = min(starts).astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    return f"\n\nFFA_CAPTURED_AT:{stamp}\nFFA_EFFECTIVE_AT:{stamp}"


def make_description(group_prefix, clip_names=()):
    day_name, date_str, is_monday = _day_and_date(group_prefix)
    when = f"{day_name} {date_str}".strip()
    monday_section = (
        "\n\nThis is part of the FFA Monday League — our weekly competitive kickabout with individual player standings.\n"
        "Check the league table: https://www.officialffa.co.uk/mnl\n"
    ) if is_monday else ""
    monday_tag = " #MondayLeague" if is_monday else ""

    return (
        f"Watch FFA's community football session in Leicester on {when}.\n\n"
        f"Want to play with FFA? See upcoming sessions and book your place:\nhttps://www.officialffa.co.uk/book\n\n"
        f"FFA runs organised community football sessions and tournaments in Leicester. Players of different levels are welcome.\n"
        f"{monday_section}\nShop FFA merch: https://www.officialffa.co.uk/store\n\n"
        f"Follow us:\nInstagram: https://www.instagram.com/_official_ffa\nTikTok: https://www.tiktok.com/@official_ffa\n\n"
        f"#FFA #FFALeicester #FootballForAll #Leicester #GrassrootsFootball #5aside #XbotGo{monday_tag}"
        f"{recorded_at_tags(clip_names)}"
    )


# ── YouTube ───────────────────────────────────────────────────────────────────

def upload_to_youtube(yt, video_path, title, description, max_retries=3):
    log.info(f"Uploading to YouTube: {title}")
    body = {
        "snippet": {
            "title": title,
            "description": description,
            "tags": ["FFA", "Football For All", "Leicester", "grassroots football", "XbotGo"],
            "categoryId": "17",
        },
        "status": {"privacyStatus": "unlisted", "selfDeclaredMadeForKids": False},
    }
    for attempt in range(1, max_retries + 1):
        if attempt > 1:
            wait = 30 * attempt
            log.info(f"YouTube retry {attempt}/{max_retries} in {wait}s...")
            time.sleep(wait)
        try:
            media = MediaFileUpload(str(video_path), chunksize=50 * 1024 * 1024, resumable=True)
            request = yt.videos().insert(part="snippet,status", body=body, media_body=media)
            response = None
            start = time.time()
            while response is None:
                status, response = request.next_chunk()
                if status:
                    log.info(f"  YouTube upload: {int(status.progress() * 100)}% ({time.time()-start:.0f}s)")
            vid_id = response.get("id")
            log.info(f"YouTube upload complete: https://youtu.be/{vid_id}")
            return vid_id
        except Exception as e:
            log.error(f"YouTube upload error (attempt {attempt}/{max_retries}): {e}")
            if attempt == max_retries:
                return None
    return None


# ── Alert ─────────────────────────────────────────────────────────────────────

def send_alert(subject, body):
    try:
        import json, urllib.request as ureq
        api_key    = os.environ.get("ALERT_EMAIL_KEY", "")
        from_email = os.environ.get("ALERT_EMAIL_FROM", "")
        to_email   = os.environ.get("ALERT_EMAIL_TO", "")
        if not all([api_key, from_email, to_email]):
            log.warning("Alert email secrets not set — skipping alert")
            return
        payload = {
            "personalizations": [{"to": [{"email": to_email}]}],
            "from": {"email": from_email},
            "subject": subject,
            "content": [{"type": "text/plain", "value": body}],
        }
        req = ureq.Request(
            "https://api.sendgrid.com/v3/mail/send",
            data=json.dumps(payload).encode(), method="POST",
            headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
        )
        ureq.urlopen(req, timeout=15)
        log.info("Alert email sent")
    except Exception as e:
        log.warning(f"Alert email failed: {e}")


# ── Main ──────────────────────────────────────────────────────────────────────

def run():
    group_prefix   = os.environ.get("GROUP_PREFIX", "").strip()
    force          = os.environ.get("FORCE", "false").strip().lower() == "true"
    skip_duplicate = os.environ.get("SKIP_DUPLICATE", "false").strip().lower() == "true"

    if not group_prefix:
        log.error("GROUP_PREFIX not set")
        sys.exit(1)

    log.info(f"XbotGo concat starting: group_prefix={group_prefix} force={force} skip_duplicate={skip_duplicate}")

    con   = init_db()
    creds = get_credentials()
    drive = get_drive_service(creds)
    yt    = get_youtube_service(creds)

    # Check not already done (unless explicitly overridden)
    row = con.execute("SELECT youtube_id FROM xbotgo_uploads WHERE group_prefix=?", (group_prefix,)).fetchone()
    if row and not skip_duplicate:
        log.info(f"Already uploaded: {group_prefix} -> https://youtu.be/{row[0]}")
        log.info("Re-run with skip_duplicate=true to force reprocessing (e.g. you missed a clip).")
        return

    if row and skip_duplicate:
        # Re-run: give this pass a unique DB/output key so we don't clobber the original record
        rerun_suffix = datetime.now(timezone.utc).strftime("%H%M%S")
        db_key = f"{group_prefix}_rerun{rerun_suffix}"
        log.info(f"skip_duplicate=true — original upload preserved, this pass will be logged as '{db_key}'")
    else:
        db_key = group_prefix

    # Locate folders
    root_id  = get_xbotgo_root(drive)
    inbox_id = find_or_create_folder(drive, "Inbox", root_id)
    done_id  = find_or_create_folder(drive, "Done", root_id)

    # List ALL clips in Inbox, then filter by prefix in Python
    all_clips = list_all_inbox_clips(drive, inbox_id)
    clips = pick_clips(drive, con, all_clips, group_prefix, redo=skip_duplicate)

    if not clips:
        log.error(f"No clips found in Inbox matching prefix '{group_prefix}'")
        log.info(f"All files in Inbox: {[c['name'] for c in all_clips]}")
        send_alert(
            f"[FFA XbotGo] No clips found for {group_prefix}",
            f"xbotgo-concat.yml ran for {group_prefix} but found no matching clips.\n"
            f"Files in Inbox: {[c['name'] for c in all_clips]}"
        )
        sys.exit(1)

    log.info(f"Found {len(clips)} clip(s) for {group_prefix}:")
    for c in clips:
        log.info(f"  {c['name']}")

    # Download all clips
    local_clips = []
    for clip in clips:
        dest = WORK_DIR / clip["name"]
        log.info(f"Downloading {clip['name']}...")
        download_clip(drive, clip["id"], dest)
        local_clips.append(dest)

    # Concatenate
    output_name = f"{db_key}_concat.mp4"
    output_path = WORK_DIR / output_name
    try:
        concatenate_clips(local_clips, output_path)
    except Exception as e:
        log.error(f"Concat failed: {e}")
        send_alert(
            f"[FFA XbotGo] Concat failed for {group_prefix}",
            f"FFmpeg concat failed.\n\nError: {e}"
        )
        sys.exit(1)

    # Upload to Drive Done/
    try:
        upload_to_drive(drive, output_path, done_id, output_name)
    except Exception as e:
        log.warning(f"Drive upload to Done/ failed: {e} — continuing to YouTube anyway")

    # Upload to YouTube
    title       = make_title(group_prefix, [clip["name"] for clip in clips])
    description = make_description(group_prefix, [clip["name"] for clip in clips])
    yt_id = upload_to_youtube(yt, output_path, title, description)
    if yt_id:
        # Original to R2 first, so the app can render without fetching from YouTube.
        upload_source_to_r2(yt_id, output_path)
        notify_uploaded(yt_id, title)

    if not yt_id:
        log.error("YouTube upload failed")
        send_alert(
            f"[FFA XbotGo] YouTube upload failed for {group_prefix}",
            f"Concat succeeded but YouTube upload failed.\n"
            f"Concatenated file saved in Drive XbotGo/Done/{output_name}"
        )
        sys.exit(1)

    # Log to DB (uses db_key so duplicate re-runs don't overwrite the original record)
    mark_uploaded(con, db_key, output_name, yt_id, len(clips), [clip["name"] for clip in clips])
    merge_latest_db(con)
    log.info(f"Logged to xbotgo.db: {db_key}")

    # Clean up source clips from Drive Inbox
    log.info("Cleaning up source clips from Drive Inbox...")
    for clip in clips:
        delete_drive_file(drive, clip["id"], clip["name"])

    # Clean up local work files
    for p in local_clips:
        p.unlink(missing_ok=True)
    output_path.unlink(missing_ok=True)

    log.info(f"All done: {group_prefix} -> https://youtu.be/{yt_id}")
    con.close()


if __name__ == "__main__":
    run()
