#!/usr/bin/env python3
"""Cut chosen stills and close-ups from /tmp/left.mp4 and /tmp/right.mp4 (oev#18). CPU only."""
import json
import subprocess
import sys
from pathlib import Path

FPS = 60000 / 1001
spec, out = json.load(open("oev/review/aylestone_check_frames.json"))[sys.argv[1]], Path(sys.argv[2])
out.mkdir(parents=True, exist_ok=True)


def cut(f, side, vf, name):
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-ss", f"{max(0, (f - .5) / FPS):.5f}", "-i", f"/tmp/{side}.mp4",
                    "-frames:v", "1", "-vf", vf, "-q:v", "3", str(out / name)], check=True)


for i, (f, side, cx, cy, _) in enumerate(spec["crops"]):
    cut(f, side, f"crop=480:360:x='max(0,min(iw-480,iw*{cx}-240))':y='max(0,min(ih-360,ih*{cy}-180))'", f"crop{i:02d}.jpg")
for f in spec["stills"]:
    for side in ("left", "right"):
        cut(f, side, "scale=2560:-2", f"still_{f}_{side}.jpg")
