"""Prove the Vultr machine can carry one real GoPro video. Uploads nothing to
YouTube. Downloads the recording, sends it to a temporary R2 key to measure
upload speed, then deletes both copies. Prints numbers only (public logs)."""
import os
import resource
import shutil
import sys
import time

import boto3

import gopro_uploader as u

KEY = "scanner-shadow/vultr-transfer-test.bin"

media_id = os.environ["MEDIA_ID"]
session = u.make_session(u.load_cookies_from_file())
u.LOOKBACK_DAYS = 5
item = next((i for i in u.fetch_recent_media(session) if i.get("id") == media_id), None)
if not item:
    sys.exit("recording not found in the last 5 days")
size = int(item["file_size"])
u.require_space(size)
dest = u.DOWNLOAD_DIR / "transfer-test.bin"
s3 = boto3.client("s3", endpoint_url=os.environ["S3_ENDPOINT_URL"], region_name="auto",
                  aws_access_key_id=os.environ["S3_ACCESS_KEY_ID"],
                  aws_secret_access_key=os.environ["S3_SECRET_ACCESS_KEY"])
try:
    url = u.get_concat_download_url(session, media_id, expected_size=size)
    t = time.time()
    if not url or not u.download_video(url, dest):
        sys.exit("download failed")
    got = dest.stat().st_size
    down = time.time() - t
    print(f"RESULT download {got / 1e9:.1f} of {size / 1e9:.1f} GB in {down / 60:.1f} min ({got / down / 1e6:.0f} MB/s)")
    print(f"RESULT free space while held: {shutil.disk_usage(u.DOWNLOAD_DIR).free / 1e9:.1f} GB")
    if got < 0.9 * size:
        sys.exit("file is short")
    t = time.time()
    s3.upload_file(str(dest), os.environ["S3_BUCKET"], KEY)
    up = time.time() - t
    print(f"RESULT upload in {up / 60:.1f} min ({got / up / 1e6:.0f} MB/s)")
finally:
    dest.unlink(missing_ok=True)
    s3.delete_object(Bucket=os.environ["S3_BUCKET"], Key=KEY)
print(f"RESULT peak memory {resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024:.0f} MB")
