"""Railway test scanner: same decisions as the live workflow, and no way to upload."""
import json
import os
import random
import re
import subprocess
import sys
import textwrap
from datetime import datetime, timedelta, timezone
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from railway_scanner.decide import compare, decide, verdict  # noqa: E402

NOW = datetime(2026, 12, 24, 12, 0, tzinfo=timezone.utc)
GB = 1024 ** 3


def item(mid, size, **kw):
    return {"id": mid, "filename": f"{mid}.MP4", "file_size": int(size), "captured_at": "2026-12-24T09:00:00Z", **kw}


def live_script():
    wf = yaml.safe_load((ROOT / ".github/workflows/gopro-scanner.yml").read_text())
    run = next(s["run"] for s in wf["jobs"]["scan"]["steps"] if s.get("id") == "scan")
    return re.search(r"<<'PY'\n(.*)\nPY", run, re.S).group(1)


STUB = textwrap.dedent('''
    import json
    CASE = json.load(open("case.json"))
    class Con:
        def close(self): pass
    def init_db(): return Con()
    def get_authenticated_gopro_session(): return None
    def fetch_recent_media(s, con=None): return CASE["items"]
    def describe_media_filter(con, i): return CASE["reasons"].get(i["id"], []), i["filename"]
''')


def test_same_decisions_as_live_workflow(tmp_path):
    rng = random.Random(7)
    script = live_script()
    (tmp_path / "gopro_uploader.py").write_text(STUB)
    (tmp_path / "live.py").write_text(script)
    real_now = datetime.now(timezone.utc)
    kinds = {"ready": 0, "wait": 0, "skip": 0, "queued": 0}
    for n in range(40):
        items, reasons, tracker, queue = [], {}, {}, []
        for k in range(8):
            mid = f"m{n}_{k}"
            size = rng.choice([0.5 * GB, GB, 5 * GB, 9 * GB, 15 * GB - 1, 15 * GB, 22 * GB])
            items.append(item(mid, size))
            roll = rng.random()
            if roll < .15:
                reasons[mid] = ["already uploaded"]
            elif roll < .3:
                queue.append({"media_id": mid})
            if rng.random() < .6:
                tracker[mid] = {"filename": mid, "captured_at": "", "file_size": rng.choice([int(size), 123]),
                                "first_seen": (real_now - timedelta(minutes=rng.choice([5, 50, 70, 300]))).isoformat()}
        tracker["gone"] = {"filename": "x", "captured_at": "", "file_size": 1, "first_seen": real_now.isoformat()}
        (tmp_path / "case.json").write_text(json.dumps({"items": items, "reasons": reasons}))
        (tmp_path / "size_check.json").write_text(json.dumps(tracker))
        (tmp_path / "upload_queue.json").write_text(json.dumps(queue))
        out = tmp_path / "out"
        out.write_text("")
        subprocess.run([sys.executable, "live.py"], cwd=tmp_path, check=True, capture_output=True,
                       env={**os.environ, "GITHUB_OUTPUT": str(out), "PYTHONPATH": str(tmp_path)})
        live_new = [q["media_id"] for q in json.loads((tmp_path / "upload_queue.json").read_text())][len(queue):]
        live_tracker = json.loads((tmp_path / "size_check.json").read_text())

        ready, mine, notes = decide(items, tracker, {q["media_id"] for q in queue},
                                    lambda i: (reasons.get(i["id"], []), ""), real_now)
        assert [i["id"] for i in ready] == live_new
        assert {m: t["file_size"] for m, t in mine.items()} == {m: t["file_size"] for m, t in live_tracker.items()}
        for kind, *_ in notes:
            kinds[kind] += 1
    assert all(kinds.values()), kinds


def test_compare_keeps_first_times_and_verdicts():
    recs = compare({}, [item("a", 20 * GB)], [{"media_id": "b", "queued_at": "T1"}], {}, NOW)
    recs = compare(recs, [item("a", 20 * GB)], [{"media_id": "a", "queued_at": "T2"}], {"b": "T3", "old": "T0"}, NOW + timedelta(hours=1))
    assert recs["a"]["railway_ready_at"] == NOW.isoformat(timespec="seconds")
    assert verdict(recs["a"]) == "both"
    assert verdict(recs["b"]) == "live only so far"
    assert "old" not in recs


def test_cannot_start_an_upload():
    code = "".join(p.read_text() for p in (ROOT / "railway_scanner").glob("*.py"))
    for banned in ("dispatches", "GH_PAT", "GH_TOKEN", "api.github.com", "upload_to_youtube", "playwright"):
        assert banned not in code


def test_full_run_and_expired_login(monkeypatch, capsys):
    import boto3
    import requests
    from moto import mock_aws

    import gopro_uploader as u
    from railway_scanner import shadow
    for k, v in {"S3_ENDPOINT_URL": "", "S3_ACCESS_KEY_ID": "x", "S3_SECRET_ACCESS_KEY": "x", "S3_BUCKET": "test-bucket"}.items():
        monkeypatch.setenv(k, v)
    real = (ROOT / "uploaded.db").read_bytes()
    monkeypatch.setattr(shadow, "fetch_repo", lambda n: b"[]" if n.endswith("json") else real)
    with mock_aws():
        s3 = boto3.client("s3", region_name="us-east-1", aws_access_key_id="x", aws_secret_access_key="x")
        s3.create_bucket(Bucket="test-bucket")
        monkeypatch.setattr(shadow, "storage", lambda: s3)
        load = lambda: json.loads(s3.get_object(Bucket="test-bucket", Key=shadow.STATE_KEY)["Body"].read())  # noqa: E731

        shadow.main()
        assert load()["last_problem"]["what"] == "no shared GoPro login yet"

        s3.put_object(Bucket="test-bucket", Key=shadow.COOKIE_KEY, Body=b'{"gp_access_token":"SECRETVALUE"}')
        old = (datetime.now(timezone.utc) - timedelta(hours=2)).strftime("%Y-%m-%dT%H:%M:%SZ")
        media = [item("new1", 20 * GB, created_at=old, updated_at=old)]
        monkeypatch.setattr(u, "gopro_get", lambda *a, **k: {"_embedded": {"media": media}, "_pages": {"total_pages": 1}})
        shadow.main()
        shadow.main()
        st = load()
        assert list(st["records"]) == ["new1"] and st["failed_runs"] == 1 and st["runs"] == 3

        def expired(*a, **k):
            r = requests.Response()
            r.status_code = 401
            raise requests.exceptions.HTTPError("401", response=r)
        monkeypatch.setattr(u, "gopro_get", expired)
        shadow.main()
        assert load()["last_problem"]["what"] == "GoPro login expired (HTTP 401)"
        assert "SECRETVALUE" not in capsys.readouterr().out
