"""Automatic Vultr fallback: moves only uploads GitHub never started."""
import io
import json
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
            r = run(7, "Upload GX010001.MP4 on github", 0)
            r["created_at"] = (datetime.now(timezone.utc) - timedelta(minutes=30)).isoformat()
            return {"workflow_runs": [r]}
        return {"jobs": IDLE}
    monkeypatch.setattr(w, "call", fake)
    w.main()
    posts = [(p, b) for m, p, b in calls if m == "POST"]
    assert posts == [("/workflows/gopro-upload.yml/dispatches",
                      {"ref": "main", "inputs": {"gopro_filename": "GX010001.MP4", "runner": "vultr"}}),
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
    title = wf["run-name"].replace("${{ inputs.media_id || inputs.gopro_filename || 'latest' }}", "abc") \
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


def test_space_check(monkeypatch):
    monkeypatch.setattr(u.shutil, "disk_usage", lambda p: SimpleNamespace(free=30e9))
    monkeypatch.delenv("GOPRO_MIN_FREE_GB", raising=False)
    u.require_space(99e9)  # GitHub: unchanged
    monkeypatch.setenv("GOPRO_MIN_FREE_GB", "3")
    u.require_space(25e9)
    with pytest.raises(RuntimeError, match="Not enough disk"):
        u.require_space(28e9)
