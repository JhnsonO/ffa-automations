"""XbotGo scanner on Railway.

Every 15 minutes, runs scripts/xbotgo_scanner.py against the Drive Inbox and
starts xbotgo-concat.yml on GitHub for each session that is ready. Joining and
uploading stay on GitHub.

LIVE only when XBOTGO_LIVE=1. Otherwise it is in test mode: it notes what it
would have started and starts nothing.

Never two uploads of one session: "sent" is saved to storage BEFORE the upload
is started, and a session that was sent is left alone for SENT_HOLD. After that
it is tried again only if its clips are still in the Inbox (the upload failed).
Do not also run the GitHub scanner on a timer: each would start its own upload.

Drive is only read: the scanner's "make the folder if it's missing" steps are
swapped for lookups. State is scanner-shadow/xbotgo.json in private storage.
"""
import json
import os
import sqlite3
import sys
import tempfile
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(ROOT), str(ROOT / "scripts")]

from railway_scanner.shadow import KEEP_DAYS, read_json, storage  # noqa: E402

LOGIN_KEY = "secrets/google_drive_login.json"
STATE_KEY = "scanner-shadow/xbotgo.json"
SENT_HOLD = timedelta(hours=2)
FOLDER = "mimeType='application/vnd.google-apps.folder' and trashed=false"


def drive_service(login):
    from google.auth.transport.requests import Request
    from google.oauth2.credentials import Credentials
    from googleapiclient.discovery import build
    creds = Credentials(None, **{k: login[k] for k in ("refresh_token", "token_uri", "client_id", "client_secret")})
    creds.refresh(Request())
    return build("drive", "v3", credentials=creds, cache_discovery=False)


def upload_record():
    """xbotgo.db from GitHub. Signed in, because anonymous reads get refused."""
    req = urllib.request.Request(
        f"https://api.github.com/repos/{os.environ['REPO']}/contents/xbotgo.db",
        headers={"Authorization": f"Bearer {os.environ['GH_PAT']}", "Accept": "application/vnd.github.raw+json",
                 "User-Agent": "ffa-xbotgo-scanner"})
    with urllib.request.urlopen(req, timeout=30) as r:
        return r.read()


def sender(start, state, save, now):
    """start(key), but at most once per SENT_HOLD, and noted before it happens."""
    sent = state["sent"]

    def send(key):
        if key in sent and now - datetime.fromisoformat(sent[key]) < SENT_HOLD:
            print(f"XBOTGO {key}: already sent at {sent[key]}, leaving it to finish")
            return
        sent[key] = now.isoformat(timespec="seconds")
        try:
            save()
        except Exception:
            del sent[key]  # not started
            raise
        try:
            start(key)
        except urllib.error.HTTPError as e:
            if e.code < 500:  # a clear no, so nothing started: next scan tries again
                del sent[key]
                save()
            raise  # anything else may have started it: hold, never risk a second upload
        print(f"XBOTGO SENT {key}")
    return send


def folder_id(drive, name, parent):
    """Like the live lookup, but a missing folder is an error, never created."""
    found = drive.files().list(q=f"name='{name}' and {FOLDER} and '{parent}' in parents", fields="files(id)",
                               supportsAllDrives=True, includeItemsFromAllDrives=True).execute()["files"]
    if not found:
        raise RuntimeError(f"Drive folder {name} not found")
    return found[0]["id"]


