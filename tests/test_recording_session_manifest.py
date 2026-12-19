import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from oev.recording_session_manifest import (  # noqa: E402
    create_manifest,
    update_status,
    validate_manifest,
    verify_source_files,
    write_manifest,
)


def make_manifest(tmp_path):
    left = tmp_path / "left.mp4"
    right = tmp_path / "right.mp4"
    left.write_bytes(b"left source")
    right.write_bytes(b"right source")
    metadata = {
        "width": 3840,
        "height": 2160,
        "frame_rate": 60,
        "codec": "h264",
        "bitrate_bps": 80_000_000,
    }
    return left, right, create_manifest(
        session_id="session-20261219-001",
        left_path=left,
        right_path=right,
        started_at="2026-12-19T18:00:00Z",
        ended_at="2026-12-19T19:30:00Z",
        left_camera_id="camera-left",
        right_camera_id="camera-right",
        calibration_profile="ffa-pitch-v1",
        calibration_version="2026-12-19",
        left_metadata=metadata,
        right_metadata=metadata,
    )


def test_create_manifest_has_all_required_contract_fields(tmp_path):
    _, _, manifest = make_manifest(tmp_path)
    validate_manifest(manifest)
    assert manifest["schema_version"] == "1.0"
    assert manifest["sources"]["left"]["camera_id"] == "camera-left"
    assert manifest["sources"]["right"]["camera_id"] == "camera-right"
    assert manifest["status"] == {"upload": "pending", "processing": "pending"}
    assert len(manifest["sources"]["left"]["checksum"]["sha256"]) == 64


def test_write_and_verify_round_trip(tmp_path):
    left, right, manifest = make_manifest(tmp_path)
    path = tmp_path / "session.json"
    write_manifest(manifest, path)
    loaded = json.loads(path.read_text(encoding="utf-8"))
    assert verify_source_files(loaded, tmp_path) == []
    assert left.is_file()
    assert right.is_file()


def test_verify_reports_size_and_checksum_mismatch(tmp_path):
    _, _, manifest = make_manifest(tmp_path)
    left = tmp_path / "left.mp4"
    left.write_bytes(b"changed")
    manifest["sources"]["left"]["file_size_bytes"] += 1
    errors = verify_source_files(manifest, tmp_path)
    assert any("file size mismatch" in error for error in errors)
    assert any("sha256 mismatch" in error for error in errors)


def test_update_status_preserves_manifest(tmp_path):
    _, _, manifest = make_manifest(tmp_path)
    updated = update_status(manifest, upload="uploaded", processing="queued")
    assert updated["session_id"] == manifest["session_id"]
    assert updated["status"] == {"upload": "uploaded", "processing": "queued"}
    assert manifest["status"]["upload"] == "pending"


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("upload", "complete"),
        ("processing", "running-now"),
    ],
)
def test_update_status_rejects_unknown_status(tmp_path, field, value):
    _, _, manifest = make_manifest(tmp_path)
    kwargs = {field: value}
    with pytest.raises(ValueError):
        update_status(manifest, **kwargs)


def test_validation_rejects_missing_fields_and_duplicate_cameras(tmp_path):
    _, _, manifest = make_manifest(tmp_path)
    manifest.pop("session_id")
    with pytest.raises(ValueError, match="session_id"):
        validate_manifest(manifest)

    _, _, manifest = make_manifest(tmp_path)
    manifest["sources"]["right"]["camera_id"] = "camera-left"
    with pytest.raises(ValueError, match="distinct"):
        validate_manifest(manifest)


def test_validation_rejects_duplicate_source_filenames(tmp_path):
    _, _, manifest = make_manifest(tmp_path)
    manifest["sources"]["right"]["filename"] = "left.mp4"
    with pytest.raises(ValueError, match="filenames"):
        validate_manifest(manifest)


def test_validation_rejects_invalid_numbers_order_and_filename(tmp_path):
    _, _, manifest = make_manifest(tmp_path)
    manifest["sources"]["left"]["frame_rate"] = True
    with pytest.raises(ValueError, match="frame_rate"):
        validate_manifest(manifest)

    _, _, manifest = make_manifest(tmp_path)
    manifest["capture"]["ended_at"] = "2026-12-19T17:59:59Z"
    with pytest.raises(ValueError, match="ended_at"):
        validate_manifest(manifest)

    _, _, manifest = make_manifest(tmp_path)
    manifest["sources"]["left"]["filename"] = "../left.mp4"
    with pytest.raises(ValueError, match="plain filename"):
        validate_manifest(manifest)


def test_validation_rejects_non_object_root_extra_fields_and_space_timestamp(tmp_path):
    with pytest.raises(ValueError, match="JSON object"):
        validate_manifest(42)

    _, _, manifest = make_manifest(tmp_path)
    manifest["unexpected"] = True
    with pytest.raises(ValueError, match="unexpected manifest fields"):
        validate_manifest(manifest)

    _, _, manifest = make_manifest(tmp_path)
    manifest["capture"]["started_at"] = "2026-12-19 18:00:00Z"
    with pytest.raises(ValueError, match="ISO-8601"):
        validate_manifest(manifest)


def test_schema_is_valid_json_and_declares_issue_fields(tmp_path):
    schema_path = Path(__file__).resolve().parent.parent / "oev" / "recording-session-manifest.schema.json"
    schema = json.loads(schema_path.read_text(encoding="utf-8"))
    assert schema["properties"]["sources"]["required"] == ["left", "right"]
    assert "started_at" in schema["properties"]["capture"]["required"]
    assert "ended_at" in schema["properties"]["capture"]["required"]


def test_generated_manifest_conforms_to_json_schema(tmp_path):
    jsonschema = pytest.importorskip("jsonschema")
    schema_path = (
        Path(__file__).resolve().parent.parent
        / "oev"
        / "recording-session-manifest.schema.json"
    )
    schema = json.loads(schema_path.read_text(encoding="utf-8"))
    _, _, manifest = make_manifest(tmp_path)
    jsonschema.Draft202012Validator(schema).validate(manifest)
