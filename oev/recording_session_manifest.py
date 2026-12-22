"""Create, validate, update, and verify OEV recording session manifests."""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import re
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Mapping


SCHEMA_VERSION = "1.0"
UPLOAD_STATUSES = {"pending", "uploading", "uploaded", "failed", "cancelled"}
PROCESSING_STATUSES = {"pending", "queued", "running", "completed", "failed", "cancelled"}


def utc_timestamp() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _source_metadata(
    path: Path,
    *,
    filename: str,
    camera_id: str,
    width: int,
    height: int,
    frame_rate: float,
    codec: str,
    bitrate_bps: int,
) -> dict[str, Any]:
    return {
        "filename": filename,
        "camera_id": camera_id,
        "resolution": {"width": width, "height": height},
        "frame_rate": frame_rate,
        "codec": codec,
        "bitrate_bps": bitrate_bps,
        "file_size_bytes": path.stat().st_size,
        "checksum": {"algorithm": "sha256", "sha256": sha256_file(path)},
    }


def create_manifest(
    *,
    session_id: str,
    left_path: Path,
    right_path: Path,
    started_at: str,
    ended_at: str,
    left_camera_id: str,
    right_camera_id: str,
    calibration_profile: str,
    calibration_version: str,
    left_metadata: Mapping[str, Any],
    right_metadata: Mapping[str, Any],
    upload_status: str = "pending",
    processing_status: str = "pending",
) -> dict[str, Any]:
    if upload_status not in UPLOAD_STATUSES:
        raise ValueError(f"invalid upload status: {upload_status}")
    if processing_status not in PROCESSING_STATUSES:
        raise ValueError(f"invalid processing status: {processing_status}")

    manifest = {
        "schema_version": SCHEMA_VERSION,
        "session_id": session_id,
        "capture": {"started_at": started_at, "ended_at": ended_at},
        "calibration": {
            "profile": calibration_profile,
            "version": calibration_version,
        },
        "sources": {
            "left": _source_metadata(
                left_path,
                filename=left_metadata.get("filename", left_path.name),
                camera_id=left_camera_id,
                **{key: left_metadata[key] for key in (
                    "width", "height", "frame_rate", "codec", "bitrate_bps"
                )},
            ),
            "right": _source_metadata(
                right_path,
                filename=right_metadata.get("filename", right_path.name),
                camera_id=right_camera_id,
                **{key: right_metadata[key] for key in (
                    "width", "height", "frame_rate", "codec", "bitrate_bps"
                )},
            ),
        },
        "status": {
            "upload": upload_status,
            "processing": processing_status,
        },
    }
    validate_manifest(manifest)
    return manifest


def write_manifest(manifest: Mapping[str, Any], path: Path) -> None:
    validate_manifest(manifest)
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(
        mode="w",
        encoding="utf-8",
        dir=path.parent,
        prefix=path.name + ".",
        suffix=".tmp",
        delete=False,
    ) as handle:
        handle.write(json.dumps(manifest, indent=2) + "\n")
        temporary_path = Path(handle.name)
    try:
        temporary_path.replace(path)
    except BaseException:
        temporary_path.unlink(missing_ok=True)
        raise


def update_status(
    manifest: Mapping[str, Any],
    *,
    upload: str | None = None,
    processing: str | None = None,
) -> dict[str, Any]:
    updated = json.loads(json.dumps(manifest))
    if upload is not None:
        if upload not in UPLOAD_STATUSES:
            raise ValueError(f"invalid upload status: {upload}")
        updated["status"]["upload"] = upload
    if processing is not None:
        if processing not in PROCESSING_STATUSES:
            raise ValueError(f"invalid processing status: {processing}")
        updated["status"]["processing"] = processing
    validate_manifest(updated)
    return updated


