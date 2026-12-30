"""GoPro scanner on Railway.

LIVE only when GOPRO_LIVE=1. Otherwise it runs the test scan (shadow.py),
which can start nothing.

Live, it does what .github/workflows/gopro-scanner.yml did: add finished
videos to upload_queue.json and start gopro-upload.yml on GitHub for each one.
When the GoPro login has expired it starts cookie-refresh.yml, which shares the
new login back through private storage.

Never two uploads of one video: nothing is started for a video that is in
uploaded.db or has an upload run waiting or running, each start is saved to
storage BEFORE it is made, and gopro-upload.yml checks uploaded.db again.

Do not also run the GitHub scanner on a timer.
"""
import base64
import json
import os
import tempfile
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

from railway_scanner import shadow
from railway_scanner.decide import decide

STATE_KEY = shadow.STATE_KEY          # keeps the size tracker built up in test mode
RETRY_AFTER = timedelta(hours=2)      # a started upload gets this long before a retry
MAX_STARTS = 3
RENEW_EVERY = timedelta(minutes=30)
STALE_AFTER = timedelta(hours=3)      # no good scan for this long: fail loudly


def api(path, method="GET", body=None, accept="application/vnd.github+json"):
    req = urllib.request.Request(
        f"https://api.github.com/repos/{os.environ['REPO']}/{path}", method=method,
        data=None if body is None else json.dumps(body).encode(),
        headers={"Authorization": f"Bearer {os.environ['GH_PAT']}", "Accept": accept,
                 "User-Agent": "ffa-gopro-scanner"})
    with urllib.request.urlopen(req, timeout=30) as r:
        return r.read()


def get_json(path):
    return json.loads(api(path))


def repo_file(name):
    return api(f"contents/{name}?ref=main", accept="application/vnd.github.raw+json")


def edit_queue(change, message):
    """Apply change(queue) to upload_queue.json on main, re-reading on a clash."""
    for attempt in range(5):
        meta = get_json("contents/upload_queue.json?ref=main")
        queue = json.loads(base64.b64decode(meta["content"]))
        new = change(list(queue))
        if new == queue:
            return queue
        try:
            api("contents/upload_queue.json", "PUT", {
                "message": message, "sha": meta["sha"], "branch": "main",
                "content": base64.b64encode(json.dumps(new, indent=2).encode()).decode()})
            return new
        except urllib.error.HTTPError as e:
            if e.code not in (409, 422) or attempt == 4:
                raise


def busy(workflow):
    """Titles of runs of a workflow that are waiting or running."""
    runs = get_json(f"actions/workflows/{workflow}/runs?per_page=100")["workflow_runs"]
    return [r.get("display_title") or "" for r in runs if r.get("status") != "completed"]


def dispatch(workflow, inputs):
    api(f"actions/workflows/{workflow}/dispatches", "POST", {"ref": "main", "inputs": inputs})


def start_upload(item):
    mid, name = item["media_id"], item.get("filename", "")
    if name.lower().endswith(".360"):
        dispatch("gopro360-upload.yml", {"media_id": mid, "filename": name,
                                         "captured_at": item.get("captured_at", "")})
    else:
        dispatch("gopro-upload.yml", {"media_id": mid})


def uploading(item):
    """True if an upload of this video is waiting or running."""
    if item.get("filename", "").lower().endswith(".360"):
        return bool(busy("gopro360-upload.yml"))  # its titles name no video
    return any(f" {item['media_id']} " in f" {title} " for title in busy("gopro-upload.yml"))


def start_queued(queue, state, save, now, blocked):
    """Start an upload for every queued video that needs one."""
    for item in queue:
        mid, name = item["media_id"], item.get("filename", "")
        sent = state["sent"].get(mid)
        if sent and (now - datetime.fromisoformat(sent["at"]) < RETRY_AFTER or sent["count"] >= MAX_STARTS):
            continue
        if item.get("fail_count", 0) >= MAX_STARTS or blocked(mid):
            continue
        if uploading(item):
            print(f"GOPRO WAIT: {name} already has an upload waiting or running")
            continue
        state["sent"][mid] = {"at": now.isoformat(timespec="seconds"), "count": (sent or {}).get("count", 0) + 1}
        save()
        try:
            start_upload(item)
        except urllib.error.HTTPError as e:
            if e.code < 500:  # a clear no, so nothing started: next scan tries again
                if sent:
                    state["sent"][mid] = sent
                else:
                    del state["sent"][mid]
                save()
            raise
        print(f"GOPRO SENT: {name} ({mid})")


