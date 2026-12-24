"""Pure decision logic for the GoPro scan. No network, no GitHub, no uploads.

Mirrors the "Scan GoPro for new videos" step in
.github/workflows/gopro-scanner.yml. While both run side by side, keep the
thresholds and ordering here identical to that step.
"""
from datetime import datetime

HIGH_CONFIDENCE_SIZE = 15 * 1024 ** 3   # 15 GB: 4K, clearly complete
MIN_TRACK_SIZE = 1 * 1024 ** 3          # below this it is still recording
STABLE_WAIT_SECONDS = 60 * 60           # smaller files must hold their size this long


def decide(items, tracker, queued_ids, describe, now):
    """Return (ready_items, new_tracker, notes).

    items: GoPro media dicts. tracker: {media_id: {...}} from the last run.
    queued_ids: ids already queued. describe(item) -> (reasons, summary).
    """
    tracker = dict(tracker)
    ready, notes, seen = [], [], set()

    for item in items:
        mid = item.get("id", "")
        name = item.get("filename", "")
        size = int(item.get("file_size", 0) or 0)
        seen.add(mid)

        reasons, _ = describe(item)
        if reasons:
            notes.append(("skip", name, "; ".join(reasons)))
            tracker.pop(mid, None)
            continue
        if mid in queued_ids:
            notes.append(("queued", name, "already queued"))
            tracker.pop(mid, None)
            continue
        if size >= HIGH_CONFIDENCE_SIZE:
            notes.append(("ready", name, "15 GB or larger"))
            ready.append(item)
            tracker.pop(mid, None)
            continue
        if size < MIN_TRACK_SIZE:
            notes.append(("skip", name, "under 1 GB, still recording"))
            tracker.pop(mid, None)
            continue

        prev = tracker.get(mid)
        if prev is None or prev["file_size"] != size:
            notes.append(("wait", name, "first seen" if prev is None else "size changed, timer reset"))
            tracker[mid] = {
                "filename": name,
                "file_size": size,
                "captured_at": item.get("captured_at", ""),
                "first_seen": now.isoformat(),
            }
            continue

        elapsed = (now - datetime.fromisoformat(prev["first_seen"])).total_seconds()
        if elapsed >= STABLE_WAIT_SECONDS:
            notes.append(("ready", name, f"size stable for {elapsed / 60:.0f} min"))
            ready.append(item)
            tracker.pop(mid)
        else:
            notes.append(("wait", name, f"stable, {(STABLE_WAIT_SECONDS - elapsed) / 60:.0f} min left"))

    for mid in list(tracker):
        if mid not in seen:
            del tracker[mid]
    return ready, tracker, notes


def compare(records, ready, live_queue, uploaded, now, started_at):
    """Fold one run into the side-by-side record {media_id: {...}}.

    Notes when this scanner first called a file ready, and when the live
    GitHub scanner queued it or it was uploaded. uploaded: {media_id:
    (filename, uploaded_at)}. Uploads after started_at are recorded even if
    their queue entry came and went between two runs.
    """
    stamp = now.isoformat(timespec="seconds")
    for item in ready:
        rec = records.setdefault(item["id"], {"filename": item.get("filename", "")})
        rec.setdefault("railway_ready_at", stamp)
    for q in live_queue:
        rec = records.setdefault(q["media_id"], {"filename": q.get("filename", "")})
        rec.setdefault("live_queued_at", q.get("queued_at") or stamp)
    for mid, (name, when) in uploaded.items():
        when = when or ""
        if mid in records or when > started_at:
            records.setdefault(mid, {"filename": name or ""}).setdefault("uploaded_at", when)
    return records


def verdict(rec):
    if rec.get("railway_ready_at") and (rec.get("live_queued_at") or rec.get("uploaded_at")):
        return "both"
    if rec.get("railway_ready_at"):
        return "railway only so far"
    return "live only so far"
