"""Railway live GoPro scanner: queues and starts each video once."""
import base64
import io
import json
import sqlite3
import sys
import urllib.error
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
import requests
import yaml

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import gopro_uploader as u  # noqa: E402
from railway_scanner import live, shadow  # noqa: E402

GB = 1024 ** 3


class Hub:
    """Stands in for GitHub."""
    def __init__(self, db):
        self.db, self.queue, self.started, self.busy, self.refuse, self.clash = db, [], [], {}, None, 0

    def __call__(self, path, method="GET", body=None, accept=""):
        if path.startswith("contents/uploaded.db"):
            return self.db
        if path.startswith("contents/upload_queue.json"):
            if method == "PUT":
                if self.clash:
                    self.clash -= 1
                    raise urllib.error.HTTPError(path, 409, "Conflict", {}, io.BytesIO())
                self.queue = json.loads(base64.b64decode(body["content"]))
                return b"{}"
            if "raw" in accept:
                return json.dumps(self.queue).encode()
            return json.dumps({"sha": "s", "content": base64.b64encode(json.dumps(self.queue).encode()).decode()}).encode()
        workflow = path.split("/")[2]
        if method == "POST":
            if self.refuse:
                raise urllib.error.HTTPError(path, self.refuse, "no", {}, io.BytesIO())
            self.started.append((workflow, body["inputs"]))
            return b""
        return json.dumps({"workflow_runs": [{"display_title": t, "status": "queued"}
                                             for t in self.busy.get(workflow, [])]}).encode()


class Store:
    def __init__(self):
        self.files = {shadow.COOKIE_KEY: b'{"gp_access_token":"SECRETVALUE"}'}

    def put_object(self, Key, Body, **_):
        self.files[Key] = Body


def media(mid, size=20 * GB, name=None):
    old = (datetime.now(timezone.utc) - timedelta(hours=2)).strftime("%Y-%m-%dT%H:%M:%SZ")
    return {"id": mid, "filename": name or f"{mid}.MP4", "file_size": size, "created_at": old,
            "updated_at": old, "captured_at": old}


@pytest.fixture
def world(monkeypatch, tmp_path):
    for k, v in {"GOPRO_LIVE": "1", "GH_PAT": "x", "REPO": "a/b", "S3_BUCKET": "b"}.items():
        monkeypatch.setenv(k, v)
    monkeypatch.delenv("GOPRO_CHECK_ACCESS", raising=False)
    monkeypatch.setattr(u, "DB_PATH", tmp_path / "x.db")
    u.init_db().close()
    hub, store, found = Hub(u.DB_PATH.read_bytes()), Store(), []
    monkeypatch.setattr(live, "api", hub)
    monkeypatch.setattr(shadow, "storage", lambda: store)
    monkeypatch.setattr(shadow, "read_json", lambda s, k: json.loads(s.files[k]) if k in s.files else None)
    monkeypatch.setattr(u, "fetch_recent_media", lambda session, con=None: found)
    state = lambda: json.loads(store.files[live.STATE_KEY])  # noqa: E731
    return hub, store, found, state


def age(store, hours):
    st = json.loads(store.files[live.STATE_KEY])
    for rec in st["sent"].values():
        rec["at"] = (datetime.now(timezone.utc) - timedelta(hours=hours)).isoformat()
    store.files[live.STATE_KEY] = json.dumps(st).encode()


def test_new_video_is_queued_and_started_once(world):
    hub, _, found, _ = world
    found.append(media("a"))
    assert live.main() == 0
    assert live.main() == 0
    assert [q["media_id"] for q in hub.queue] == ["a"]
    assert hub.started == [("gopro-upload.yml", {"media_id": "a"})]


def test_360_goes_to_its_own_job(world):
    hub, _, found, _ = world
    found.append(media("a", name="GS01.360"))
    live.main()
    assert hub.started[0][0] == "gopro360-upload.yml" and hub.started[0][1]["filename"] == "GS01.360"


def test_uploaded_video_leaves_the_queue_and_is_never_restarted(world, monkeypatch, tmp_path):
    hub, store, found, _ = world
    found.append(media("a"))
    live.main()
    db = tmp_path / "done.db"
    monkeypatch.setattr(u, "DB_PATH", db)
    con = u.init_db()
    u.mark_uploaded(con, "a", "a.MP4", "", "yt")
    con.close()
    hub.db = db.read_bytes()
    age(store, 5)
    live.main()
    assert hub.queue == [] and len(hub.started) == 1


def test_no_start_while_an_upload_is_waiting(world):
    hub, _, found, _ = world
    hub.busy["gopro-upload.yml"] = ["Upload a on github"]
    found.append(media("a"))
    live.main()
    assert hub.started == [] and len(hub.queue) == 1


def test_unfinished_upload_is_retried_but_only_three_times(world):
    hub, store, found, _ = world
    found.append(media("a"))
    live.main()
    for _ in range(5):
        age(store, 3)
        live.main()
    assert len(hub.started) == live.MAX_STARTS


def test_refused_start_is_tried_again_but_unclear_one_is_held(world):
    hub, _, found, state = world
    found.append(media("a"))
    hub.refuse = 403
    live.main()
    assert state()["sent"] == {}
    hub.refuse = None
    live.main()
    assert len(hub.started) == 1
    found.append(media("b"))
    hub.refuse = 502
    live.main()
    hub.refuse = None
    live.main()
    assert len(hub.started) == 1 and "b" in state()["sent"]


def test_queue_clash_is_retried(world):
    hub, _, found, _ = world
    hub.clash = 2
    found.append(media("a"))
    live.main()
    assert len(hub.queue) == 1 and len(hub.started) == 1


def test_expired_login_starts_one_renewal(world, monkeypatch, capsys):
    hub, store, _, state = world

    def expired(*a, **k):
        r = requests.Response()
        r.status_code = 401
        raise requests.exceptions.HTTPError("401", response=r)
    monkeypatch.setattr(u, "fetch_recent_media", expired)
    live.main()
    live.main()
    assert [w for w, _ in hub.started] == ["cookie-refresh.yml"]
    st = state()
    st["live_since"] = (datetime.now(timezone.utc) - timedelta(hours=4)).isoformat()
    store.files[live.STATE_KEY] = json.dumps(st).encode()
    assert live.main() == 1  # no good scan for hours: shows as a failed run
    assert "SECRETVALUE" not in capsys.readouterr().out


def test_not_live_means_test_scan_only(world, monkeypatch):
    hub, _, _, _ = world
    monkeypatch.delenv("GOPRO_LIVE")
    ran = []
    monkeypatch.setattr(shadow, "main", lambda: ran.append(1))
    assert live.main() == 0 and ran == [1] and hub.started == []


def test_github_side_cannot_start_a_second_scanner():
    wf = yaml.safe_load((ROOT / ".github/workflows/gopro-scanner.yml").read_text())
    assert list(wf[True]) == ["workflow_dispatch"]
    assert "workflows/gopro-scanner.yml" not in (ROOT / ".github/workflows/cookie-refresh.yml").read_text()
