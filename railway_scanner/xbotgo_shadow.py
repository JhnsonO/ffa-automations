"""XbotGo scanner on Railway, TEST MODE.

Runs the live scanner's own code (scripts/xbotgo_scanner.py) against the Drive
Inbox every 15 minutes, with its "start the upload" step swapped for a note.
So the decisions can't drift from the live ones, and nothing can be uploaded:
there is no GitHub token here. It only reads Drive: the live code's
"make the folder if it's missing" steps are swapped for read-only lookups.

Reads the shared Google login from private storage, and writes only
scanner-shadow/xbotgo.json there.
"""
import json
import os
import sqlite3
import sys
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(ROOT), str(ROOT / "scripts")]

from railway_scanner.shadow import KEEP_DAYS, fetch_repo, read_json, storage  # noqa: E402

LOGIN_KEY = "secrets/google_drive_login.json"
STATE_KEY = "scanner-shadow/xbotgo.json"
FOLDER = "mimeType='application/vnd.google-apps.folder' and trashed=false"


def drive_service(login):
    from google.auth.transport.requests import Request
    from google.oauth2.credentials import Credentials
    from googleapiclient.discovery import build
    creds = Credentials(None, **{k: login[k] for k in ("refresh_token", "token_uri", "client_id", "client_secret")})
    creds.refresh(Request())
    return build("drive", "v3", credentials=creds, cache_discovery=False)


def folder_id(drive, name, parent):
    """Like the live lookup, but a missing folder is an error, never created."""
    found = drive.files().list(q=f"name='{name}' and {FOLDER} and '{parent}' in parents", fields="files(id)",
                               supportsAllDrives=True, includeItemsFromAllDrives=True).execute()["files"]
    if not found:
        raise RuntimeError(f"Drive folder {name} not found")
    return found[0]["id"]


def scan(scanner, drive, state, live_db, now):
    """One pass of the live scanner with uploads replaced by a note in state."""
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

        groups, ready = {}, []
        group_sessions = scanner.group_sessions

        def remember(*args):
            groups.update(group_sessions(*args))
            return dict(groups)

        swaps = {
            "get_drive_service": lambda: drive,
            "get_xbotgo_root": lambda d: folder_id(d, "XbotGo", "root"),
            "find_or_create_folder": folder_id,
            "dispatch_concat": ready.append,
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

        con = sqlite3.connect(path)
        try:
            state["waiting"] = [list(r) for r in con.execute("SELECT * FROM scan_state")]
            uploads = con.execute("SELECT group_prefix, uploaded_at, file_count FROM xbotgo_uploads").fetchall()
        finally:
            con.close()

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
    for key, empty in (("waiting", []), ("records", {}), ("runs", 0), ("failed_runs", 0)):
        state.setdefault(key, empty)
    state["runs"] += 1
    problem = ""
    try:
        login = read_json(s3, LOGIN_KEY)
        if not login:
            raise RuntimeError("no shared Google login yet")
        import xbotgo_scanner
        scan(xbotgo_scanner, drive_service(login), state, fetch_repo("xbotgo.db"), now)
        state["last_ok_at"] = now.isoformat(timespec="seconds")
    except Exception as e:  # noqa: BLE001 - a missed scan is retried in 15 min
        problem = f"{type(e).__name__}: {str(e)[:200]}"
        state["failed_runs"] += 1
        state["last_problem"] = {"at": now.isoformat(timespec="seconds"), "what": problem}
        print(f"XBOTGO SCAN MISSED: {problem}")

    cutoff = (now - timedelta(days=KEEP_DAYS)).isoformat()
    state["records"] = {k: r for k, r in state["records"].items()
                        if max(r.get("railway_ready_at", ""), r.get("uploaded_at", "")) >= cutoff}
    for key, rec in state["records"].items():
        print(f"XBOTGO COMPARE {key}: {verdict(rec)} | railway {rec.get('railway_ready_at', '-')} {len(rec.get('clips', []))} clip(s)"
              f" | uploaded {rec.get('uploaded_at', '-')} {rec.get('live_clips', '-')} clip(s)")
    print(f"XBOTGO SUMMARY runs={state['runs']} missed={state['failed_runs']} sessions={len(state['records'])} (test mode, nothing uploaded)")
    s3.put_object(Bucket=os.environ["S3_BUCKET"], Key=STATE_KEY,
                  Body=json.dumps(state, indent=2).encode(), ContentType="application/json")


if __name__ == "__main__":
    main()
