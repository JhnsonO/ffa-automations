"""Offline tests for scripts/gopro_light_test.py (fakes and a local file only)."""
import json
import random
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
import gopro_light_test as t  # noqa: E402

LINK = "https://cdn.example/secret/GX010001.MP4?Signature=abc&Expires=1"
MEDIA = "MEDIAID123456"


class Resp:
    def __init__(self, status, headers, body=b""):
        self.status_code, self.headers, self.body, self.closed = status, headers, body, False

    def iter_content(self, n):
        for i in range(0, len(self.body), n):
            yield self.body[i:i + n]

    def close(self):
        self.closed = True


def server(total=10_000, mutate=None):
    def get(url, headers, **kw):
        a, b = map(int, headers["Range"][6:].split("-"))
        b = min(b, total - 1)
        r = Resp(206, {"Content-Range": f"bytes {a}-{b}/{total}"}, b"x" * (b - a + 1))
        return mutate(r, a) if mutate else r
    return get


def row(label, height, size, duration=3600.0):
    return {"label": label, "height": height, "bytes": size, "duration": duration}


def test_range_ok_start_and_middle():
    res = t.check_ranges(server(), LINK)
    assert res["ok"] and res["total"] == 10_000


def test_range_ok_when_file_shorter_than_request():
    assert t.check_range(server(total=100), LINK, 0)["ok"]


def _status(r, a):
    r.status_code = 200
    return r


def _shift(r, a):
    r.headers["Content-Range"] = "bytes 5-1028/10000"
    return r


def _short(r, a):
    r.body = r.body[:-1]
    return r


def _missing(r, a):
    r.headers = {}
    return r


def _middle_only(r, a):
    return _status(r, a) if a else r


@pytest.mark.parametrize("bad", [_status, _shift, _short, _missing, _middle_only])
def test_range_rejected(bad):
    assert not t.check_ranges(server(mutate=bad), LINK)["ok"]


def test_ignored_range_does_not_download_and_reports_size():
    class Big(Resp):
        def iter_content(self, n):
            raise AssertionError("must not read the body of a 200")
    resp = Big(200, {"Content-Length": "20000000000"})
    res = t.check_range(lambda *a, **k: resp, LINK, 0)
    assert (res["ok"], res["status"], res["total"], resp.closed) == (False, 200, 20_000_000_000, True)


def test_range_error_keeps_only_the_type():
    def get(*a, **k):
        raise OSError(f"failed {LINK}")
    assert "Signature" not in json.dumps(t.check_range(get, LINK, 0))


def test_pick_original_and_light():
    concat, source = row("concat", 2160, 20e9), row("source", 2880, 9e9)
    p720, p1080, short = row("mp4_low", 720, 1e9), row("proxy", 1080, 3e9), row("proxy", 1080, 4e9, 60.0)
    rows = [source, p720, short, p1080, concat]
    assert t.pick_original(rows) is concat
    assert t.pick_light(rows, concat) is p1080            # not the longer-file partial one
    assert t.pick_light([concat, short], concat) is short  # still reported, as a mismatch
    assert t.pick_light([concat, source], concat) is None
    assert t.pick_original([]) is None and t.pick_light([], None) is None


def test_same_duration_tolerance():
    a = row("a", 1, 1, 100.0)
    assert t.same_duration(a, row("b", 1, 1, 101.0)) is True
    assert t.same_duration(a, row("b", 1, 1, 101.1)) is False
    assert t.same_duration(a, row("b", 1, 1, None)) is None


def test_usable_skips_unavailable_and_non_https():
    items = [{"url": LINK}, {"url": LINK, "available": False}, {"url": "http://x"}, {"url": None}, None]
    assert len(t.usable(items)) == 1


def test_parsing():
    info = t.parse_probe(json.dumps({"format": {"duration": "12.5"}, "streams": [
        {"codec_type": "audio"}, {"codec_type": "video", "codec_name": "hevc", "width": 3840, "height": 2160}]}))
    assert info == {"width": 3840, "height": 2160, "codec": "hevc", "duration": 12.5, "audio": True}
    assert t.parse_probe("junk")["duration"] is None
    assert t.bytes_read("[AVIO] Statistics: 100 bytes read, 2 seeks\nStatistics: 23 bytes read, 0 seeks") == 123


@pytest.mark.parametrize("text,label", [
    (f"{LINK}: Server returned 403 Forbidden", "HTTP 403"),
    (f"{LINK}: Invalid data found when processing input", "invalid data"),
    (f"weird {LINK}", "other error"), ("", "other error")])
def test_error_text_becomes_a_category(text, label):
    assert t.why(text) == label


def test_word_blocks_file_names_and_links():
    assert t.word("high_res_proxy_mp4") == "high_res_proxy_mp4"
    assert t.word("GX010001.MP4") == "(other)" and t.word(LINK) == "(other)" and t.word(None) == "-"


def test_report_withholds_secrets():
    out = []
    rep = t.Report(out.append)
    rep.hide(MEDIA, None, "abc")
    rep.line(f"id {MEDIA}")
    rep.line(f"see {LINK}")
    rep.line("abc is short so it is not treated as a secret")
    assert MEDIA not in out[0] and "example" not in out[1] and out[2].startswith("abc")


def test_cut_command_matches_the_app():
    cmd = t.cut_command(LINK, 100, 20, "o.mp4")
    assert cmd.count(LINK) == 2 and cmd.count("-reconnect") == 2 and cmd.count("100.000") == 2
    assert cmd[cmd.index("-map"):cmd.index("-map") + 4] == ["-map", "0:v:0", "-map", "1:a:0?"]
    assert cmd[cmd.index("-c") + 1] == "copy"