def validate_manifest(manifest: Mapping[str, Any]) -> None:
    if not isinstance(manifest, dict):
        raise ValueError("manifest root must be a JSON object")
    required = {
        "schema_version",
        "session_id",
        "capture",
        "calibration",
        "sources",
        "status",
    }
    missing = required - set(manifest)
    if missing:
        raise ValueError("missing manifest fields: " + ", ".join(sorted(missing)))
    extra = set(manifest) - required
    if extra:
        raise ValueError("unexpected manifest fields: " + ", ".join(sorted(extra)))
    if manifest["schema_version"] != SCHEMA_VERSION:
        raise ValueError("unsupported schema_version")

    session_id = manifest["session_id"]
    if not isinstance(session_id, str) or not session_id or any(ch.isspace() for ch in session_id):
        raise ValueError("session_id must be a non-empty string without whitespace")

    capture = manifest["capture"]
    if not isinstance(capture, dict) or "started_at" not in capture or "ended_at" not in capture:
        raise ValueError("capture.started_at and capture.ended_at are required")
    if set(capture) - {"started_at", "ended_at"}:
        raise ValueError("capture contains unexpected fields")
    started_at = _validate_timestamp(capture["started_at"], "capture.started_at")
    ended_at = _validate_timestamp(capture["ended_at"], "capture.ended_at")
    if ended_at < started_at:
        raise ValueError("capture.ended_at must not be earlier than capture.started_at")

    calibration = manifest["calibration"]
    if not isinstance(calibration, dict):
        raise ValueError("calibration must be an object")
    if set(calibration) - {"profile", "version"}:
        raise ValueError("calibration contains unexpected fields")
    for field in ("profile", "version"):
        if not isinstance(calibration.get(field), str) or not calibration[field]:
            raise ValueError(f"calibration.{field} must be a non-empty string")

    sources = manifest["sources"]
    if not isinstance(sources, dict) or set(("left", "right")) - set(sources):
        raise ValueError("sources.left and sources.right are required")
    if set(sources) - {"left", "right"}:
        raise ValueError("sources contains unexpected fields")

    camera_ids: set[str] = set()
    for side in ("left", "right"):
        source = sources[side]
        if not isinstance(source, dict):
            raise ValueError(f"sources.{side} must be an object")
        source_fields = {
            "filename",
            "camera_id",
            "resolution",
            "frame_rate",
            "codec",
            "bitrate_bps",
            "file_size_bytes",
            "checksum",
        }
        extra_source_fields = set(source) - source_fields
        if extra_source_fields:
            raise ValueError(
                f"sources.{side} contains unexpected fields: "
                + ", ".join(sorted(extra_source_fields))
            )
        for field in (
            "filename",
            "camera_id",
            "frame_rate",
            "codec",
            "bitrate_bps",
            "file_size_bytes",
        ):
            if field not in source:
                raise ValueError(f"sources.{side}.{field} is required")
        if not isinstance(source["filename"], str) or not source["filename"]:
            raise ValueError(f"sources.{side}.filename must be a non-empty string")
        if (
            "/" in source["filename"]
            or "\\" in source["filename"]
            or source["filename"] in {".", ".."}
        ):
            raise ValueError(f"sources.{side}.filename must be a plain filename")
        if not isinstance(source["camera_id"], str) or not source["camera_id"]:
            raise ValueError(f"sources.{side}.camera_id must be a non-empty string")
        camera_ids.add(source["camera_id"])
        if (
            isinstance(source["frame_rate"], bool)
            or not isinstance(source["frame_rate"], (int, float))
            or not math.isfinite(source["frame_rate"])
            or source["frame_rate"] <= 0
        ):
            raise ValueError(f"sources.{side}.frame_rate must be positive")
        if not isinstance(source["codec"], str) or not source["codec"]:
            raise ValueError(f"sources.{side}.codec must be a non-empty string")
        if (
            isinstance(source["bitrate_bps"], bool)
            or not isinstance(source["bitrate_bps"], int)
            or source["bitrate_bps"] < 0
        ):
            raise ValueError(f"sources.{side}.bitrate_bps must be a non-negative integer")
        if (
            isinstance(source["file_size_bytes"], bool)
            or not isinstance(source["file_size_bytes"], int)
            or source["file_size_bytes"] < 0
        ):
            raise ValueError(f"sources.{side}.file_size_bytes must be a non-negative integer")

        resolution = source.get("resolution")
        if not isinstance(resolution, dict):
            raise ValueError(f"sources.{side}.resolution must be an object")
        if set(resolution) - {"width", "height"}:
            raise ValueError(f"sources.{side}.resolution contains unexpected fields")
        for field in ("width", "height"):
            if (
                isinstance(resolution.get(field), bool)
                or not isinstance(resolution.get(field), int)
                or resolution[field] < 1
            ):
                raise ValueError(f"sources.{side}.resolution.{field} must be positive")

        checksum = source.get("checksum")
        if not isinstance(checksum, dict):
            raise ValueError(f"sources.{side}.checksum must be an object")
        if set(checksum) - {"algorithm", "sha256"}:
            raise ValueError(f"sources.{side}.checksum contains unexpected fields")
        if checksum.get("algorithm") != "sha256":
            raise ValueError(f"sources.{side}.checksum.algorithm must be sha256")
        sha256 = checksum.get("sha256")
        if not isinstance(sha256, str) or len(sha256) != 64:
            raise ValueError(f"sources.{side}.checksum.sha256 must be 64 hexadecimal characters")
        if any(ch not in "0123456789abcdef" for ch in sha256):
            raise ValueError(f"sources.{side}.checksum.sha256 must be lowercase hexadecimal")

    if len(camera_ids) != 2:
        raise ValueError("left and right camera_id values must be distinct")
    if sources["left"]["filename"] == sources["right"]["filename"]:
        raise ValueError("left and right source filenames must be distinct")

    status = manifest["status"]
    if not isinstance(status, dict):
        raise ValueError("status must be an object")
    if set(status) - {"upload", "processing"}:
        raise ValueError("status contains unexpected fields")
    if status.get("upload") not in UPLOAD_STATUSES:
        raise ValueError("invalid upload status")
    if status.get("processing") not in PROCESSING_STATUSES:
        raise ValueError("invalid processing status")


