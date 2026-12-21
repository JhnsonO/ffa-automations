"""Read-only proof that one match can be pulled back from GoPro.

Downloads the GoPro original to the runner, checks it and compares it with the
stored copy. Writes and deletes nothing in storage. Never prints signed URLs.
"""
import hashlib, os, shutil, subprocess, sys

sys.path.insert(0, os.getcwd())
import boto3
import relay_gopro_refetch as rgr

REF = "9KyU6k2xJUY"
KEY = f"cache/youtube/{REF}/master.mp4"


def probe(target):
    out = subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries",
         "stream=width,height:format=duration", "-of", "default=noprint_wrappers=1", target],
        capture_output=True, text=True, timeout=600)
    if out.returncode:
        return None
    return dict(line.split("=", 1) for line in out.stdout.split())


def main():
    found = rgr.lookup_media("uploaded.db", REF)
    assert found, "no GoPro record"
    media_id, filename = found
    print("GoPro file:", filename)
    gopro = rgr.RealGoPro()
    gopro.login()
    variants = gopro.variations(media_id)
    print("variants:", [(v.get("label"), v.get("height"), rgr._size(v), v.get("available")) for v in variants])
    best = rgr.choose_concat_variant(variants, int(gopro.item_size(media_id) or 0))

    path = os.path.join(os.environ["RUNNER_TEMP"], "restore.mp4")
    resp = gopro.open_range(best["url"], 0)
    assert resp.status_code == 200, f"HTTP {resp.status_code}"
    total = int(resp.headers["Content-Length"])
    free = shutil.disk_usage(os.environ["RUNNER_TEMP"]).free
    print(f"size {total / 1e9:.2f} GB, free disk {free / 1e9:.1f} GB")
    assert free > total + 2e9, "not enough disk"
    digest, got = hashlib.sha256(), 0
    with open(path, "wb") as fh:
        for chunk in resp.iter_content(8 * 1024 * 1024):
            fh.write(chunk)
            digest.update(chunk)
            got += len(chunk)
    print(f"downloaded {got} of {total} bytes, sha256 {digest.hexdigest()}")
    assert got == total, "short download"

    local = probe(path)
    print("GoPro copy:", local)
    assert local, "unreadable file"
    # every packet is read, then real frames are decoded at start, middle and end
    subprocess.run(["ffmpeg", "-v", "error", "-xerror", "-i", path, "-map", "0:v:0",
                    "-map", "0:a?", "-c", "copy", "-f", "null", "-"], check=True)
    dur = float(local["duration"])
    for at in (0, dur / 2, max(0, dur - 10)):
        subprocess.run(["ffmpeg", "-v", "error", "-xerror", "-ss", str(at), "-i", path,
                        "-t", "5", "-f", "null", "-"], check=True)
    print("all packets read; decode ok at start, middle and end")

    s3 = boto3.client("s3", endpoint_url=os.environ["S3_ENDPOINT_URL"],
                      aws_access_key_id=os.environ["S3_ACCESS_KEY_ID"],
                      aws_secret_access_key=os.environ["S3_SECRET_ACCESS_KEY"],
                      region_name="auto")
    try:
        size = s3.head_object(Bucket=os.environ["S3_BUCKET"], Key=KEY)["ContentLength"]
    except Exception as exc:
        print("stored copy not readable:", type(exc).__name__)
        return
    url = s3.generate_presigned_url("get_object", Params={"Bucket": os.environ["S3_BUCKET"], "Key": KEY},
                                    ExpiresIn=900)
    stored = probe(url)
    print(f"stored copy: {size / 1e9:.2f} GB", stored)
    if stored:
        print(f"duration difference: {abs(dur - float(stored['duration'])):.2f}s")


if __name__ == "__main__":
    try:
        main()
    except AssertionError as exc:
        sys.exit(f"FAILED: {exc}")
    except Exception as exc:  # exception text can hold signed URLs
        sys.exit(f"FAILED: {type(exc).__name__}")
