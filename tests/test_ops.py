"""Exercise the deployed wrappers against isolated SQLite and archive fixtures."""

from contextlib import closing, redirect_stdout
from io import StringIO
import json
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest
from unittest.mock import MagicMock, patch

from scripts.archive_v2 import ArchiveStore
from scripts.archive_v2.publish import install_release_metadata
from scripts.archive_v2.release import (
    pack_base_release,
    publish_public_delta,
    record_base_release,
)
from scripts.archive_v2.snapshot import build_public_store
from scripts.ops import vmz_audit as audit, vmz_publish as publish


class OpsTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        env = patch.multiple(
            audit, STORE=self.root, A=self.root, B=self.root, BASE=self.root
        )
        env.start()
        self.addCleanup(env.stop)

    def make_archive(self):
        source = self.root / "downloads/bilibili" / audit.G
        source.mkdir(parents=True)
        self.file = source / "file.json"
        self.file.write_text('{"test":1}', encoding="utf-8")
        private = ArchiveStore.initialize(self.root / "private")
        self.private = private
        base = "archive-v2-base-2026.01.01-2026.01.01"
        stamp = "2026-01-01T00:00:00+00:00"
        options = dict(
            platform="bilibili", target_id=audit.G, source_kind="upstream-snapshot"
        )
        private.ingest_tree(
            source, delivery_key="first", observed_at=stamp, sequence=0, **options
        )
        public, _ = build_public_store(private, self.root / "public", observed_at=stamp)
        package = self.root / "base"
        pack_base_release(public, package, tag=base, created_at=stamp)
        record_base_release(public, package)
        repo = "chosenecho/weimingzi_archive"
        install_release_metadata(self.root, package, repository=repo)
        self.assertEqual(self.inspect()["delta_files"], 0)
        self.file.write_text('{"test":2,"cookie":"private"}', encoding="utf-8")
        stamp = "2026-01-02T00:00:00+00:00"
        private.ingest_tree(
            source, delivery_key="next", observed_at=stamp, sequence=1, **options
        )
        package = self.root / "delta"
        tag = "archive-v2-delta-2026.01.02-2026.01.02"
        publish_public_delta(
            private,
            public,
            package,
            tag=tag,
            base_tag=base,
            parent_tag=base,
            sequence=1,
            observed_at=stamp,
            created_at=stamp,
        )
        install_release_metadata(self.root, package, repository=repo)
        self.manifest = self.root / "manifests" / tag / "ARCHIVE-V2-RELEASE.json"

    def inspect(self, full=False):
        report = dict(full=full, errors=[], pending=[])
        audit.audit_archive(report)
        return report

    def test_archive_head_remains_valid_after_source_refresh(self):
        self.make_archive()
        self.file.write_text('{"test":3}', encoding="utf-8")
        (self.file.parent / "new.txt").write_text("new")
        (self.file.parent / "media.mp4").write_bytes(b"excluded")
        for full in (False, True):
            report = self.inspect(full)
            self.assertEqual(report["errors"], [])
            self.assertEqual(report["delta_files"], 1)
            self.assertEqual(report["source"], dict(changed=1, new=1, missing=0))
            self.assertTrue(report["pending"])
        self.file.unlink()
        self.assertIn("missing source files 1", self.inspect()["errors"])
        self.manifest.write_bytes(b"{}")
        with self.assertRaisesRegex(ValueError, "manifest digest"):
            self.inspect()

    def test_detects_bad_objects_and_divergent_release_state(self):
        self.make_archive()
        digest = self.private.current_file_versions()[0]["sha256"]
        self.private.blob_path(digest).write_bytes(b"corrupt")
        self.assertIn("private object digest mismatch", self.inspect()["errors"])
        public = ArchiveStore(self.root / "public")
        with public.connection() as db:
            db.execute("DELETE FROM applied_releases WHERE sequence=1")
            db.execute("UPDATE projection_state SET public_sha256='bad'")
            db.commit()
        errors = self.inspect(True)["errors"]
        self.assertIn("archive-v2 applied releases mismatch", errors)
        self.assertIn("projection digest or policy mismatch", errors)
        self.assertIn("private object failures 1", errors)

    def test_online_list_uses_parent_video_without_collapsing_other_keys(self):
        self.assertEqual(audit.publication_key("video", "BV19hG56hEfV_p3"), ("video", "BV19hG56hEfV"))
        self.assertEqual(audit.publication_key("dynamic", "abc_p1"), ("dynamic", "abc_p1"))
        self.assertEqual(audit.publication_key("video", "abc_part"), ("video", "abc_part"))

    def test_profile_after_last_release_is_pending(self):
        report = dict(errors=[], pending=[])
        with closing(sqlite3.connect(":memory:")) as db:
            db.execute("CREATE TABLE profile_snapshots(target_id,fetched_at)")
            db.executemany(
                "INSERT INTO profile_snapshots VALUES(?,?)",
                [(audit.G, "t1"), (audit.G, "t2"), ("other", "t3")],
            )
            audit.check_profile(report, db, {("profile_snapshot", "t1")})
        self.assertEqual(report["profile"], dict(source=2, published=1, pending=1))
        self.assertEqual(report["errors"], [])

    def test_weekly_failure_updates_both_reports_without_exception_text(self):
        with (
            patch.object(audit, "run", side_effect=ValueError("sensitive")),
            redirect_stdout(StringIO()) as output,
        ):
            self.assertEqual(audit.main(True), 1)
        self.assertNotIn("sensitive", output.getvalue())
        for name in ("latest.json", "weekly.json"):
            self.assertEqual(
                json.loads((self.root / name).read_text()),
                json.loads(output.getvalue()),
            )

    def test_asr_wrapper_only_requests_asr(self):
        with (
            patch.dict(sys.modules, {"fcntl": MagicMock()}),
            patch("builtins.open"),
            patch.object(publish, "snapshot"),
            patch.object(publish.subprocess, "run") as invoke,
        ):
            publish.run("--dry-run")
        args = invoke.call_args.args[0]
        self.assertEqual(args[2:6], ["--modules", "asr", "--dry-run", "--asr-root"])
        self.assertEqual(args[7:], ["--repo-root", str(publish.REPO)])

    def test_v2_snapshot_requires_digest(self):
        data = publish.fixture(self.root)
        (self.root / "catalog").mkdir()
        (self.root / "catalog/items_asr.jsonl").write_bytes(b"")
        with closing(sqlite3.connect(data / "pipeline.db")) as db:
            db.execute("CREATE TABLE media_items(source_group,video_id,asr_status)")
        with patch.multiple(publish, DATA=data, REPO=self.root):
            publish.snapshot(data, self.root / "ok")
            txt = next(data.rglob("*.txt"))
            self.assertEqual(
                (
                    self.root / "ok/data/transcripts" / publish.GROUP / txt.name
                ).read_bytes(),
                txt.read_bytes(),
            )
            txt.write_bytes(b"changed")
            with self.assertRaisesRegex(ValueError, "integrity failure"):
                publish.snapshot(data, self.root / "bad")
