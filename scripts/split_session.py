"""One-off: split one GoPro Cloud recording into two sessions and upload both
(unlisted, same as the normal uploader). Stream copy, no re-encode."""
import os
import shutil
import subprocess
import sys
from datetime import timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import gopro_uploader as u

FILENAME = os.environ["SPLIT_FILENAME"]
SPLIT_S = int(os.environ["SPLIT_SECONDS"])
LABELS = os.environ["SPLIT_LABELS"].split(",")  # session time per part
PARTS = [int(p) for p in os.environ.get("SPLIT_PARTS", "1,2").split(",")]


def ffmpeg_cut(src, start, length, dest):
    cmd = ["ffmpeg", "-nostdin", "-y", "-loglevel", "error", "-ss", str(start), "-i", str(src)]
    if length:
        cmd += ["-t", str(length)]
    cmd += ["-map", "0:v:0", "-map", "0:a:0", "-c", "copy",
            "-avoid_negative_ts", "make_zero", str(dest)]
    subprocess.run(cmd, check=True)


def duration(path):
    out = subprocess.check_output(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration",
         "-of", "csv=p=0", str(path)], text=True)
    return float(out)


def main():
    session = u.get_authenticated_gopro_session()
    item = u.fetch_media_by_filename(session, FILENAME)
    if not item:
        sys.exit("recording not found")
    effective, _ = u.effective_media_datetime(item)
    if effective.date().isoformat() != os.environ["SPLIT_DATE"]:
        sys.exit(f"wrong recording date: {effective}")
    size = int(item.get("file_size") or 0)
    free = shutil.disk_usage(u.DOWNLOAD_DIR).free
    print(f"source {size / 1e9:.1f} GB, free disk {free / 1e9:.1f} GB", flush=True)
    yt = u.get_youtube_service()

    # Download the whole recording first (same function as the normal uploader).
    # Cutting straight from the URL was too slow and came out truncated.
    url = u.get_concat_download_url(session, item["id"], expected_size=size)
    if not url:
        sys.exit("no download URL")
    src = u.DOWNLOAD_DIR / FILENAME
    if not u.download_video(url, src):
        sys.exit("download failed")
    if size and src.stat().st_size < 0.9 * size:
        sys.exit("downloaded file is smaller than GoPro reports")
    total = duration(src)
    print(f"full recording: {total / 60:.1f} min", flush=True)
    if total < SPLIT_S + 600:
        sys.exit("recording too short to split here")

    for part in PARTS:
        dest = u.DOWNLOAD_DIR / f"{Path(FILENAME).stem}_part{part}.mp4"
        start = 0 if part == 1 else SPLIT_S
        ffmpeg_cut(src, start, SPLIT_S if part == 1 else None, dest)
        secs = duration(dest)
        expected = SPLIT_S if part == 1 else total - SPLIT_S
        print(f"part {part}: {secs / 60:.1f} min, {dest.stat().st_size / 1e9:.1f} GB", flush=True)
        if abs(secs - expected) > 30:
            sys.exit("unexpected part length, not uploading")
        stamp = u.datetime_to_gopro_z(effective + timedelta(seconds=start))
        title = f"{u.make_title(FILENAME, stamp)} | {LABELS[part - 1]}"
        description = u.make_description(FILENAME, stamp) + (
            f"\n\nFFA_MEDIA_ID:{item['id']}\nFFA_FILENAME:{dest.name}"
            f"\nFFA_CAPTURED_AT:{item.get('captured_at', '')}"
            f"\nFFA_CREATED_AT:{item.get('created_at', '')}\nFFA_EFFECTIVE_AT:{stamp}")
        yt_id = u.upload_to_youtube(yt, dest, title, description, gopro_filename=dest.name)
        if not yt_id:
            sys.exit(f"part {part} upload failed")
        print(f"RESULT part {part}: {title} -> https://youtu.be/{yt_id}", flush=True)
        u.upload_source_to_r2(yt_id, dest)
        dest.unlink()


if __name__ == "__main__":
    main()
