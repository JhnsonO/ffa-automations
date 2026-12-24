#!/usr/bin/env python3
"""One-match GoPro test: is a light copy plus short 4K cuts straight from GoPro workable?

Manual only (.github/workflows/gopro-light-test.yml). Read-only against GoPro;
writes nothing to R2, YouTube or the repository.

The repository and its logs are PUBLIC. Every line goes through Report, which
prints numbers, yes/no and short fixed words. Links, the media id, cookies and
file names are registered as secrets and withhold any line containing them.
Tool errors are reduced to a fixed category; their text is never printed.
"""
from __future__ import annotations

import json
import logging
import os
import re
import subprocess
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from relay_gopro_refetch import DURATION_TOLERANCE_S, SessionExpired, scrub  # noqa: E402

CUT_SECONDS = 20.0
RANGE_BYTES = 1024
LIGHT_MAX_HEIGHT = 1080
MAX_VARIANTS = 20
MAX_CHAPTERS = 20
# Same reconnect options and two-input layout as ffa-media sources.cut_segment.
NET = ["-reconnect", "1", "-reconnect_streamed", "1", "-reconnect_delay_max", "5"]
# Line-up check: small grey frames, 30 from the 4K searched +-1 s in the light copy.
FPS, W, H, REF_FRAMES, LAG_FRAMES = 60, 64, 36, 30, 60


# ---------------------------------------------------------------- output
class Report:
    def __init__(self, out=print):
        self._out = out
        self._secrets: set[str] = set()

    def hide(self, *values):
        self._secrets.update(str(v) for v in values if v and len(str(v)) >= 6)

    def line(self, text: str):
        text = scrub(text)
        if any(s in text for s in self._secrets):
            text = "(line withheld: it contained private data)"
        self._out(text)


def word(value) -> str:
    """A GoPro label/quality/codec if it is a short plain word, else a placeholder."""
    text = str(value or "").strip()
    if not text:
        return "-"
    return text if re.fullmatch(r"[A-Za-z0-9_ -]{1,24}", text) else "(other)"


def num(value) -> int:
    try:
        return int(float(value))
    except (TypeError, ValueError, OverflowError):
        return 0


def yes(flag) -> str:
    return "unknown" if flag is None else ("yes" if flag else "no")


def secs(value) -> str:
    return "unknown" if value is None else f"{value:.2f}s"


def why(text: str) -> str:
    """Reduce ffmpeg/ffprobe error text (may hold the signed link) to a category."""
    low = scrub(text or "").lower()
    for needle, label in (
        ("403 forbidden", "HTTP 403"), ("401 unauthorized", "HTTP 401"),
        ("404 not found", "HTTP 404"), ("server returned 5", "HTTP 5xx"),
        ("timed out", "timed out"), ("moov atom not found", "no video index found"),
        ("invalid data", "invalid data"), ("connection", "connection problem"),
        ("no space left", "disk full"),
    ):
        if needle in low:
            return label
    return "other error"


# ---------------------------------------------------------------- variants
def usable(items) -> list[dict]:
    return [v for v in items or [] if isinstance(v, dict)
            and v.get("available", True) and str(v.get("url") or "").startswith("https://")]


def listed_size(v: dict) -> int:
    return num(v.get("file_size") or v.get("size"))


def pick_original(rows: list[dict]) -> dict | None:
    """Like gopro_uploader: 'concat' first, then 'source'; best picture, then size."""
    for label in ("concat", "source"):
        same = [r for r in rows if r["label"] == label and r["height"]]
        if same:
            return max(same, key=lambda r: (r["height"], r["bytes"]))
    playable = [r for r in rows if r["height"] and r["duration"]]
    return max(playable, key=lambda r: (r["height"], r["bytes"]), default=None)


def pick_light(rows: list[dict], original: dict | None) -> dict | None:
    """Best ready-made video of 1080p or lower that covers the whole recording."""
    if not original:
        return None
    small = [r for r in rows if r is not original and r["duration"]
             and 0 < r["height"] <= LIGHT_MAX_HEIGHT and r["height"] < original["height"]]
    full = [r for r in small if same_duration(r, original)]
    return max(full or small, key=lambda r: (r["height"], r["bytes"]), default=None)


def same_duration(a: dict, b: dict) -> bool | None:
    if a["duration"] is None or b["duration"] is None:
        return None
    return abs(a["duration"] - b["duration"]) <= DURATION_TOLERANCE_S