def scan(scanner, drive, state, live_db, now, send=None):
    """One pass of the scanner. Without send, ready sessions are only noted."""
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "xbotgo.db"
        path.write_bytes(live_db)
        scanner.DB_PATH = path
        # What is uploaded comes from the live record; the waiting clock is our own.
        con = scanner.init_db()
        con.execute("DELETE FROM scan_state")
        con.executemany("INSERT INTO scan_state VALUES (?,?,?)", state["waiting"])
        con.commit()
        con.close()

        groups, ready, uploads = {}, [], []

        def dispatch(key):
            if send:
                send(key)
            ready.append(key)

        group_sessions = scanner.group_sessions

        def remember(*args):
            groups.update(group_sessions(*args))
            return dict(groups)

        swaps = {
            "get_drive_service": lambda: drive,
            "get_xbotgo_root": lambda d: folder_id(d, "XbotGo", "root"),
            "find_or_create_folder": folder_id,
            "dispatch_concat": dispatch,
            "group_sessions": remember,
        }
        originals = {name: getattr(scanner, name) for name in swaps}
        try:
            for name, swap in swaps.items():
                setattr(scanner, name, swap)
            scanner.run()
        finally:
            for name, original in originals.items():
                setattr(scanner, name, original)
            # Also after a failure part-way: what was already sent stays noted.
            con = sqlite3.connect(path)
            state["waiting"] = [list(r) for r in con.execute("SELECT * FROM scan_state")]
            uploads = con.execute("SELECT group_prefix, uploaded_at, file_count FROM xbotgo_uploads").fetchall()
            con.close()
            note(state, groups, ready, uploads, now)


def note(state, groups, ready, uploads, now):
    records = state["records"]
    for key in ready:
        rec = records.setdefault(key, {})
        if "clips" not in rec:  # keep the first decision: that is what would have been uploaded
            rec.update(railway_ready_at=now.isoformat(timespec="seconds"), clips=[c["name"] for c in groups[key]])
    for key, uploaded_at, count in uploads:
        if uploaded_at >= state["started_at"] and "_rerun" not in key:
            records.setdefault(key, {}).update(uploaded_at=uploaded_at, live_clips=count)


def verdict(rec):
    if "clips" in rec and "uploaded_at" in rec:
        return "both, same clips" if len(rec["clips"]) == rec["live_clips"] else "both, DIFFERENT CLIPS"
    return "railway only so far" if "clips" in rec else "live only so far"


def main():
    now = datetime.now(timezone.utc)
    s3 = storage()
    state = read_json(s3, STATE_KEY) or {"started_at": now.isoformat(timespec="seconds")}
    for key, empty in (("waiting", []), ("records", {}), ("sent", {}), ("runs", 0), ("failed_runs", 0)):
        state.setdefault(key, empty)
    state["runs"] += 1
    live = os.environ.get("XBOTGO_LIVE") == "1"

    def save():
        s3.put_object(Bucket=os.environ["S3_BUCKET"], Key=STATE_KEY,
                      Body=json.dumps(state, indent=2).encode(), ContentType="application/json")

    try:
        login = read_json(s3, LOGIN_KEY)
        if not login:
            raise RuntimeError("no shared Google login yet")
        import xbotgo_scanner
        send = sender(xbotgo_scanner.dispatch_concat, state, save, now) if live else None
        scan(xbotgo_scanner, drive_service(login), state, upload_record(), now, send)
        state["last_ok_at"] = now.isoformat(timespec="seconds")
    except Exception as e:  # noqa: BLE001 - a missed scan is retried in 15 min
        problem = f"{type(e).__name__}: {str(e)[:200]}"
        state["failed_runs"] += 1
        state["last_problem"] = {"at": now.isoformat(timespec="seconds"), "what": problem}
        print(f"XBOTGO SCAN MISSED: {problem}")

    cutoff = (now - timedelta(days=KEEP_DAYS)).isoformat()
    state["records"] = {k: r for k, r in state["records"].items()
                        if max(r.get("railway_ready_at", ""), r.get("uploaded_at", "")) >= cutoff}
    state["sent"] = {k: at for k, at in state["sent"].items() if at >= cutoff}
    for key, rec in state["records"].items():
        print(f"XBOTGO COMPARE {key}: {verdict(rec)} | railway {rec.get('railway_ready_at', '-')} {len(rec.get('clips', []))} clip(s)"
              f" | uploaded {rec.get('uploaded_at', '-')} {rec.get('live_clips', '-')} clip(s)")
    print(f"XBOTGO SUMMARY runs={state['runs']} missed={state['failed_runs']} sessions={len(state['records'])} ({'LIVE' if live else 'test mode, nothing uploaded'})")
    save()


if __name__ == "__main__":
    main()
