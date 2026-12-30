"""XbotGo scanner on Railway: right clips, each session started once, test mode starts nothing."""
import json
import subprocess
import urllib.error
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parent.parent
sys.path[:0] = [str(ROOT), str(ROOT / "scripts"), str(ROOT / "tests")]
import xbotgo_scanner as live  # noqa: E402
from railway_scanner import xbotgo as shadow  # noqa: E402
from test_xbotgo_sessions import FIRST, SECOND, WED  # noqa: E402

NOW = datetime.now(timezone.utc)


class Drive:
    """Answers list() only: any other call (create, update, delete) fails."""

    def __init__(self, clips, folders=True):
        self.clips, self.folders, self.queries = clips, folders, []

    def files(self):
        return self

    def list(self, q, **kw):
        self.queries.append(q)
        self.found = (self.clips if "video/mp4" in q else [{"id": "f"}] if self.folders else [])
        return self

    def execute(self):
        return {"files": self.found}


def db(tmp_path, *uploads, clips=()):
    p = tmp_path / "live.db"
    p.unlink(missing_ok=True)
    live.DB_PATH = p
    con = live.init_db()
    con.executemany("INSERT INTO xbotgo_uploads VALUES (?,?,?,?,?)", uploads)
    con.executemany("INSERT INTO uploaded_clips VALUES (?,?)", clips)
    con.commit()
    con.close()
    return p.read_bytes()


def fresh():
    return {"started_at": (NOW - timedelta(hours=1)).isoformat(timespec="seconds"), "waiting": [], "records": {}, "sent": {}}


def age(state):
    state["waiting"] = [[k, n, (NOW - timedelta(minutes=61)).isoformat()] for k, n, _ in state["waiting"]]


@pytest.fixture(autouse=True)
def no_uploads(monkeypatch):
    monkeypatch.setattr(live.urllib.request, "urlopen", lambda *a, **k: pytest.fail("network call"))


def test_double_session_noted_then_matches_the_live_upload(tmp_path):
    state, drive = fresh(), Drive(WED)
    shadow.scan(live, drive, state, db(tmp_path), NOW)
    assert state["records"] == {} and {w[0] for w in state["waiting"]} == {FIRST, SECOND}
    age(state)
    shadow.scan(live, drive, state, db(tmp_path), NOW)
    assert {k: len(r["clips"]) for k, r in state["records"].items()} == {FIRST: 2, SECOND: 3}
    assert {shadow.verdict(r) for r in state["records"].values()} == {"railway only so far"}
    json.dumps(state)  # storable

    done = NOW.isoformat()
    uploaded = db(tmp_path, (FIRST, "f", "Y1", done, 2), (SECOND, "f", "Y2", done, 2),
                  clips=[(c["name"], "k") for c in WED])
    shadow.scan(live, drive, state, uploaded, NOW)
    assert shadow.verdict(state["records"][FIRST]) == "both, same clips"
    assert shadow.verdict(state["records"][SECOND]) == "both, DIFFERENT CLIPS"


def test_first_decision_is_kept_when_more_clips_arrive(tmp_path):
    state = fresh()
    for clips in (WED[2:4], WED[2:4], WED[2:], WED[2:]):
        shadow.scan(live, Drive(clips), state, db(tmp_path), NOW)
        age(state)
    assert len(state["records"][SECOND]["clips"]) == 2


def test_live_scanner_is_left_as_it_was(tmp_path):
    before = {n: getattr(live, n) for n in ("dispatch_concat", "group_sessions", "get_drive_service",
                                            "find_or_create_folder", "get_xbotgo_root")}
    shadow.scan(live, Drive([]), fresh(), db(tmp_path), NOW)
    assert before == {n: getattr(live, n) for n in before}


def test_missing_folder_is_an_error_not_a_new_folder(tmp_path):
    with pytest.raises(RuntimeError, match="not found"):
        shadow.scan(live, Drive([], folders=False), fresh(), db(tmp_path), NOW)


def test_old_uploads_and_redos_are_not_compared(tmp_path):
    state = fresh()
    old = (NOW - timedelta(days=3)).isoformat()
    shadow.scan(live, Drive([]), state, db(tmp_path, ("2026-12-21-18", "f", "Y", old, 1),
                                           (FIRST + "_rerun1", "f", "Y", NOW.isoformat(), 2)), NOW)
    assert state["records"] == {}


def test_problems_are_recorded_and_retried(monkeypatch, capsys):
    saved = {}

    class S3:
        def put_object(self, Key, Body, **kw):
            saved[Key] = json.loads(Body)

    monkeypatch.setenv("S3_BUCKET", "b")
    monkeypatch.setattr(shadow, "storage", S3)
    monkeypatch.setattr(shadow, "read_json", lambda s3, key: None)
    shadow.main()
    assert saved[shadow.STATE_KEY]["failed_runs"] == 1
    assert "no shared Google login" in capsys.readouterr().out


