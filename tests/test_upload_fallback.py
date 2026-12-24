"""Automatic Vultr fallback: moves only uploads GitHub never started."""
import base64
import io
import json
import sqlite3
import sys
import urllib.error
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
import gopro_uploader as u  # noqa: E402
from upload_fallback import watch as w  # noqa: E402

NOW = datetime(2026, 12, 24, 15, 0, tzinfo=timezone.utc)
IDLE, BUSY = [{"runner_name": ""}], [{"runner_name": "GitHub Actions 1"}]


def run(id, title, mins, status="queued", conclusion=None):
    return {"id": id, "display_title": title, "status": status, "conclusion": conclusion,
            "created_at": (NOW - timedelta(minutes=mins)).strftime("%Y-%m-%dT%H:%M:%SZ")}


def acts(runs, jobs=IDLE):
    return [(a, r["id"], v) for a, r, v in w.plan(runs, lambda r: jobs, NOW)]


@pytest.mark.parametrize("runs,jobs,want", [
    ([run(1, "Upload abc on github", 20)], IDLE, [("move", 1, "abc")]),
    ([run(1, "Upload abc on github", 10)], IDLE, []),                                 # still early
    ([run(1, "Upload abc on github", 20)], BUSY, []),                                 # started meanwhile
    ([run(1, "Upload abc on github", 20, "in_progress")], BUSY, []),
    ([run(1, "Upload abc on github", 20, "pending")], IDLE, []),                      # waiting for its twin
    ([run(1, "Upload abc on github", 5, "completed", "failure")], IDLE, [("move", 1, "abc")]),  # refused
    ([run(1, "Upload abc on github", 5, "completed", "failure")], BUSY, []),          # real failure
    ([run(1, "Upload abc on github", 5, "completed", "failure")], [], []),            # broken workflow file
    ([run(1, "Upload abc on github", 5, "completed", "success")], IDLE, []),
    ([run(1, "Upload abc on github", 5, "completed", "cancelled")], IDLE, []),        # person cancelled it
    ([run(1, "Upload latest on github", 60)], IDLE, []),
    ([run(1, "Upload GX010001.MP4 on github", 60)], IDLE, []),                        # started by hand
    ([run(1, "Upload GoPro Session to YouTube", 60)], IDLE, []),                      # runs from before this change
    ([run(1, "Upload abc on github", 2000)], IDLE, []),
    # already moved: finish the cancel, never request a second Vultr run
    ([run(1, "Upload abc on github", 30), run(2, "Upload abc on vultr", 10, "pending")], IDLE, [("cancel", 1, "abc")]),
    ([run(1, "Upload abc on github", 30, "completed", "failure"), run(2, "Upload abc on vultr", 10)], IDLE, []),
    ([run(1, "Upload abc on github", 30, "completed", "failure"), run(2, "Upload abc on github", 5)], IDLE, []),
    ([run(2, "Upload abc on vultr", 185)], IDLE, [("late", 2, "abc")]),
    ([run(2, "Upload abc on vultr", 200)], IDLE, []),                                 # warn once, not every 10 minutes
])
def test_plan(runs, jobs, want):
    assert acts(runs, jobs) == want


def test_moves_before_cancelling(monkeypatch):
    calls = []

    def fake(path, method="GET", body=None):
        calls.append((method, path, body))
        if "workflows/gopro-upload.yml/runs" in path:
            r = run(7, "Upload abc on github", 0)
            r["created_at"] = (datetime.now(timezone.utc) - timedelta(minutes=30)).isoformat()
            return {"workflow_runs": [r]}
        return {"jobs": IDLE}
    monkeypatch.setattr(w, "call", fake)
    w.main()
    posts = [(p, b) for m, p, b in calls if m == "POST"]
    assert posts == [("/workflows/gopro-upload.yml/dispatches",
                      {"ref": "main", "inputs": {"media_id": "abc", "runner": "vultr"}}),
                     ("/runs/7/cancel", None)]


def test_refusal_is_retried_logged_and_not_a_crash(monkeypatch, capsys):
    monkeypatch.setenv("GH_TOKEN", "SECRETVALUE")
    monkeypatch.setattr(w.time, "sleep", lambda s: None)

    def refuse(code):
        def f(req, timeout):
            raise urllib.error.HTTPError(req.full_url, code, "no", {"x-ratelimit-remaining": "0"}, io.BytesIO(b"rate limit"))
        return f
    monkeypatch.setattr(w.urllib.request, "urlopen", refuse(403))
    w.main()
    out = capsys.readouterr().out
    assert out.count("rate limit") == 3 and "CHECK MISSED" in out and "SECRETVALUE" not in out
    monkeypatch.setattr(w.urllib.request, "urlopen", refuse(401))
    with pytest.raises(SystemExit):
        w.main()


