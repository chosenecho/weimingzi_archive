from __future__ import annotations

from hashlib import sha256
import json
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest.mock import patch

from scripts.archive_v2 import ArchiveStore, ArchiveV2Error
from scripts.archive_v2.release import (
    RELEASE_MANIFEST,
    apply_release,
    compare_stores,
    pack_base_release,
    publish_public_delta,
    record_base_release,
    scan_public_store,
    verify_release,
)
from scripts.archive_v2.snapshot import (
    build_public_store,
    create_snapshot,
    verify_snapshot,
)
from scripts.archive_v2.store import quarantine_unreferenced_objects


def digest(path: Path) -> str:
    return sha256(path.read_bytes()).hexdigest()


class ArchiveV2SafetyTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.store = ArchiveStore.initialize(self.root / "store")
        self.source = self.root / "source"
        self.source.mkdir()
        (self.source / "note.txt").write_text("content", encoding="utf-8")
        self.store.ingest_tree(
            self.source,
            platform="bilibili",
            target_id="bili_test",
            delivery_key="base",
            sequence=0,
            observed_at="2026-01-01T00:00:00+00:00",
        )

    def tearDown(self) -> None:
        self.temp.cleanup()

    def test_read_only_checks_do_not_change_a_snapshot(self) -> None:
        snapshot = create_snapshot(
            self.store,
            self.root / "snapshot",
            created_at="2026-01-02T00:00:00+00:00",
        )
        before = {
            path.relative_to(snapshot).as_posix(): digest(path)
            for path in snapshot.rglob("*")
            if path.is_file()
        }
        reopened = ArchiveStore(snapshot)
        reopened.stats()
        reopened.search("content")
        reopened.verify_objects()
        verify_snapshot(snapshot)
        after = {
            path.relative_to(snapshot).as_posix(): digest(path)
            for path in snapshot.rglob("*")
            if path.is_file()
        }
        self.assertEqual(after, before)
        self.assertFalse((snapshot / ".write.lock").exists())

    def test_failed_ingest_removes_only_new_untracked_objects(self) -> None:
        existing_orphan = (
            self.store.root / "objects" / "aa" / ("a" * 64)
        )
        existing_orphan.parent.mkdir(parents=True, exist_ok=True)
        existing_orphan.write_bytes(b"existing evidence")
        (self.source / "new.txt").write_text("new bytes", encoding="utf-8")
        with patch.object(
            ArchiveStore,
            "_extract_delivery",
            side_effect=ArchiveV2Error("stop after copying"),
        ):
            with self.assertRaisesRegex(ArchiveV2Error, "stop after copying"):
                self.store.ingest_tree(
                    self.source,
                    platform="bilibili",
                    target_id="bili_test",
                    delivery_key="failed",
                    sequence=1,
                    observed_at="2026-01-02T00:00:00+00:00",
                )
        audit = self.store.object_audit()
        self.assertEqual(
            [item["relative_path"] for item in audit["orphans"]],
            [existing_orphan.relative_to(self.store.root).as_posix()],
        )

    def test_unreferenced_objects_are_quarantined_with_an_audit_report(self) -> None:
        orphan = (
            self.store.root / "objects" / "ff" / ("f" * 64)
        )
        orphan.parent.mkdir(parents=True, exist_ok=True)
        orphan.write_bytes(b"orphan bytes")
        audit = self.store.object_audit()
        self.assertEqual(len(audit["orphans"]), 1)
        self.assertTrue(
            any(
                failure.startswith("untracked:")
                for failure in self.store.verify_objects()["failures"]
            )
        )
        destination = self.root / "orphans"
        report = self.root / "orphan-report.json"
        result = quarantine_unreferenced_objects(
            self.store, destination, report
        )
        self.assertEqual(result["objects"][0]["status"], "quarantined")
        self.assertFalse(orphan.exists())
        moved = destination / "objects" / "ff" / ("f" * 64)
        self.assertEqual(moved.read_bytes(), b"orphan bytes")
        self.assertEqual(
            json.loads(report.read_text(encoding="utf-8"))["objects"][0][
                "actual_sha256"
            ],
            sha256(b"orphan bytes").hexdigest(),
        )
        self.assertEqual(self.store.verify_objects()["failures"], [])