def renew_login(state, save, now):
    last = state.get("renew_at")
    if last and now - datetime.fromisoformat(last) < RENEW_EVERY:
        return
    if busy("cookie-refresh.yml"):
        return
    state["renew_at"] = now.isoformat(timespec="seconds")
    save()
    dispatch("cookie-refresh.yml", {"run_cookie_refresh": "true"})
    print("GOPRO LOGIN: expired, renewal started")


def scan(u, cookies, state, save, now):
    with tempfile.TemporaryDirectory() as tmp:
        u.DB_PATH = Path(tmp) / "uploaded.db"
        u.DB_PATH.write_bytes(repo_file("uploaded.db"))
        con = u.init_db()
        try:
            queue = json.loads(repo_file("upload_queue.json"))
            items = u.fetch_recent_media(u.make_session(cookies), con=con)
            ready, state["tracker"], notes = decide(
                items, state["tracker"], {q["media_id"] for q in queue},
                lambda i: u.describe_media_filter(con, i), now)
            for kind, name, why in notes:
                print(f"GOPRO {kind.upper()}: {name} - {why}")
            done = {row[0] for row in con.execute("SELECT media_id FROM uploads")}
            new = [{"media_id": i["id"], "filename": i.get("filename", ""),
                    "file_size": int(i.get("file_size", 0) or 0), "captured_at": i.get("captured_at", ""),
                    "queued_at": now.isoformat(), "fail_count": 0} for i in ready]

            def change(current):
                kept = [q for q in current if q["media_id"] not in done]
                have = {q["media_id"] for q in kept}
                return kept + [n for n in new if n["media_id"] not in have]

            queue = edit_queue(change, "chore: update upload_queue.json [skip ci]")
            start_queued(queue, state, save, now, lambda mid: u.recently_failed(con, mid))
        finally:
            con.close()


def check_access():
    """Prove the token can do both writes. Changes nothing that matters."""
    meta = get_json("contents/upload_queue.json?ref=main")
    api("contents/upload_queue.json", "PUT", {
        "message": "chore: check scanner access [skip ci]", "sha": meta["sha"],
        "branch": "main", "content": meta["content"].replace("\n", "")})
    print("GOPRO ACCESS: can write the queue")
    dispatch("cookie-refresh.yml", {"run_cookie_refresh": "true"})
    print("GOPRO ACCESS: can start jobs")


def main():
    if os.environ.get("GOPRO_CHECK_ACCESS") == "1":
        try:
            check_access()
        except Exception as e:  # noqa: BLE001
            print(f"GOPRO ACCESS FAILED: {type(e).__name__}: {str(e)[:200]}")
    if os.environ.get("GOPRO_LIVE") != "1":
        shadow.main()
        return 0

    now = datetime.now(timezone.utc)
    s3 = shadow.storage()
    state = shadow.read_json(s3, STATE_KEY) or {}
    for key, empty in (("tracker", {}), ("sent", {}), ("runs", 0), ("failed_runs", 0)):
        state.setdefault(key, empty)
    state.setdefault("live_since", now.isoformat(timespec="seconds"))
    state["runs"] += 1

    def save():
        s3.put_object(Bucket=os.environ["S3_BUCKET"], Key=STATE_KEY,
                      Body=json.dumps(state, indent=2).encode(), ContentType="application/json")

    problem = ""
    try:
        cookies = shadow.read_json(s3, shadow.COOKIE_KEY)
        if not cookies:
            renew_login(state, save, now)
            problem = "no shared GoPro login yet"
        else:
            import gopro_uploader as u
            scan(u, cookies, state, save, now)
    except Exception as e:  # noqa: BLE001 - a missed scan is retried in 15 min
        status = getattr(getattr(e, "response", None), "status_code", None)
        if status in (401, 403):
            problem = f"GoPro login expired (HTTP {status})"
            try:
                renew_login(state, save, now)
            except Exception as again:  # noqa: BLE001
                problem += f"; renewal not started: {type(again).__name__}: {str(again)[:100]}"
        else:
            problem = f"{type(e).__name__}: {str(e)[:200]}"

    if problem:
        state["failed_runs"] += 1
        state["last_problem"] = {"at": now.isoformat(timespec="seconds"), "what": problem}
        print(f"GOPRO SCAN MISSED: {problem}")
    else:
        state["last_ok_at"] = now.isoformat(timespec="seconds")

    cutoff = (now - timedelta(days=shadow.KEEP_DAYS)).isoformat()
    state["sent"] = {m: s for m, s in state["sent"].items() if s["at"] >= cutoff}
    print(f"GOPRO SUMMARY runs={state['runs']} missed={state['failed_runs']} (LIVE)")
    save()
    stale = now - datetime.fromisoformat(state.get("last_ok_at") or state["live_since"]) > STALE_AFTER
    return 1 if stale else 0


if __name__ == "__main__":
    raise SystemExit(main())
