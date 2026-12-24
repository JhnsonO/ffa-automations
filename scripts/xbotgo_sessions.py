"""Which XbotGo clips belong to the same session.

XbotGo cuts a recording into 20 or 30 minute clips named by their start time
(2026-12-23-20-15-49_<ms>.mp4). Clips that run straight on from each other are
one session; a gap of more than MAX_GAP starts the next one. Used by both the
scanner and the concat job, so they always agree.
"""

import logging
import re
import struct
from datetime import datetime, timedelta

log = logging.getLogger("xbotgo_sessions")

#: a stop this short is still the same session (someone restarted the camera)
MAX_GAP = timedelta(minutes=8)
#: only used when a clip's length can't be read: XbotGo cuts at 30 minutes
FULL_CLIP = timedelta(minutes=30)
FULL_CLIP_SLACK = timedelta(minutes=1)

_START = re.compile(r"(\d{4}-\d{2}-\d{2}-\d{2}-\d{2}-\d{2})")
_KEY = re.compile(r"\d{4}-\d{2}-\d{2}-\d{2}-\d{2}-\d{2}")

DRIVE_FIELDS = "nextPageToken,files(id,name,mimeType,size,videoMediaMetadata(durationMillis))"


def clip_start(name):
    """Local start time from the clip's name, or None. Allows 'Copy of ...'."""
    m = _START.search(name)
    if not m:
        return None
    try:
        return datetime.strptime(m.group(1), "%Y-%m-%d-%H-%M-%S")
    except ValueError:
        return None


def is_session_key(prefix):
    """True for a full start stamp (a session), False for a date or hour prefix."""
    return bool(_KEY.fullmatch(prefix or ""))


def mp4_duration_ms(read, size):
    """Length of an MP4 from its header. read(offset, length) returns bytes, so
    only a few hundred bytes are fetched however big the file is."""
    pos = 0
    while pos + 8 <= size:
        head = read(pos, 16)
        length, kind = struct.unpack(">I4s", head[:8])
        header = 8
        if length == 1:
            length, header = struct.unpack(">Q", head[8:16])[0], 16
        elif length == 0:
            length = size - pos
        if length < header:
            return None
        if kind == b"moov":
            return _mvhd_ms(read, pos + header, pos + length)
        pos += length
    return None


def _mvhd_ms(read, pos, end):
    while pos + 8 <= end:
        body = read(pos, 40)
        length, kind = struct.unpack(">I4s", body[:8])
        if kind == b"mvhd":
            if body[8] == 1:
                scale, ticks = struct.unpack(">IQ", body[28:40])
            else:
                scale, ticks = struct.unpack(">II", body[20:28])
            return ticks * 1000 // scale if scale else None
        if length < 8:
            return None
        pos += length
    return None


def duration_ms(drive, clip):
    """A clip's length: from Drive when it has worked it out, else from the file."""
    known = (clip.get("videoMediaMetadata") or {}).get("durationMillis")
    if known and int(known) > 0:
        return int(known)

    def read(offset, length):
        request = drive.files().get_media(fileId=clip["id"], supportsAllDrives=True)
        request.headers["Range"] = f"bytes={offset}-{offset + length - 1}"
        return request.execute()

    try:
        return mp4_duration_ms(read, int(clip.get("size") or 0))
    except Exception as e:  # noqa: BLE001
        log.warning(f"Could not read the length of {clip['name']}: {e}")
        return None


def group_sessions(clips, length_of):
    """{session key: [clips]}, the key being its first clip's start stamp.
    length_of(clip) gives milliseconds or None. Unreadable names are left out."""
    dated = sorted(
        ((clip_start(c["name"]), c) for c in clips if clip_start(c["name"])),
        key=lambda pair: (pair[0], pair[1]["name"]),
    )
    groups = {}
    key = previous_start = previous_end = None
    for i, (start, clip) in enumerate(dated):
        if key is None:
            same = False
        elif previous_end is not None:
            same = start - previous_end <= MAX_GAP
        else:
            same = start - previous_start <= FULL_CLIP + FULL_CLIP_SLACK
        if not same:
            key = start.strftime("%Y-%m-%d-%H-%M-%S")
            previous_end = None
        groups.setdefault(key, []).append(clip)
        # The last clip's length changes nothing, so don't fetch it.
        ms = length_of(clip) if i + 1 < len(dated) else None
        previous_start = start
        previous_end = start + timedelta(milliseconds=ms) if ms else None
    return groups