def _validate_timestamp(value: Any, field: str) -> datetime:
    if not isinstance(value, str):
        raise ValueError(f"{field} must be an ISO-8601 timestamp")
    if not re.fullmatch(
        r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2})",
        value,
    ):
        raise ValueError(f"{field} must be an ISO-8601 timestamp")
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise ValueError(f"{field} must be an ISO-8601 timestamp") from exc
    if parsed.tzinfo is None:
        raise ValueError(f"{field} must include a timezone")
    return parsed


def verify_source_files(manifest: Mapping[str, Any], base_dir: Path) -> list[str]:
    validate_manifest(manifest)
    errors: list[str] = []
    for side in ("left", "right"):
        source = manifest["sources"][side]
        path = base_dir / source["filename"]
        if not path.is_file():
            errors.append(f"{side}: missing file: {path}")
            continue
        actual_size = path.stat().st_size
        if actual_size != source["file_size_bytes"]:
            errors.append(
                f"{side}: file size mismatch: manifest={source['file_size_bytes']} actual={actual_size}"
            )
        actual_sha256 = sha256_file(path)
        if actual_sha256 != source["checksum"]["sha256"]:
            errors.append(
                f"{side}: sha256 mismatch: manifest={source['checksum']['sha256']} actual={actual_sha256}"
            )
    return errors


def load_manifest(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="OEV recording session manifest tool")
    subparsers = parser.add_subparsers(dest="command", required=True)

    validate_parser = subparsers.add_parser("validate", help="validate manifest structure")
    validate_parser.add_argument("manifest", type=Path)

    verify_parser = subparsers.add_parser("verify", help="verify source files and checksums")
    verify_parser.add_argument("manifest", type=Path)
    verify_parser.add_argument("--base-dir", type=Path, default=Path("."))
    return parser


def main(argv: Iterable[str] | None = None) -> int:
    args = _parser().parse_args(list(argv) if argv is not None else None)
    try:
        manifest = load_manifest(args.manifest)
        validate_manifest(manifest)
        if args.command == "verify":
            errors = verify_source_files(manifest, args.base_dir)
            if errors:
                print("\n".join(errors), file=sys.stderr)
                return 1
            print("verified: left and right source files match manifest")
        else:
            print("manifest valid")
        return 0
    except (FileNotFoundError, json.JSONDecodeError, ValueError, KeyError) as exc:
        print(f"manifest error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
