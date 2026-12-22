#!/usr/bin/env python3
"""List "balls" that stay in one spot, with close-ups (oev#18). CPU only.

Reads /tmp/left.mp4 and /tmp/right.mp4 (already fetched from R2) and the
recorded detections from Drive. Nothing is rendered.
"""
import gzip
import json
import math
import os
import subprocess
import sys
import urllib.parse
import urllib.request
from pathlib import Path

FPS = 60000 / 1001
RADIUS, GAP_S, BALL = 0.012, 2.0, 32
drive_id, out = sys.argv[1], Path(sys.argv[2])
out.mkdir(parents=True, exist_ok=True)

tok = json.loads(os.environ["YOUTUBE_TOKEN"])
cred = json.loads(os.environ["YOUTUBE_CREDENTIALS"])
body = urllib.parse.urlencode({
    "client_id": tok.get("client_id") or cred["installed"]["client_id"],
    "client_secret": tok.get("client_secret") or cred["installed"]["client_secret"],
    "refresh_token": tok["refresh_token"], "grant_type": "refresh_token"}).encode()
access = json.load(urllib.request.urlopen("https://oauth2.googleapis.com/token", body))["access_token"]
rq = urllib.request.Request(
    f"https://www.googleapis.com/drive/v3/files/{drive_id}?alt=media&supportsAllDrives=true",
    headers={"Authorization": "Bearer " + access})
spots, live = [], []
with urllib.request.urlopen(rq) as r, gzip.open(out / "events.jsonl.gz", "wb", 6) as g:
    for line in r:
        g.write(line)
        if not line.startswith(b'{"kind":"detections_raw"'):
            continue
        j = json.loads(line)
        f = j["frame_index"]
        live = [s for s in live if f - s["last"] <= GAP_S * FPS]
        for d in j["detections"]:
            if d["class_id"] != BALL or not d.get("position"):
                continue
            y, p = d["position"]["yaw"], d["position"]["pitch"]
            s = min(live, key=lambda s: math.hypot(y - s["yaw"], p - s["pitch"]), default=None)
            if s and math.hypot(y - s["yaw"], p - s["pitch"]) < RADIUS:
                s["last"] = f
                s["hits"].append((f, d["camera"], d["camera_center"]))
                s["yaw"] += (y - s["yaw"]) * .05
                s["pitch"] += (p - s["pitch"]) * .05
            else:
                s = dict(yaw=y, pitch=p, first=f, last=f, hits=[(f, d["camera"], d["camera_center"])])
                live.append(s)
                spots.append(s)
spots = sorted((s for s in spots if s["last"] - s["first"] > 4 * FPS), key=lambda s: s["first"] - s["last"])[:45]
rows = []
for i, s in enumerate(spots):
    n = len(s["hits"])
    for k, q in enumerate((0.05, 0.5, 0.95)):
        f, cam, (cx, cy) = s["hits"][int(q * (n - 1))]
        # crop box is centred on the detection in the full-size frame
        vf = f"crop=320:240:x='max(0,min(iw-320,iw*{cx}-160))':y='max(0,min(ih-240,ih*{cy}-120))'"
        subprocess.run(["ffmpeg", "-v", "error", "-y", "-ss", f"{max(0, (f - .5) / FPS):.5f}", "-i",
                        f"/tmp/{cam.lower()}.mp4", "-frames:v", "1", "-vf", vf, "-q:v", "3",
                        str(out / f"spot{i:02d}_{k}.jpg")], check=True)
    rows.append(dict(i=i, secs=round((s["last"] - s["first"]) / FPS, 1), start=round(s["first"] / FPS, 1),
                     yaw=round(s["yaw"], 4), pitch=round(s["pitch"], 4),
                     seen=round(len({h[0] for h in s["hits"]}) / (s["last"] - s["first"] + 1), 2)))
json.dump(rows, open(out / "spots.json", "w"), indent=1)
print(json.dumps(rows))
