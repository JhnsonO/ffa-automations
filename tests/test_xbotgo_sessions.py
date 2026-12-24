"""Which XbotGo clips are joined into one video."""
import io
import sqlite3
import struct
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

import xbotgo_concat as x  # noqa: E402
import xbotgo_scanner as scan  # noqa: E402
import xbotgo_sessions as xs  # noqa: E402


def clip(stamp, minutes=None):
    c = {"id": stamp, "name": f"{stamp}_1.mp4", "size": "0"}
    if minutes is not None:
        c["videoMediaMetadata"] = {"durationMillis": str(int(minutes * 60000))}
    return c


# The real double session of Wednesday 23 December 2026.
WED = [
    clip("2026-12-23-19-12-19", 30.05), clip("2026-12-23-19-42-24", 18.8),
    clip("2026-12-23-20-15-49", 30.05), clip("2026-12-23-20-45-54", 30.0),
    clip("2026-12-23-21-15-56", 5.6),
]
FIRST, SECOND = "2026-12-23-19-12-19", "2026-12-23-20-15-49"


def sizes(clips):
    return {k: len(v) for k, v in xs.group_sessions(clips, lambda c: xs.duration_ms(None, c)).items()}


def test_double_session_gives_two_videos():
    assert sizes(WED) == {FIRST: 2, SECOND: 3}
    assert sizes(list(reversed(WED))) == {FIRST: 2, SECOND: 3}


def test_double_session_without_any_lengths():
    bare = [{"id": c["id"], "name": c["name"]} for c in WED]
    assert {k: len(v) for k, v in xs.group_sessions(bare, lambda c: None).items()} == {FIRST: 2, SECOND: 3}


def test_short_stop_stays_together_and_long_stop_splits():
    assert len(sizes([clip("2026-12-21-18-00-00", 20), clip("2026-12-21-18-27-00", 20)])) == 1
    assert len(sizes([clip("2026-12-21-18-00-00", 20), clip("2026-12-21-18-29-00", 20)])) == 2


def test_copy_of_names_and_unreadable_names():
    clips = [dict(WED[1], name="Copy of " + WED[1]["name"]), WED[0], {"id": "z", "name": "clip.mp4"}]
    groups = xs.group_sessions(clips, lambda c: xs.duration_ms(None, c))
    assert [c["id"] for c in groups[FIRST]] == [WED[0]["id"], WED[1]["id"]]


@pytest.mark.parametrize("version", [0, 1])
@pytest.mark.parametrize("big_mdat", [False, True])
def test_length_read_from_the_file_header(version, big_mdat):
    if version:
        body = struct.pack(">B3xQQIQ", 1, 0, 0, 1000, 90500)
    else:
        body = struct.pack(">B3xIIII", 0, 0, 0, 1000, 90500)
    body += b"\0" * 40
    mvhd = struct.pack(">I4s", len(body) + 8, b"mvhd") + body
    mdat = (struct.pack(">I4sQ", 1, b"mdat", 116) if big_mdat else struct.pack(">I4s", 108, b"mdat")) + b"\0" * 100
    data = struct.pack(">I4s", 16, b"ftyp") + b"\0" * 8 + mdat + struct.pack(">I4s", len(mvhd) + 8, b"moov") + mvhd
    assert xs.mp4_duration_ms(lambda o, n: data[o:o + n], len(data)) == 90500


def test_titles_say_which_session():
    groups = xs.group_sessions(WED, lambda c: xs.duration_ms(None, c))
    titles = [x.make_title(k, [c["name"] for c in v]) for k, v in groups.items()]
    base = "Football Session in Leicester | Wednesday 23 Dec 2026 | FFA Leicester"
    assert titles == [f"{base} | 7pm | FOLLOWcam", f"{base} | 8pm | FOLLOWcam"]


def test_concat_picks_the_scanners_clips(tmp_path, monkeypatch):
    monkeypatch.setattr(x, "DB_PATH", tmp_path / "a.db")
    con = x.init_db()
    assert x.pick_clips(None, con, WED, SECOND) == WED[2:]
    assert x.pick_clips(None, con, WED, "2026-12-23-20") == WED[2:4]  # by hand, as before
    assert x.pick_clips(None, con, WED, "2026-12-23") == WED


def test_redo_uses_clips_already_in_a_video(tmp_path, monkeypatch):
    monkeypatch.setattr(x, "DB_PATH", tmp_path / "a.db")
    con = x.init_db()
    # uploaded without the 8:45 clip, then all three put back in Inbox
    x.mark_uploaded(con, SECOND, "s", "YT", 2, [WED[2]["name"], WED[4]["name"]])
    assert x.pick_clips(None, con, WED[2:], SECOND) == []
    assert x.pick_clips(None, con, WED[2:], SECOND, redo=True) == WED[2:]


def test_records_from_a_parallel_upload_are_kept(tmp_path, monkeypatch):
    monkeypatch.setattr(x, "DB_PATH", tmp_path / "a.db")
    con = x.init_db()
    monkeypatch.setattr(x, "DB_PATH", tmp_path / "b.db")
    other = x.init_db()
    x.mark_uploaded(con, FIRST, "f", "YT1", 2, ["one"])
    x.mark_uploaded(other, SECOND, "s", "YT2", 3, ["two"])
    x.merge_db_file(con, tmp_path / "b.db")
    assert {r[0] for r in con.execute("SELECT youtube_id FROM xbotgo_uploads")} == {"YT1", "YT2"}
    assert {r[0] for r in con.execute("SELECT name FROM uploaded_clips")} == {"one", "two"}


@pytest.fixture
def scanner(tmp_path, monkeypatch):
    monkeypatch.setattr(scan, "DB_PATH", tmp_path / "xbotgo.db")
    monkeypatch.setattr(scan, "get_drive_service", lambda: None)
    monkeypatch.setattr(scan, "get_xbotgo_root", lambda d: "r")
    monkeypatch.setattr(scan, "find_or_create_folder", lambda d, n, p: "i")
    sent, inbox = [], []
    monkeypatch.setattr(scan, "list_inbox_clips", lambda d, i: list(inbox))
    monkeypatch.setattr(scan, "dispatch_concat", sent.append)

    def age(minutes=61):
        con = sqlite3.connect(tmp_path / "xbotgo.db")
        con.execute("UPDATE scan_state SET last_seen=?",
                    ((datetime.now(timezone.utc) - timedelta(minutes=minutes)).isoformat(),))
        con.commit()
    return inbox, sent, age


def test_scanner_sends_each_session_once_the_day_is_quiet(scanner):
    inbox, sent, age = scanner
    inbox[:] = [WED[4], WED[0], WED[1]]  # the last clip landed first
    scan.run()
    age()
    inbox[:] = WED
    scan.run()
    assert sent == []  # more clips arrived: wait again
    age()
    scan.run()
    assert sent == [FIRST, SECOND]


def test_scanner_ignores_clips_already_in_a_video(scanner, monkeypatch):
    inbox, sent, age = scanner
    con = scan.init_db()
    con.executemany("INSERT INTO uploaded_clips VALUES (?,?)", [(c["name"], FIRST) for c in WED[:2]])
    con.commit()
    inbox[:] = WED[1:2]  # its delete failed
    scan.run()
    age()
    scan.run()
    assert sent == []