def test_share_job_copies_only_the_lasting_login(tmp_path):
    wf = yaml.safe_load((ROOT / ".github/workflows/share-google-login.yml").read_text())
    job = wf["jobs"]["share"]
    assert job["runs-on"] == "self-hosted" and wf["permissions"] == {}
    script = job["steps"][-1]["run"].split("<<'PY'\n")[1].rsplit("\nPY", 1)[0]
    (tmp_path / "boto3.py").write_text(
        "import json\nclass C:\n def put_object(s,**k): json.dump([k['Key'],json.loads(k['Body'])],open('out.json','w'))\n"
        "def client(*a,**k): return C()\n")
    (tmp_path / "share.py").write_text(script)
    env = {"PATH": "/usr/bin:/bin", "S3_BUCKET": "b", "S3_ENDPOINT_URL": "e", "S3_ACCESS_KEY_ID": "i", "S3_SECRET_ACCESS_KEY": "s",
           "YOUTUBE_TOKEN": json.dumps({"token": "HOURLY", "refresh_token": "LASTING"}),
           "YOUTUBE_CREDENTIALS": json.dumps({"installed": {"client_id": "cid", "client_secret": "cs"}})}
    r = subprocess.run([sys.executable, "share.py"], cwd=tmp_path, env=env, capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    key, login = json.loads((tmp_path / "out.json").read_text())
    assert key == shadow.LOGIN_KEY
    assert set(login) == {"refresh_token", "client_id", "client_secret", "token_uri"}
    assert not any(s in r.stdout for s in ("LASTING", "HOURLY", "cs"))


class Store:
    def __init__(self):
        self.saved = None

    def put_object(self, Key, Body, **kw):
        assert Key == shadow.STATE_KEY
        self.saved = json.loads(Body)


@pytest.fixture
def run(tmp_path, monkeypatch):
    """run(clips, minutes) = one real main() pass, that many minutes on."""
    s3, started = Store(), []
    clock = {"now": NOW}

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return clock["now"]

    monkeypatch.setattr(shadow, "datetime", Clock)
    monkeypatch.setattr(live, "datetime", Clock)
    monkeypatch.setenv("S3_BUCKET", "b")
    monkeypatch.setenv("XBOTGO_LIVE", "1")
    monkeypatch.setattr(shadow, "storage", lambda: s3)
    monkeypatch.setattr(shadow, "read_json", lambda _, key: {"login": 1} if key == shadow.LOGIN_KEY else json.loads(json.dumps(s3.saved)))
    record = {"db": db(tmp_path)}
    monkeypatch.setattr(shadow, "upload_record", lambda: record["db"])

    def start(key):
        assert key in s3.saved["sent"], "must be saved as sent before it starts"
        if run.refuse == key:
            raise run.error
        started.append(key)

    monkeypatch.setattr(live, "dispatch_concat", start)

    def run(clips, minutes=15):
        clock["now"] += timedelta(minutes=minutes)
        monkeypatch.setattr(shadow, "drive_service", lambda login: Drive(clips))
        shadow.main()
        return started

    run.refuse, run.s3, run.record = None, s3, record
    run.error = urllib.error.HTTPError("u", 403, "no", {}, None)
    return run


def test_live_starts_each_session_once(run):
    assert run(WED) == []
    for _ in range(3):
        assert run(WED) == []  # 45 min: not quiet for an hour yet
    assert run(WED) == [FIRST, SECOND]
    for _ in range(7):  # a slow upload, clips still in the Inbox
        assert run(WED) == [FIRST, SECOND]
    assert run([]) == [FIRST, SECOND]


def test_failed_upload_is_tried_again_after_the_hold(run):
    for _ in range(20):
        run(WED[:2])
    assert run.s3.saved["sent"] and run(WED[:2]) [:2] == [FIRST, FIRST]
    assert len(run(WED[:2], 0)) == 2


def test_refused_start_retries_only_that_session(run):
    run.refuse = SECOND
    for _ in range(5):
        run(WED)
    assert run(WED, 0) == [FIRST] and SECOND not in run.s3.saved["sent"]
    run.refuse = None
    assert run(WED) == [FIRST, SECOND]
    assert run(WED) == [FIRST, SECOND]


@pytest.mark.parametrize("error", [TimeoutError("no answer"), urllib.error.HTTPError("u", 502, "bad", {}, None)])
def test_unclear_answer_waits_instead_of_risking_two_uploads(run, error):
    run.refuse, run.error = FIRST, error
    for _ in range(5):
        run(WED[:2])
    run.refuse = None
    for _ in range(7):
        assert run(WED[:2]) == []
    for _ in range(6):
        run(WED[:2])
    assert run(WED[:2]) == [FIRST]


def test_test_mode_starts_nothing(run, monkeypatch):
    monkeypatch.delenv("XBOTGO_LIVE")
    for _ in range(8):
        assert run(WED) == []
    assert run.s3.saved["sent"] == {}


def test_lost_save_stops_the_start(run, monkeypatch):
    for _ in range(4):
        run(WED)
    good, run.s3.put_object = run.s3.put_object, lambda **k: (_ for _ in ()).throw(OSError("storage down"))
    with pytest.raises(OSError):
        run(WED)
    run.s3.put_object = good
    assert run(WED) == [FIRST, SECOND]


def test_only_one_scanner_is_on_a_timer_and_both_scans_always_run():
    wf = yaml.safe_load((ROOT / ".github/workflows/xbotgo-scanner.yml").read_text())
    assert list(wf[True]) == ["workflow_dispatch"]
    cmd = (ROOT / "railway_scanner/Dockerfile").read_text().splitlines()[-1]
    assert "python -m railway_scanner.live; g=$?; python -m railway_scanner.xbotgo" in cmd
