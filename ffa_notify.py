"""Tell the FFA Media app a recording is on YouTube, the moment it is uploaded.

Uploads go up unlisted. This lets the app take the video straight away, so
Mercy can start clipping before it is public (the app publishes it later, from
its To publish page). Without this the app only finds a video once it is public.

Uses RUNNER_API_KEY, the key the YouTube relay already shares with the app, or
FFA_INGEST_KEY if that is set on both sides. FFA_MEDIA_URL can point it at
another address. Best effort: never raises, and does nothing without a key.
"""

import json
import logging
import os
import re
import urllib.error
import urllib.request
from pathlib import Path

log = logging.getLogger("ffa_notify")
APP_URL = "https://app.officialffa.co.uk"


def _key_header():
    ingest = (os.environ.get("FFA_INGEST_KEY") or "").strip()
    if ingest:
        return {"X-FFA-Ingest-Key": ingest}
    runner = (os.environ.get("RUNNER_API_KEY") or "").strip()
    return {"X-Runner-Key": runner} if runner else None


def notify_uploaded(youtube_id, title="", privacy="unlisted"):
    """True once the app has it. The upload is already done by now, so nothing here may
    ever stop the uploader: any trouble is logged and answered with False."""
    try:
        return _notify(youtube_id, title, privacy)
    except Exception as e:  # noqa: BLE001 - e.g. a malformed address or key
        log.warning(f"FFA Media not told about {youtube_id}: {type(e).__name__}")
        return False


def _notify(youtube_id, title, privacy):
    base = (os.environ.get("FFA_MEDIA_URL") or APP_URL).strip().rstrip("/")
    key = _key_header()
    if not (key and youtube_id):
        log.info("FFA Media: not configured - not telling the app")
        return False
    body = json.dumps({"youtube_id": youtube_id, "title": (title or "")[:200], "privacy": privacy})
    req = urllib.request.Request(
        f"{base}/api/youtube/uploaded",
        data=body.encode("utf-8"),
        method="POST",
        headers={"Content-Type": "application/json", **key},
    )
    for attempt in range(3):
        try:
            with urllib.request.urlopen(req, timeout=20) as resp:
                log.info(f"FFA Media told about {youtube_id}: {resp.read()[:200]!r}")
                return True
        except urllib.error.HTTPError as e:
            log.warning(f"FFA Media refused {youtube_id}: HTTP {e.code}")
            if e.code < 500:
                return False
        except Exception as e:  # noqa: BLE001
            log.warning(f"FFA Media unreachable for {youtube_id} (try {attempt + 1}/3): {e}")
    return False


def upload_source_to_r2(yt_id: str, file_path: Path) -> bool:
    """Best-effort: save the original to R2 at the key ffa-media's worker
    reads (cache/youtube/<id>/master.mp4) so renders skip YouTube.
    No-op unless the S3_* env vars are set. Never raises."""
    endpoint = os.environ.get("S3_ENDPOINT_URL")
    bucket = os.environ.get("S3_BUCKET")
    key_id = os.environ.get("S3_ACCESS_KEY_ID") or os.environ.get("AWS_ACCESS_KEY_ID")
    secret = os.environ.get("S3_SECRET_ACCESS_KEY") or os.environ.get("AWS_SECRET_ACCESS_KEY")
    if not (endpoint and bucket and key_id and secret and yt_id):
        log.info("R2: not configured - skipping original upload")
        return False
    try:
        import boto3

        s3 = boto3.client(
            "s3", endpoint_url=endpoint, aws_access_key_id=key_id,
            aws_secret_access_key=secret, region_name="auto",
        )
        key = f"cache/youtube/{re.sub(r'[^A-Za-z0-9._-]', '_', yt_id)}/master.mp4"
        try:
            s3.head_object(Bucket=bucket, Key=key)
            log.info(f"R2: {key} already present - skipping")
            return True
        except Exception:
            pass
        log.info(f"Uploading original to R2: {key}")
        s3.upload_file(str(file_path), bucket, key, ExtraArgs={"ContentType": "video/mp4"})
        s3.put_object(Bucket=bucket, Key=key.rsplit("/", 1)[0] + "/original.keep", Body=b"")
        log.info(f"R2 upload complete: {key}")
        return True
    except Exception as e:
        log.warning(f"R2 original upload failed for {file_path.name}: {e}")
        return False


# The session's start time, worked out from when a camera started filming. The
# app needs it in every title to tell a 6pm and a 7pm session apart. Cameras
# start a little after kick-off, or up to 8 minutes before it: 6:11pm -> 6pm,
# 9:28am -> 9:30am, 6:53pm -> 7pm. Lives here because this file is already
# shipped everywhere gopro_uploader.py is (relay checkout, scanner image).
EARLY_MINUTES = 8


def session_time_label(start):
    """'6pm' / '9:30am' for a London datetime: the half hour it belongs to."""
    minutes = ((start.hour * 60 + start.minute + EARLY_MINUTES) // 30 * 30) % (24 * 60)
    hour, minute = divmod(minutes, 60)
    clock = f"{hour % 12 or 12}" + (f":{minute:02d}" if minute else "")
    return f"{clock}{'am' if hour < 12 else 'pm'}"
