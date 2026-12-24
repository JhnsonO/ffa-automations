"""Move a GoPro upload to the Vultr machine when GitHub never starts it.

Runs on Railway every 10 minutes. It acts only on uploads that no GitHub
machine ever picked up: queued too long, or refused before starting (for
example, no free minutes left). An upload that started and then failed is
left to the normal retry, because its video may already be on YouTube.

No double uploads: gopro-upload.yml allows one run per video at a time. The
Vultr run is requested first and waits behind the stuck run, which is then
cancelled. The Vultr run also skips any video already in uploaded.db.
"""
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone

API = "https://api.github.com/repos/JhnsonO/ffa-automations/actions"
STUCK_AFTER = timedelta(minutes=15)
LOOK_BACK = timedelta(hours=24)
VULTR_LATE = timedelta(hours=3)
TICK = timedelta(minutes=12)
TITLE = re.compile(r"^Upload (\S+) on (github|vultr)$")


def when(value):
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def parse(run):
    """(video, machine) from the run title, or None for runs to leave alone.

    Filename runs are started by hand and skip the already-uploaded check, so
    moving one could upload it twice. Only media IDs are moved.
    """
    m = TITLE.match(run.get("display_title") or "")
    if not m or m.group(1) == "latest" or "." in m.group(1):
        return None
    return m.group(1), m.group(2)


def never_started(jobs):
    return all(not j.get("runner_name") for j in jobs)


def plan(runs, jobs_of, now):
    """Return [(action, run, video)]: 'move', 'cancel' or 'late'.

    jobs_of(run) fetches a run's jobs and is only called when needed.
    """
    actions = []
    recent = [(r, *parse(r)) for r in runs if parse(r) and now - when(r["created_at"]) <= LOOK_BACK]
    for run, video, machine in recent:
        age = now - when(run["created_at"])
        if machine == "vultr":
            if run["status"] == "queued" and VULTR_LATE <= age < VULTR_LATE + TICK:
                actions.append(("late", run, video))
            continue
        newer = [r for r, v, _ in recent if v == video and when(r["created_at"]) > when(run["created_at"])]
        on_vultr = any(parse(r)[1] == "vultr" for r in newer)
        if run["status"] == "queued" and age >= STUCK_AFTER:
            if never_started(jobs_of(run)):
                actions.append(("cancel" if on_vultr else "move", run, video))
        elif run["status"] == "completed" and run["conclusion"] == "failure" and not newer:
            jobs = jobs_of(run)
            if jobs and never_started(jobs):
                actions.append(("move", run, video))
    return actions


def call(path, method="GET", body=None):
    """GitHub request. Logs GitHub's reason on refusal and retries briefly."""
    for attempt in range(3):
        req = urllib.request.Request(
            API + path, method=method,
            data=json.dumps(body).encode() if body is not None else None,
            headers={"Authorization": "Bearer " + os.environ["GH_TOKEN"],
                     "Accept": "application/vnd.github+json", "User-Agent": "ffa-upload-fallback"})
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                raw = r.read()
                return json.loads(raw) if raw else {}
        except urllib.error.HTTPError as e:
            reason = e.read().decode(errors="replace")[:300]
            print(f"GitHub said {e.code} to {method} {path}: {reason} | "
                  f"remaining={e.headers.get('x-ratelimit-remaining')} retry-after={e.headers.get('retry-after')}")
            if e.code not in (403, 429, 500, 502, 503) or attempt == 2:
                raise
        time.sleep(20 * (attempt + 1))


def main():
    now = datetime.now(timezone.utc)
    jobs_of = lambda run: call(f"/runs/{run['id']}/jobs").get("jobs", [])  # noqa: E731
    try:
        runs = call("/workflows/gopro-upload.yml/runs?per_page=100")["workflow_runs"]
    except urllib.error.HTTPError as e:
        if e.code == 401:
            sys.exit("GitHub token no longer works")
        print("CHECK MISSED: will try again in 10 minutes")
        return
    late = False
    actions = plan(runs, jobs_of, now)
    for action, run, video in actions:
        if action == "late":
            late = True
            print(f"LATE: Vultr has not started {video} after 3 hours")
            continue
        if action == "move":
            call("/workflows/gopro-upload.yml/dispatches", "POST",
                 {"ref": "main", "inputs": {"media_id": video, "runner": "vultr"}})
            print(f"MOVED: {video} to Vultr, GitHub never started run {run['id']}")
        if run["status"] == "queued" and never_started(jobs_of(run)):
            call(f"/runs/{run['id']}/cancel", "POST")
            print(f"CANCELLED: stuck GitHub run {run['id']}")
    print(f"SUMMARY checked={len(runs)} acted={len(actions)}")
    if late:
        sys.exit("An upload is stuck on Vultr too")


if __name__ == "__main__":
    main()
