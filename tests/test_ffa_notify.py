"""Telling FFA Media about an upload: which key, which address, and never breaking one."""

import json
import re
import sys
import urllib.error
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import ffa_notify as n  # noqa: E402


@pytest.fixture
def net(monkeypatch):
    for k in ("FFA_MEDIA_URL", "FFA_INGEST_KEY", "RUNNER_API_KEY"):
        monkeypatch.delenv(k, raising=False)
    calls = []

    class Answer:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def read(self):
            return b"{}"

    def urlopen(req, timeout):
        calls.append(req)
        if net.error:
            raise net.error
        return Answer()

    net = type("Net", (), {"calls": calls, "error": None})()
    monkeypatch.setattr(n.urllib.request, "urlopen", urlopen)
    return net


def test_runner_key_and_the_live_app_by_default(net, monkeypatch):
    monkeypatch.setenv("RUNNER_API_KEY", "r")
    assert n.notify_uploaded("abc12345678", "Title") is True
    req = net.calls[0]
    assert req.full_url == "https://app.officialffa.co.uk/api/youtube/uploaded"
    assert req.get_header("X-runner-key") == "r" and not req.has_header("X-ffa-ingest-key")
    assert json.loads(req.data) == {
        "youtube_id": "abc12345678", "title": "Title", "privacy": "unlisted"}


def test_ingest_key_wins_when_set(net, monkeypatch):
    monkeypatch.setenv("RUNNER_API_KEY", "r")
    monkeypatch.setenv("FFA_INGEST_KEY", "i")
    monkeypatch.setenv("FFA_MEDIA_URL", "https://other.example/")
    assert n.notify_uploaded("abc12345678")
    req = net.calls[0]
    assert req.full_url == "https://other.example/api/youtube/uploaded"
    assert req.get_header("X-ffa-ingest-key") == "i" and not req.has_header("X-runner-key")


def test_an_empty_secret_is_no_key(net, monkeypatch):
    # GitHub hands an unset secret over as an empty string
    monkeypatch.setenv("FFA_INGEST_KEY", "")
    assert n.notify_uploaded("abc12345678") is False
    monkeypatch.setenv("RUNNER_API_KEY", "r\n")
    assert n.notify_uploaded("abc12345678") is True
    assert net.calls[0].get_header("X-runner-key") == "r"


@pytest.mark.parametrize("error,tries", [
    (urllib.error.HTTPError("u", 403, "no", {}, None), 1),
    (urllib.error.HTTPError("u", 502, "no", {}, None), 3),
    (OSError("no network"), 3),
])
def test_trouble_never_reaches_the_uploader(net, monkeypatch, error, tries):
    monkeypatch.setenv("RUNNER_API_KEY", "r")
    net.error = error
    assert n.notify_uploaded("abc12345678") is False
    assert len(net.calls) == tries


@pytest.mark.parametrize("url", ["not a url", "ftp:/", "https://["])
def test_a_bad_address_never_reaches_the_uploader(net, monkeypatch, url):
    monkeypatch.setenv("RUNNER_API_KEY", "r")
    monkeypatch.setenv("FFA_MEDIA_URL", url)
    net.error = ValueError("unknown url type")
    assert n.notify_uploaded("abc12345678") is False


@pytest.mark.parametrize("workflow,script", [
    ("gopro-upload", "gopro_uploader.py"),
    ("xbotgo-concat", "scripts/xbotgo_concat.py"),
    ("max2-chapter-concat", "scripts/max2_chapter_concat.py"),
])
def test_every_upload_path_has_the_key(workflow, script):
    text = (ROOT / ".github/workflows" / f"{workflow}.yml").read_text()
    step = next(s for s in re.split(r"\n      - name: ", text) if f"python3 {script}" in s)
    assert "RUNNER_API_KEY: ${{ secrets.RUNNER_API_KEY }}" in step
    assert "notify_uploaded(yt_id, title)" in (ROOT / script).read_text()
