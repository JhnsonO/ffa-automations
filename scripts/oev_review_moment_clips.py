#!/usr/bin/env python3
"""Cut short clips around flagged moments for the ball-check screen (oev#18).

CPU only. Reads /tmp/left.mp4 and /tmp/right.mp4 (already fetched from R2) and
the existing camera-C render from Drive. Per moment: left/right/follow clips and
one full-size still per camera, all starting on known source frames.
"""
import argparse
import json
import os
import subprocess
import urllib.parse
import urllib.request
from pathlib import Path

FPS = 60000 / 1001
ap = argparse.ArgumentParser()
ap.add_argument("--moments", required=True)
ap.add_argument("--out", required=True)
a = ap.parse_args()
cfg = json.load(open(a.moments))
out = Path(a.out)
out.mkdir(parents=True, exist_ok=True)

tok = json.loads(os.environ["YOUTUBE_TOKEN"])
cred = json.loads(os.environ["YOUTUBE_CREDENTIALS"])
body = urllib.parse.urlencode({
    "client_id": tok.get("client_id") or cred["installed"]["client_id"],
    "client_secret": tok.get("client_secret") or cred["installed"]["client_secret"],
    "refresh_token": tok["refresh_token"], "grant_type": "refresh_token"}).encode()
access = json.load(urllib.request.urlopen("https://oauth2.googleapis.com/token", body))["access_token"]
rq = urllib.request.Request(
    f"https://www.googleapis.com/drive/v3/files/{cfg['followcam_drive_id']}?alt=media&supportsAllDrives=true",
    headers={"Authorization": "Bearer " + access})
with urllib.request.urlopen(rq) as r, open("/tmp/follow.mp4", "wb") as f:
    while chunk := r.read(1 << 22):
        f.write(chunk)

for k in ("left", "right", "follow"):
    print(k, subprocess.check_output(
        ["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries",
         "stream=width,height,r_frame_rate,nb_frames,start_time,duration", "-of", "csv=p=0", f"/tmp/{k}.mp4"],
        text=True).strip(), flush=True)


def ff(*args):
    subprocess.run(["ffmpeg", "-v", "error", "-y", *map(str, args)], check=True)


for m in cfg["moments"]:
    key = round(m["t"] * FPS)
    first = max(0, key - round(cfg["pre_s"] * FPS))
    n = key + round(cfg["post_s"] * FPS) - first
    ss = max(0, (first - 0.5) / FPS)
    for side, w in (("left", 1920), ("right", 1920), ("follow", 1280)):
        ff("-ss", f"{ss:.5f}", "-i", f"/tmp/{side}.mp4", "-frames:v", n, "-an", "-vf", f"scale={w}:-2",
           "-c:v", "libx264", "-preset", "veryfast", "-crf", 21, "-pix_fmt", "yuv420p", out / f"m{m['n']:02d}_{side}.mp4")
    for side in ("left", "right"):
        ff("-ss", f"{max(0, (key - 0.5) / FPS):.5f}", "-i", f"/tmp/{side}.mp4", "-frames:v", 1, "-q:v", 2,
           out / f"m{m['n']:02d}_{side}.jpg")
    m.update(first_frame=first, key_frame=key, frames=n)
    print("moment", m, flush=True)
json.dump(cfg, open(out / "moments.json", "w"), indent=1)
