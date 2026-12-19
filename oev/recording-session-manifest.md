# OEV recording session manifest

Use `recording-session-manifest.schema.json` for the version 1.0 contract.

An uploader (#38) creates one manifest per recording session, then updates
`status.upload` as transfer progresses. A stitch trigger (#41) must validate the
manifest and verify both source files before dispatching. Future recovery tools
can query `status` and the per-source upload state persisted in the same
manifest.

The manifest records a left/right source pair, camera identifiers, capture
times, media metadata, calibration, file sizes and SHA-256 checksums, plus upload
and processing status.

## Commands

```bash
python3 oev/recording_session_manifest.py validate session-manifest.json
python3 oev/recording_session_manifest.py verify session-manifest.json --base-dir /path/to/session
```

The Python helper calculates SHA-256 checksums and file sizes, validates the
required structure, updates upload/processing statuses, and verifies both source
files. It does not upload or dispatch paid infrastructure.
