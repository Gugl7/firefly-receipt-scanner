import os
import sys
import tempfile
import time

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from app.queue_inbox import (
    list_queued_receipts,
    remove_queued_file_for_batch_item,
    save_batch_queue_sources,
    summarize_queue,
)


def test_queue_discovery_and_summary():
    print("Testing generalized multi-source queue discovery and summary...")
    with tempfile.TemporaryDirectory() as qdir:
        # Create subfolders for multiple pollers + root inbox + ignored files/dirs
        os.makedirs(os.path.join(qdir, "lidl"))
        os.makedirs(os.path.join(qdir, "dm"))
        os.makedirs(os.path.join(qdir, "action"))
        os.makedirs(os.path.join(qdir, "_processed"))
        os.makedirs(os.path.join(qdir, ".hidden"))

        f1 = os.path.join(qdir, "lidl", "2026-12-14_lidl.pdf")
        f2 = os.path.join(qdir, "dm", "2026-12-15_dm.pdf")
        f3 = os.path.join(qdir, "manual_drop.jpg")
        ignored_txt = os.path.join(qdir, "lidl", "notes.txt")
        ignored_tmp = os.path.join(qdir, "lidl", ".inprogress.pdf")
        ignored_dir_file = os.path.join(qdir, "_processed", "old.pdf")

        for idx, path in enumerate([f1, f2, f3, ignored_txt, ignored_tmp, ignored_dir_file]):
            with open(path, "wb") as f:
                f.write(b"dummy")
            os.utime(path, (1700000000 + idx * 10, 1700000000 + idx * 10))

        summary = summarize_queue(qdir)
        assert summary["total"] == 3, f"Expected 3, got {summary}"
        assert summary["by_source"] == {"dm": 1, "inbox": 1, "lidl": 1}, f"Got {summary['by_source']}"
        assert [it["filename"] for it in summary["items"]] == [
            "2026-12-14_lidl.pdf",
            "2026-12-15_dm.pdf",
            "manual_drop.jpg",
        ]

        # Filter by source
        lidl_only = list_queued_receipts(qdir, source_filter="lidl")
        assert len(lidl_only) == 1 and lidl_only[0]["source"] == "lidl"

        dm_only = list_queued_receipts(qdir, source_filter="DM")
        assert len(dm_only) == 1 and dm_only[0]["source"] == "dm"

    print("Queue discovery and summary tests passed!")


def test_queue_removal_and_traversal_guard():
    print("Testing batch item queue removal and path traversal guard...")
    with tempfile.TemporaryDirectory() as root:
        qdir = os.path.join(root, "queue")
        bdir = os.path.join(root, "batch")
        outside = os.path.join(root, "outside.pdf")
        os.makedirs(os.path.join(qdir, "lidl"))
        os.makedirs(bdir)

        inside = os.path.join(qdir, "lidl", "receipt.pdf")
        with open(inside, "wb") as f:
            f.write(b"%PDF-1.4")
        with open(outside, "wb") as f:
            f.write(b"%PDF-1.4")

        save_batch_queue_sources(bdir, {"0": inside, "1": outside})

        # Item 0 inside queue_dir is deleted
        assert remove_queued_file_for_batch_item(bdir, 0, qdir) is True
        assert not os.path.exists(inside)

        # Item 1 outside queue_dir is refused and preserved
        assert remove_queued_file_for_batch_item(bdir, 1, qdir) is False
        assert os.path.exists(outside)

    print("Queue removal and traversal guard tests passed!")


if __name__ == "__main__":
    test_queue_discovery_and_summary()
    test_queue_removal_and_traversal_guard()
    print("\nAll queue inbox tests passed successfully!")