# ---------------------------------------------------------------- range requests
def check_range(get, url: str, start: int, length: int = RANGE_BYTES) -> dict:
    """Ask for `length` bytes at `start`. ok only for a 206 with exactly those bytes."""
    want_end = start + length - 1
    out = {"ok": False, "status": 0, "total": 0}
    try:
        resp = get(url, headers={"Range": f"bytes={start}-{want_end}", "Accept-Encoding": "identity"},
                   stream=True, timeout=(10, 60))
    except Exception as exc:  # noqa: BLE001 - the text may hold the link
        out["error"] = type(exc).__name__
        return out
    try:
        out["status"] = resp.status_code
        m = re.fullmatch(r"bytes (\d+)-(\d+)/(\d+)", resp.headers.get("Content-Range", "").strip())
        if m:
            out["total"] = int(m.group(3))
        elif resp.status_code == 200:
            out["total"] = num(resp.headers.get("Content-Length"))
        if resp.status_code == 206 and m:
            got = 0
            for chunk in resp.iter_content(length + 1):
                got += len(chunk)
                if got > length:  # never pull a whole match by accident
                    break
            end = min(want_end, out["total"] - 1)
            out["ok"] = (int(m.group(1)), int(m.group(2))) == (start, end) and got == end - start + 1
    except Exception as exc:  # noqa: BLE001
        out["error"] = type(exc).__name__
    finally:
        resp.close()
    return out