def test_workflow_matches_watcher():
    wf = yaml.safe_load((ROOT / ".github/workflows/gopro-upload.yml").read_text())
    assert w.parse({"display_title": "Transfer test abc on vultr"}) is None
    title = wf["run-name"].replace("${{ inputs.transfer_test && 'Transfer test' || 'Upload' }}", "Upload").replace("${{ inputs.media_id || inputs.gopro_filename || 'latest' }}", "abc") \
        .replace("${{ inputs.runner || 'github' }}", "vultr")
    assert w.parse({"display_title": title}) == ("abc", "vultr")
    inputs = wf[True]["workflow_dispatch"]["inputs"]
    assert inputs["runner"]["default"] == "github"
    assert wf["concurrency"]["cancel-in-progress"] is False
    step = next(s for s in wf["jobs"]["upload"]["steps"] if s["name"] == "Run uploader")
    assert "inputs.transfer_test != true" in step["if"]


def test_vultr_starts_clean_and_needs_history():
    steps = yaml.safe_load((ROOT / ".github/workflows/gopro-upload.yml").read_text())["jobs"]["upload"]["steps"]
    names = [s["name"] for s in steps]
    assert names[0] == "Prepare Vultr disk" and "-delete" in steps[0]["run"]
    guard = names.index("Require upload history (Vultr)")
    assert names.index("Load latest DB and queue from main") < guard < names.index("Run uploader")
    assert all(steps[i]["if"] == "inputs.runner == 'vultr'" for i in (0, guard))


def db_commit_script():
    steps = yaml.safe_load((ROOT / ".github/workflows/gopro-upload.yml").read_text())["jobs"]["upload"]["steps"]
    text = next(s["run"] for s in steps if s["name"] == "Commit updated DB to main")
    return text.split("<<'PY'\n", 1)[1].rsplit("\nPY", 1)[0]


@pytest.mark.parametrize("refused", [set(), {"pat"}])
def test_upload_record_survives_a_refused_token(tmp_path, monkeypatch, refused):
    def make(path, ids):
        con = sqlite3.connect(path)
        con.execute("CREATE TABLE uploads (media_id TEXT PRIMARY KEY, youtube_id TEXT)")
        con.execute("CREATE TABLE failed_uploads (media_id TEXT PRIMARY KEY, reason TEXT)")
        con.executemany("INSERT INTO uploads VALUES (?, 'yt')", [(i,) for i in ids])
        con.commit()
        con.close()
    make(tmp_path / "main.db", ["old", "other"])
    make(tmp_path / "uploaded.db", ["old", "new"])
    saved = {}

    def fake(req):
        token = req.get_header("Authorization").split()[1]
        if token in refused:
            raise urllib.error.HTTPError(req.full_url, 403, "no", {}, io.BytesIO(b"rate limit"))
        if req.get_method() == "PUT":
            saved.update(json.loads(req.data), by=token)
            return io.BytesIO(b'{"commit": {"sha": "abc"}}')
        body = base64.b64encode((tmp_path / "main.db").read_bytes()).decode()
        return io.BytesIO(json.dumps({"sha": "s1", "content": body}).encode())
    monkeypatch.setattr("urllib.request.urlopen", fake)
    monkeypatch.chdir(tmp_path)
    for k, v in {"GH_PAT": "pat", "JOB_TOKEN": "job", "REPO": "o/r"}.items():
        monkeypatch.setenv(k, v)
    with pytest.raises(SystemExit) as done:
        exec(compile(db_commit_script(), "commit", "exec"), {"__name__": "x"})
    assert not done.value.code
    assert saved["by"] == ("job" if refused else "pat") and saved["sha"] == "s1"
    (tmp_path / "result.db").write_bytes(base64.b64decode(saved["content"]))
    con = sqlite3.connect(tmp_path / "result.db")
    assert {r[0] for r in con.execute("SELECT media_id FROM uploads")} == {"old", "other", "new"}


def test_space_check(monkeypatch):
    monkeypatch.setattr(u.shutil, "disk_usage", lambda p: SimpleNamespace(free=30e9))
    monkeypatch.delenv("GOPRO_MIN_FREE_GB", raising=False)
    u.require_space(99e9)  # GitHub: unchanged
    monkeypatch.setenv("GOPRO_MIN_FREE_GB", "3")
    u.require_space(25e9)
    with pytest.raises(RuntimeError, match="Not enough disk"):
        u.require_space(28e9)
