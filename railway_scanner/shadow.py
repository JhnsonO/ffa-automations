"""GoPro scanner on Railway, TEST MODE.

Looks at GoPro Cloud every 15 minutes, works out which videos it would send
for upload, and records that next to what the live GitHub scanner did.

It cannot start an upload: it has no GitHub token and contains no dispatch
code. It reads the public upload state, reads the shared GoPro login from
private storage, and writes only scanner-shadow/state.json there.
"""
import json
import os
import sys
import tempfile
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

os.environ.setdefault("LOOKBACK_DAYS", "2")
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from railway_scanner.decide import compare, decide, verdict  # noqa: E402

RAW = "https://raw.githubusercontent.com/JhnsonO/ffa-automations/main/"
COOKIE_KEY = "secrets/gopro_cookies.json"
STATE_KEY = "scanner-shadow/state.json"
KEEP_DAYS = 21


def storage():
    import boto3
    from botocore.config import Config
    return boto3.client(
        "s3",
        endpoint_url=os.environ["S3_ENDPOINT_URL"],
        aws_access_key_id=os.environ["S3_ACCESS_KEY_ID"],
        aws_secret_access_key=os.environ["S3_SECRET_ACCESS_KEY"],
        region_name="auto",
        config=Config(signature_version="s3v4"),
    )


def read_json(s3, key):
    from botocore.exceptions import ClientError
    try:
        return json.loads(s3.get_object(Bucket=os.environ["S3_BUCKET"], Key=key)["Body"].read())
    except ClientError as e:
        if e.response["Error"]["Code"] in ("NoSuchKey", "404"):
            return None
        raise


def fetch_repo(name):
    with urllib.request.urlopen(RAW + name, timeout=30) as r:
        return r.read()


def scan(u, cookies, state, now):
    """One read-only pass. Raises on failure; returns the decision notes."""
    live_queue = json.loads(fetch_repo("upload_queue.json"))
    with tempfile.TemporaryDirectory() as tmp:
        u.DB_PATH = Path(tmp) / "uploaded.db"
        u.DB_PATH.write_bytes(fetch_repo("uploaded.db"))
        con = u.init_db()
        try:
            session = u.make_session(cookies)
            items = u.fetch_recent_media(session, con=con)
            uploaded = {m: (f, t) for m, f, t in con.execute("SELECT media_id, filename, uploaded_at FROM uploads")}
            records = state["records"]
            # Files this scanner already called ready count as queued by it.
            mine = {m for m, r in records.items() if r.get("railway_ready_at")}
            ready, state["tracker"], notes = decide(
                items, state["tracker"], mine, lambda i: u.describe_media_filter(con, i), now)
        finally:
            con.close()
    compare(records, ready, live_queue, uploaded, now, state["started_at"])
    return notes


def main():
    now = datetime.now(timezone.utc)
    s3 = storage()
    state = read_json(s3, STATE_KEY) or {"started_at": now.isoformat(timespec="seconds")}
    for key, empty in (("tracker", {}), ("records", {}), ("runs", 0), ("failed_runs", 0)):
        state.setdefault(key, empty)
    state["runs"] += 1

    cookies = read_json(s3, COOKIE_KEY)
    if not cookies:
        problem = "no shared GoPro login yet"
    else:
        problem = ""
        try:
            import gopro_uploader as u
            for kind, name, why in scan(u, cookies, state, now):
                print(f"TEST {kind.upper()}: {name} - {why}")
        except Exception as e:  # noqa: BLE001 - a missed scan is retried in 15 min
            status = getattr(getattr(e, "response", None), "status_code", None)
            problem = f"GoPro login expired (HTTP {status})" if status in (401, 403) else f"{type(e).__name__}: {str(e)[:200]}"

    if problem:
        state["failed_runs"] += 1
        state["last_problem"] = {"at": now.isoformat(timespec="seconds"), "what": problem}
        print(f"SCAN MISSED: {problem}")
    else:
        state["last_ok_at"] = now.isoformat(timespec="seconds")

    cutoff = (now - timedelta(days=KEEP_DAYS)).isoformat()
    state["records"] = {
        m: r for m, r in state["records"].items()
        if max(r.get("railway_ready_at", ""), r.get("live_queued_at", ""), r.get("uploaded_at", "")) >= cutoff
    }
    for rec in state["records"].values():
        print(f"COMPARE {rec['filename']}: {verdict(rec)} | railway {rec.get('railway_ready_at', '-')} | live {rec.get('live_queued_at', '-')} | uploaded {rec.get('uploaded_at', '-')}")
    print(f"SUMMARY runs={state['runs']} missed={state['failed_runs']} files={len(state['records'])} (test mode, nothing uploaded)")
    s3.put_object(Bucket=os.environ["S3_BUCKET"], Key=STATE_KEY,
                  Body=json.dumps(state, indent=2).encode(), ContentType="application/json")


if __name__ == "__main__":
    main()