def check_ranges(get, url: str) -> dict:
    """Range at the start, then in the middle (needed for a cut)."""
    first = check_range(get, url, 0)
    if not first["ok"] or first["total"] <= 2 * RANGE_BYTES:
        return first
    middle = check_range(get, url, first["total"] // 2)
    middle["ok"] = middle["ok"] and middle["total"] == first["total"]
    middle["total"] = first["total"]
    return middle


# ---------------------------------------------------------------- ffmpeg
def run(cmd: list[str], timeout: int, text=True):
    """(returncode, stdout, stderr). Never raises with the command line in the message."""
    try:
        p = subprocess.run(cmd, capture_output=True, text=text, timeout=timeout,
                           errors="replace" if text else None, check=False)
        return p.returncode, p.stdout, p.stderr if text else p.stderr.decode(errors="replace")
    except subprocess.TimeoutExpired:
        return 1, "" if text else b"", "timed out"


def parse_probe(raw: str) -> dict:
    try:
        data = json.loads(raw or "{}")
    except ValueError:
        data = {}
    streams = data.get("streams") or []
    video = next((s for s in streams if s.get("codec_type") == "video"), {})
    try:
        duration = float((data.get("format") or {}).get("duration"))
    except (TypeError, ValueError):
        duration = None
    return {"width": num(video.get("width")), "height": num(video.get("height")),
            "codec": video.get("codec_name") or "", "duration": duration,
            "audio": any(s.get("codec_type") == "audio" for s in streams)}


def probe(src: str) -> dict:
    code, out, err = run(["ffprobe", "-v", "error", "-show_entries",
                          "format=duration:stream=codec_type,codec_name,width,height",
                          "-of", "json", src], 180)
    info = parse_probe(out if code == 0 else "")
    info["error"] = "" if code == 0 else why(err)
    return info


def cut_command(url: str, start: float, seconds: float, dest: str) -> list[str]:
    seek = [*NET, "-ss", f"{start:.3f}", "-i", url]
    return ["ffmpeg", "-nostdin", "-y", "-v", "verbose", *seek, *seek, "-map", "0:v:0", "-map", "1:a:0?",
            "-t", f"{seconds:.3f}", "-c", "copy", "-avoid_negative_ts", "1",
            "-movflags", "+faststart", dest]


def bytes_read(verbose_log: str) -> int:
    """Sum of ffmpeg's own 'Statistics: N bytes read' lines (one per open input)."""
    return sum(int(n) for n in re.findall(r"Statistics: (\d+) bytes read", verbose_log or ""))


def network_received(path="/proc/net/dev") -> int | None:
    """Bytes received by this machine, loopback excluded."""
    try:
        rows = [ln.split(":", 1) for ln in Path(path).read_text().splitlines() if ":" in ln]
        return sum(int(v.split()[0]) for k, v in rows if k.strip() != "lo")
    except (OSError, ValueError, IndexError):
        return None


def cut(url: str, start: float, dest: Path) -> dict:
    before, t0 = network_received(), time.monotonic()
    code, _, err = run(cut_command(url, start, CUT_SECONDS, str(dest)), 900)
    res = {"seconds": time.monotonic() - t0, "read": bytes_read(err), "network": None,
           "ok": code == 0 and dest.exists(), "error": "" if code == 0 else why(err)}
    after = network_received()
    if before is not None and after is not None:
        res["network"] = after - before
    if res["ok"]:
        res.update({k: v for k, v in probe(str(dest)).items() if k != "error"})
        code, out, err = run(["ffprobe", "-v", "error", "-count_frames", "-select_streams", "v:0",
                              "-show_entries", "stream=nb_read_frames", "-of", "default=nw=1:nk=1",
                              str(dest)], 900)
        res["frames"] = num(out.strip())
        res["decodes"] = code == 0 and res["frames"] > 0 and not err.strip()
    return res


# ---------------------------------------------------------------- line-up
def grey_frames(url: str, start: float, count: int) -> list[bytes]:
    """`count` small grey frames, the first being the picture at exactly `start`."""
    code, out, _ = run(["ffmpeg", "-nostdin", "-v", "error", *NET, "-ss", f"{start:.3f}", "-i", url,
                        "-map", "0:v:0", "-vf", f"fps={FPS},scale={W}:{H},format=gray",
                        "-frames:v", str(count), "-f", "rawvideo", "-"], 600, text=False)
    n = W * H
    return [out[i:i + n] for i in range(0, len(out) - n + 1, n)] if code == 0 else []


def _moving(frames: list[bytes]) -> list[list[float]]:
    """Take away the average picture, leaving what moves (the pitch itself never does)."""
    mean = [sum(col) / len(frames) for col in zip(*frames)]
    return [[p - m for p, m in zip(f, mean)] for f in frames]


def best_lag(ref: list[bytes], other: list[bytes], max_lag: int) -> tuple[int, bool] | None:
    """`other` starts max_lag frames before `ref`. Returns (lag in frames, clear?):
    positive means the same moment sits later in `other`."""
    if not ref or len(other) < len(ref) + 2 * max_lag:
        return None
    a, b = _moving(ref), _moving(other)
    score = [sum(abs(x - y) for i, f in enumerate(a) for x, y in zip(f, b[i + lag]))
             for lag in range(2 * max_lag + 1)]
    low = min(score)
    clear = low < 0.8 * sorted(score)[len(score) // 2]
    return score.index(low) - max_lag, clear


def line_up(original_url: str, light_url: str, start: float) -> tuple[int, bool] | None:
    ref = grey_frames(original_url, start, REF_FRAMES)
    other = grey_frames(light_url, start - LAG_FRAMES / FPS, REF_FRAMES + 2 * LAG_FRAMES)
    return best_lag(ref, other, LAG_FRAMES)


# ---------------------------------------------------------------- the test
def examine(items: list[dict], get, probe_fn=probe) -> list[dict]:
    rows = []
    for v in items:
        rng = check_ranges(get, v["url"])
        info = probe_fn(v["url"])
        rows.append({**info, "url": v["url"], "label": str(v.get("label") or ""), "raw": v,
                     "range": rng, "bytes": rng["total"] or listed_size(v)})
    return rows


def show_cut(rep: Report, name: str, c: dict):
    if not c["ok"]:
        rep.line(f"{name}: cut worked=no reason={c['error'] or 'no output'} elapsed={c['seconds']:.1f}s")
        return
    net = "unknown" if c["network"] is None else f"{c['network'] / 1e6:.1f} MB"
    rep.line(f"{name}: cut worked=yes elapsed={c['seconds']:.1f}s read_by_ffmpeg={c['read'] / 1e6:.1f} MB "
             f"received_by_machine={net} output_size={c['width']}x{c['height']} codec={word(c['codec'])} "
             f"duration={secs(c['duration'])} sound={yes(c['audio'])} frames={c['frames']} "
             f"all_frames_decode={yes(c['decodes'])}")
    rep.line(f"{name}: the app would keep this cut as is (H.264, within 0.75s)="
             f"{yes(c['codec'] == 'h264' and c['duration'] is not None and abs(c['duration'] - CUT_SECONDS) <= 0.75)}")


def run_test(api_get, get, media_id: str, rep: Report, workdir: Path, *,
             probe_fn=probe, cut_fn=cut, line_up_fn=line_up) -> int:
    data = api_get(f"/media/{media_id}/download")
    embedded = data.get("_embedded") or {}
    variations, files = embedded.get("variations") or [], embedded.get("files") or []
    for v in [*variations, *files]:
        rep.hide(v.get("url"), v.get("head"))
    rep.hide(data.get("filename"))

    rep.line("== a and b: what GoPro offers, and do links allow part-downloads ==")
    ready = usable(variations)
    rep.line(f"variants listed={len(variations)} downloadable={len(ready)}")
    rows = examine(ready[:MAX_VARIANTS], get, probe_fn)
    for i, r in enumerate(rows, 1):
        v = r["raw"]
        rep.line(f"variant {i}: label={word(v.get('label'))} quality={word(v.get('quality'))} "
                 f"type={word(v.get('type'))} chapter={num(v.get('item_number')) or '-'} "
                 f"listed={num(v.get('width'))}x{num(v.get('height'))} actual={r['width']}x{r['height']} "
                 f"codec={word(r['codec'])} duration={secs(r['duration'])} size={r['bytes'] / 1e9:.3f} GB "
                 f"range_ok={yes(r['range']['ok'])} http={r['range']['status']}"
                 + (f" probe_error={r['error']}" if r.get("error") else ""))
    if len(ready) > MAX_VARIANTS:
        rep.line(f"only the first {MAX_VARIANTS} variants were checked")

    original = pick_original(rows)
    light = pick_light(rows, original)
    if original:
        rep.line(f"original=variant {rows.index(original) + 1} is_4K={yes(original['height'] >= 2160)}")
    if light:
        diff = abs(light["duration"] - original["duration"]) if original["duration"] else None
        rep.line(f"ready-made light version=yes (variant {rows.index(light) + 1}, {light['height']}p, "
                 f"{light['bytes'] / 1e9:.3f} GB, {100 * light['bytes'] / max(1, original['bytes']):.1f}% of original)")
        rep.line(f"light duration within 1s of original={yes(same_duration(light, original))} difference={secs(diff)}")
    else:
        rep.line("ready-made light version=no")

    if original and original["duration"]:
        start = max(0.0, original["duration"] / 2 - CUT_SECONDS / 2)
        rep.line("== c: 20 seconds from the middle of the original, straight from the link ==")
        show_cut(rep, "original", cut_fn(original["url"], start, workdir / "original.mp4"))
        if light:
            rep.line("== d: the same cut from the light version, and do they line up ==")
            show_cut(rep, "light", cut_fn(light["url"], start, workdir / "light.mp4"))
            lag = line_up_fn(original["url"], light["url"], start + 5) if start >= 1 else None
            if lag is None:
                rep.line("line-up=could not measure")
            else:
                rep.line(f"line-up: light picture is {lag[0] * 1000 / FPS:+.0f} ms from the original "
                         f"(plus or minus {1000 / FPS:.0f} ms, searched 1s each way) clear_match={yes(lag[1])}")
    else:
        rep.line("cuts skipped: no playable original found")

    rep.line("== e: chapters ==")
    chapters = sorted(usable(files), key=lambda f: num(f.get("item_number")))
    if len(chapters) < 2:  # some recordings list chapters as numbered 'source' variants
        numbered = [v for v in ready if v.get("label") == "source" and num(v.get("item_number"))]
        chapters = max(chapters, sorted(numbered, key=lambda f: num(f["item_number"])), key=len)
    rep.line(f"chapter files listed={len(files)} downloadable={len(chapters)} "
             f"split into chapters={yes(len(chapters) > 1)}")
    if len(chapters) > 1:
        parts = examine(chapters[:MAX_CHAPTERS], get, probe_fn)
        for i, r in enumerate(parts, 1):
            rep.line(f"chapter {i}: number={num(r['raw'].get('item_number')) or '-'} {r['width']}x{r['height']} "
                     f"codec={word(r['codec'])} duration={secs(r['duration'])} size={r['bytes'] / 1e9:.3f} GB "
                     f"range_ok={yes(r['range']['ok'])} readable_alone={yes(bool(r['duration'] and r['height']))}")
        known = [r["duration"] for r in parts]
        if len(chapters) <= MAX_CHAPTERS and None not in known and original and original["duration"]:
            rep.line(f"chapters add up to {sum(known):.2f}s, original is {original['duration']:.2f}s")
    return 0 if original else 1


def read_media_id(env) -> str:
    """From the event file, so the id never appears in the step's printed environment."""
    raw = env.get("MEDIA_ID") or ""
    if not raw and env.get("GITHUB_EVENT_PATH"):
        event = json.loads(Path(env["GITHUB_EVENT_PATH"]).read_text())
        raw = (event.get("inputs") or {}).get("media_id") or ""
    raw = raw.strip()
    return raw if re.fullmatch(r"[A-Za-z0-9_-]{6,64}", raw) else ""


def main() -> int:
    logging.disable(logging.CRITICAL)  # gopro_uploader logs API paths, which hold the id
    rep = Report(lambda text: print(text, flush=True))
    media_id = read_media_id(os.environ)
    if not media_id:
        rep.line("stopped: the media id is missing or not valid")
        return 1
    rep.hide(media_id, os.environ.get("GOPRO_COOKIES"))
    try:
        from relay_gopro_refetch import RealGoPro
        import requests
        gopro = RealGoPro()
        gopro.login()
        with tempfile.TemporaryDirectory() as tmp:
            return run_test(lambda path: gopro._u.gopro_get(gopro._session, path),
                            requests.get, media_id, rep, Path(tmp))
    except SessionExpired:
        rep.line("stopped: GoPro login expired, run the cookie refresh first")
    except Exception as exc:  # noqa: BLE001 - never print the text or a traceback
        code = getattr(getattr(exc, "response", None), "status_code", None)
        rep.line(f"stopped: {type(exc).__name__}" + (f" (HTTP {num(code)})" if code else ""))
    return 1


if __name__ == "__main__":
    sys.exit(main())