class ArchiveV2ReleaseTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.source = self.root / "source"
        self.source.mkdir()
        self.private = ArchiveStore.initialize(self.root / "private")
        self.private_path = self.source / "video [BV1chain].info.json"
        self.private_value = {
            "id": "BV1chain",
            "title": "旧标题",
            "headers": {"Cookie": "SESSDATA=private"},
        }
        self.write_private()
        self.private.ingest_tree(
            self.source,
            platform="bilibili",
            target_id="bili_test",
            target_uid="42",
            delivery_key="private-1",
            sequence=0,
            observed_at="2026-01-01T00:00:00+00:00",
        )
        self.public, _ = build_public_store(
            self.private,
            self.root / "public",
            observed_at="2026-01-01T00:00:00+00:00",
        )
        # Repacking a base resets release numbers, not historical deliveries.
        with self.public.connection() as db:
            db.execute("UPDATE deliveries SET sequence=10000")
            db.commit()
        self.base_tag = "archive-v2-base-2026.01.01-2026.01.02"
        self.base = self.root / "base"
        pack_base_release(
            self.public,
            self.base,
            tag=self.base_tag,
            created_at="2026-01-02T00:00:00+00:00",
            preferred_part_bytes=256,
        )
        base_manifest = verify_release(self.base)["manifest"]
        self.assertTrue(
            any(
                item["offset"] > 0
                for asset in base_manifest["assets"]
                for item in asset["files"]
            )
        )
        record_base_release(self.public, self.base)

    def tearDown(self) -> None:
        self.temp.cleanup()

    def write_private(self) -> None:
        self.private_path.write_text(
            json.dumps(self.private_value, ensure_ascii=False),
            encoding="utf-8",
        )

    def change_private(self, title: str, sequence: int) -> None:
        self.private_value["title"] = title
        self.write_private()
        self.private.ingest_tree(
            self.source,
            platform="bilibili",
            target_id="bili_test",
            target_uid="42",
            delivery_key=f"private-{sequence + 1}",
            sequence=sequence,
            observed_at=f"2026-01-0{sequence + 2}T00:00:00+00:00",
        )

    def test_base_and_delta_restore_and_repeat_without_changes(self) -> None:
        first_secret_digest = next(
            row["sha256"]
            for row in self.private.current_file_versions()
            if row["role"] == "video_metadata"
        )
        self.change_private("新标题", 1)
        delta_tag = "archive-v2-delta-2026.01.01-2026.01.03"
        delta = self.root / "delta"
        published = publish_public_delta(
            self.private,
            self.public,
            delta,
            tag=delta_tag,
            base_tag=self.base_tag,
            parent_tag=self.base_tag,
            sequence=1,
            observed_at="2026-01-03T00:00:00+00:00",
            created_at="2026-01-03T00:00:00+00:00",
        )
        self.assertTrue(published["published"])
        manifest_bytes = (delta / RELEASE_MANIFEST).read_text(encoding="utf-8")
        self.assertEqual(json.loads(manifest_bytes)["operations"][0]["sequence"], 10001)
        self.assertNotIn("private_sha256", manifest_bytes)
        self.assertNotIn(first_secret_digest, manifest_bytes)
        restored = self.root / "restored"
        self.assertFalse(apply_release(restored, self.base)["unchanged"])
        self.assertFalse(apply_release(restored, delta)["unchanged"])
        comparison = compare_stores(self.public, ArchiveStore(restored))
        self.assertTrue(comparison["equal"], comparison["differences"])
        repeated_base = apply_release(restored, self.base)
        repeated_delta = apply_release(restored, delta)
        self.assertTrue(repeated_base["unchanged"])
        self.assertTrue(repeated_delta["unchanged"])
        self.assertTrue(compare_stores(self.public, ArchiveStore(restored))["equal"])
        self.assertEqual(scan_public_store(ArchiveStore(restored))["findings"], [])

    def test_repeat_restore_repairs_installed_unversioned_search(self):
        destination = self.root / "installed"
        apply_release(destination, self.base)
        store = ArchiveStore(destination)
        with store.connection() as db:
            db.execute("DELETE FROM meta WHERE key='search_version'")
            db.execute("DELETE FROM search_fts")
            db.commit()
        self.assertFalse(store.search("旧标题"))
        self.assertTrue(apply_release(destination, self.base)["unchanged"])
        self.assertEqual(len(store.search("旧标题")), 1)
        self.assertFalse(store.upgrade_search())

    def test_interrupted_public_delta_resumes_without_duplicate_delivery(self) -> None:
        self.change_private("中断测试", 1)
        delta_tag = "archive-v2-delta-2026.01.01-2026.01.04"
        delta = self.root / "interrupted"
        with patch(
            "scripts.archive_v2.release._record_applied",
            side_effect=ArchiveV2Error("simulated interruption"),
        ):
            with self.assertRaisesRegex(ArchiveV2Error, "simulated interruption"):
                publish_public_delta(
                    self.private,
                    self.public,
                    delta,
                    tag=delta_tag,
                    base_tag=self.base_tag,
                    parent_tag=self.base_tag,
                    sequence=1,
                    created_at="2026-01-04T00:00:00+00:00",
                )
        with self.public.connection(read_only=True) as connection:
            self.assertIsNone(
                connection.execute(
                    "SELECT 1 FROM applied_releases WHERE tag=?", (delta_tag,)
                ).fetchone()
            )
            deliveries_before = connection.execute(
                "SELECT count(*) FROM deliveries"
            ).fetchone()[0]
        recovered = publish_public_delta(
            self.private,
            self.public,
            delta,
            tag=delta_tag,
            base_tag=self.base_tag,
            parent_tag=self.base_tag,
            sequence=1,
            created_at="2026-01-04T00:00:00+00:00",
        )
        self.assertTrue(recovered["recovered"])
        with self.public.connection(read_only=True) as connection:
            self.assertIsNotNone(
                connection.execute(
                    "SELECT 1 FROM applied_releases WHERE tag=?", (delta_tag,)
                ).fetchone()
            )
            self.assertEqual(
                connection.execute("SELECT count(*) FROM deliveries").fetchone()[0],
                deliveries_before,
            )

    def test_old_chain_is_rejected_before_writing_and_damaged_part_is_rejected(self) -> None:
        old = self.root / "old"
        old.mkdir()
        (old / "MANIFEST.json").write_text("{}", encoding="utf-8")
        destination = self.root / "must-not-exist"
        with self.assertRaisesRegex(ArchiveV2Error, "Old archive release"):
            apply_release(destination, old)
        self.assertFalse(destination.exists())

        damaged = self.root / "damaged"
        shutil.copytree(self.base, damaged)
        first_asset = next(
            path
            for path in damaged.iterdir()
            if path.name.endswith(".tar.gz")
        )
        with first_asset.open("ab") as stream:
            stream.write(b"damage")
        with self.assertRaisesRegex(ArchiveV2Error, "digest mismatch"):
            verify_release(damaged)
        self.assertFalse((self.root / "damaged-restore").exists())


if __name__ == "__main__":
    unittest.main()
