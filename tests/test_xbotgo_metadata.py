import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

import xbotgo_concat as x  # noqa: E402


def test_title_matches_gopro_wording():
    assert x.make_title("2026-06-19-18", ["2026-06-19-18-13-01_1.mp4"]) == (
        "Football Session in Leicester | Friday 19 Jun 2026 | FFA Leicester | 6pm | FOLLOWcam"
    )
    assert x.make_title("2026-06-19").endswith("| FFA Leicester | FOLLOWcam")


def test_description_carries_first_clip_start_in_utc():
    clips = ["2026-06-19-18-33-01_2.mp4", "Copy of 2026-06-19-18-13-01_1.mp4"]
    d = x.make_description("2026-06-19-18", clips)
    assert d.endswith("FFA_EFFECTIVE_AT:2026-06-19T17:13:01Z")  # BST is UTC+1
    assert "officialffa.co.uk/book" in d
    assert "Monday League" not in d


def test_no_tags_when_clip_names_are_unreadable():
    assert "FFA_EFFECTIVE_AT" not in x.make_description("2026-06-19", ["clip.mp4"])