def test_best_lag_finds_offset_and_flags_unclear():
    rnd = random.Random(1)
    movie = [bytes(rnd.randrange(256) for _ in range(200)) for _ in range(60)]
    # ref is movie[23:33]; other starts at movie[10]; no shift would be movie[20:30]
    assert t.best_lag(movie[23:33], movie[10:40], 10) == (3, True)
    still = [bytes([7]) * 200] * 60
    assert t.best_lag(still[:10], still[:30], 10)[1] is False
    assert t.best_lag(movie[:10], movie[:12], 10) is None


def test_media_id_from_event_file(tmp_path):
    p = tmp_path / "event.json"
    p.write_text(json.dumps({"inputs": {"media_id": f" {MEDIA} "}}))
    assert t.read_media_id({"GITHUB_EVENT_PATH": str(p)}) == MEDIA
    assert t.read_media_id({"MEDIA_ID": "../search?x=1"}) == ""


def _run(download, light=True):
    out, heights = [], {"4k": 2160, "1k": 1080, "c1": 2160, "c2": 2160}

    def fake_probe(url):
        key = url.split("/")[3].split("?")[0]
        return {"width": 1, "height": heights[key], "codec": "h264", "audio": True, "error": "",
                "duration": 1800.0 if key.startswith("c") else 3600.0}

    def fake_cut(url, start, dest):
        assert start == 1790.0
        return {"ok": True, "error": "", "seconds": 4.0, "read": 5e6, "network": 6e6, "width": 1, "height": 2,
                "codec": "h264", "duration": 20.3, "audio": True, "frames": 1200, "decodes": True}
    code = t.run_test(lambda path: download, server(), MEDIA, t.Report(out.append), Path("."),
                      probe_fn=fake_probe, cut_fn=fake_cut, line_up_fn=lambda *a: (1, True))
    return code, "\n".join(out)


def _v(key, label, **kw):
    return {"url": f"https://cdn.example/{key}?Signature=abc", "label": label, "available": True, **kw}


def test_whole_report_answers_everything_without_private_data():
    code, text = _run({"filename": "GX010001.MP4", "_embedded": {
        "variations": [_v("4k", "concat"), _v("1k", "proxy", quality="GX010001.MP4")],
        "files": [_v("c2", None, item_number=2), _v("c1", None, item_number=1)]}})
    assert code == 0
    for expected in ("ready-made light version=yes", "within 1s of original=yes", "original: cut worked=yes",
                     "light: cut worked=yes", "+17 ms", "split into chapters=yes", "chapter 2: number=2",
                     "add up to 3600.00s"):
        assert expected in text
    for private in ("http", "Signature", "cdn", "GX01", MEDIA):
        assert private not in text.replace("http=206", "")


def test_no_light_version_and_nothing_downloadable():
    code, text = _run({"_embedded": {"variations": [_v("4k", "concat")]}})
    assert code == 0 and "light version=no" in text and "split into chapters=no" in text
    code, text = _run({})
    assert code == 1 and "cuts skipped" in text


def test_crash_prints_type_only(monkeypatch, capsys):
    monkeypatch.setenv("MEDIA_ID", MEDIA)
    monkeypatch.setattr(t.logging, "disable", lambda *_: None)
    import relay_gopro_refetch as r

    class Boom:
        def login(self):
            raise ValueError(f"{LINK} {MEDIA}")
    monkeypatch.setattr(r, "RealGoPro", Boom)
    assert t.main() == 1
    assert capsys.readouterr().out == "stopped: ValueError\n"


@pytest.mark.skipif(not (shutil.which("ffmpeg") and shutil.which("ffprobe")), reason="needs ffmpeg")
def test_real_ffmpeg_over_local_http(tmp_path):
    """Range server on localhost: a real cut, byte count, decode check and line-up."""
    import http.server
    import threading
    src = tmp_path / "src.mp4"
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc2=s=640x360:r=30:d=60",
                    "-f", "lavfi", "-i", "sine=d=60", "-c:v", "libx264", "-preset", "ultrafast", "-g", "15",
                    "-c:a", "aac", str(src)], check=True)
    data = src.read_bytes()

    class H(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_GET(self):
            a, _, b = self.headers.get("Range", "bytes=0-")[6:].partition("-")
            a, b = int(a), min(int(b or len(data) - 1), len(data) - 1)
            self.send_response(206)
            self.send_header("Content-Range", f"bytes {a}-{b}/{len(data)}")
            self.send_header("Content-Length", str(b - a + 1))
            self.end_headers()
            try:
                self.wfile.write(data[a:b + 1])
            except OSError:
                pass

        def log_message(self, *a):
            pass
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{srv.server_port}/v"
    try:
        c = t.cut(url, 20.0, tmp_path / "cut.mp4")
        assert c["ok"] and c["decodes"] and c["frames"] >= 590 and c["audio"]
        assert abs(c["duration"] - 20) < 0.75 and c["height"] == 360 and c["read"] > 0
        lag, clear = t.line_up(url, url, 25.0)
        assert abs(lag) <= 1 and clear
        bad = t.cut("http://127.0.0.1:1/v", 1.0, tmp_path / "bad.mp4")
        assert not bad["ok"] and bad["error"] == "connection problem"
    finally:
        srv.shutdown()
