"""
Generalized Receipt Queue / Inbox discovery and cleanup.

Any external poller or automation (lidl-poller, dm, action, revolut, n8n, etc.)
can drop receipt files (.pdf, .jpg, .jpeg, .png, .webp) into RECEIPT_QUEUE_DIR
either directly or inside a source-named subfolder (e.g. /data/queue/lidl/,
/data/queue/dm/, /data/queue/action/, /data/queue/revolut/).
"""

import json
import os
from typing import Any

SUPPORTED_QUEUE_EXTENSIONS = {".pdf", ".jpg", ".jpeg", ".png", ".webp"}
QUEUE_SOURCES_FILENAME = "queue_sources.json"


def _is_supported_receipt_file(filename: str) -> bool:
    if not filename or filename.startswith(".") or filename.startswith("_"):
        return False
    ext = os.path.splitext(filename)[1].lower()
    return ext in SUPPORTED_QUEUE_EXTENSIONS


def list_queued_receipts(
    queue_dir: str | None,
    source_filter: str | None = None,
) -> list[dict[str, Any]]:
    """
    List pending receipt files in `queue_dir` (root + 1-level source subfolders).
    Sorted oldest-first by mtime, then filename.
    """
    if not queue_dir or not os.path.isdir(queue_dir):
        return []

    norm_filter = source_filter.strip().lower() if source_filter and source_filter.strip() else None
    items: list[dict[str, Any]] = []

    try:
        entries = list(os.scandir(queue_dir))
    except OSError:
        return []

    for entry in entries:
        name = entry.name
        if name.startswith(".") or name.startswith("_"):
            continue

        if entry.is_file():
            if not _is_supported_receipt_file(name):
                continue
            source = "inbox"
            if norm_filter and source != norm_filter:
                continue
            try:
                st = entry.stat()
            except OSError:
                continue
            items.append(
                {
                    "path": os.path.abspath(entry.path),
                    "filename": name,
                    "source": source,
                    "size": st.st_size,
                    "mtime": st.st_mtime,
                }
            )
        elif entry.is_dir():
            source = name.strip()
            if norm_filter and source.lower() != norm_filter:
                continue
            try:
                sub_entries = list(os.scandir(entry.path))
            except OSError:
                continue
            for sub in sub_entries:
                if not sub.is_file() or not _is_supported_receipt_file(sub.name):
                    continue
                try:
                    st = sub.stat()
                except OSError:
                    continue
                items.append(
                    {
                        "path": os.path.abspath(sub.path),
                        "filename": sub.name,
                        "source": source,
                        "size": st.st_size,
                        "mtime": st.st_mtime,
                    }
                )

    items.sort(key=lambda x: (x["mtime"], x["filename"]))
    return items


def summarize_queue(queue_dir: str | None) -> dict[str, Any]:
    """Return total queued count and per-source counts for the upload UI."""
    items = list_queued_receipts(queue_dir)
    by_source: dict[str, int] = {}
    for item in items:
        src = item["source"]
        by_source[src] = by_source.get(src, 0) + 1
    return {
        "total": len(items),
        "by_source": dict(sorted(by_source.items(), key=lambda kv: kv[0].lower())),
        "items": items,
    }


def save_batch_queue_sources(batch_dir: str, mapping: dict[str, str]) -> None:
    """Persist batch index -> queued file path mapping inside a batch directory."""
    if not mapping:
        return
    path = os.path.join(batch_dir, QUEUE_SOURCES_FILENAME)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(mapping, f)


def remove_queued_file_for_batch_item(
    batch_dir: str,
    index: int,
    queue_dir: str | None,
) -> bool:
    """
    Remove the original queued file associated with `index` in `batch_dir`
    once that receipt has been submitted or skipped.
    """
    if not batch_dir or not queue_dir:
        return False

    map_path = os.path.join(batch_dir, QUEUE_SOURCES_FILENAME)
    if not os.path.exists(map_path):
        return False

    try:
        with open(map_path, "r", encoding="utf-8") as f:
            mapping = json.load(f)
    except Exception:
        return False

    target = mapping.get(str(index))
    if not target:
        return False

    # Path traversal guard: only ever delete files strictly inside queue_dir
    real_queue = os.path.realpath(queue_dir)
    real_target = os.path.realpath(target)
    if not (real_target == real_queue or real_target.startswith(real_queue + os.sep)):
        print(f"Refusing to delete queued file outside queue dir: {target}")
        return False

    if os.path.isfile(real_target):
        try:
            os.remove(real_target)
            print(f"Removed processed queued receipt: {real_target}")
            return True
        except OSError as e:
            print(f"Warning: Could not remove queued receipt {real_target}: {e}")
    return False
