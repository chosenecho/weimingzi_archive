"""Acceptance failures must be observable without changing the source."""
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from scripts.archive_v2.audit import audit, compare_legacy
from scripts.archive_v2.audit_catalog import _coverage
from scripts.archive_v2.release import store_view
from scripts.archive_v2.store import ArchiveStore


class ArchiveAuditTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.store = ArchiveStore.initialize(self.root / "store")
        source = self.root / "source"
        source.mkdir()
        for part in ("BVexample_p1", "BVexample_p2"):
            (source / f"example [{part}].info.json").write_text(
                json.dumps({"id": part, "title": "旧标题"}), encoding="utf-8")
        self.store.ingest_tree(source, platform="bilibili", target_id="bili_test",
                               delivery_key="test", sequence=0,
                               observed_at="2026-01-01T00:00:00+00:00")

    def test_baseline_view_and_missing_versions(self):
        view = self.root / "view.json"
        view.write_text(json.dumps(store_view(self.store)), encoding="utf-8")
        self.assertTrue(audit(self.store, expected_view=view)["ok"])
        empty = ArchiveStore.initialize(self.root / "empty")
        report = audit(empty, baseline=self.store.database, expected_view=view)
        self.assertEqual(report["history"]["missing_files"], 2)
        self.assertEqual(report["history"]["missing_records"], 2)
        self.assertIn("view", report["failures"])
        self.assertIn("history", report["failures"])

    def test_multiple_snapshots_in_one_file_are_individually_checked(self):
        old = self.root / "reference.sqlite"
        with self.store.connection() as db:
            for stamp in ("first", "second"):
                db.execute("""
                    INSERT INTO records(platform,target_id,kind,item_key,title,body,
                        source_url,published_at,payload_json,file_version_id,method)
                    SELECT platform,target_id,'profile_snapshot',?,'','snapshot',
                        '','','{}',id,'test' FROM file_versions ORDER BY id LIMIT 1
                """, (stamp,))
            db.commit()
            old.write_bytes(self.store.database.read_bytes())
            db.execute("DELETE FROM records WHERE item_key='first'")
            db.commit()
        self.store.upgrade_search(force=True)
        report = audit(self.store, baseline=old)
        self.assertEqual(report["history"]["previous_records"], 4)
        self.assertEqual(report["history"]["missing_records"], 1)
        self.assertEqual(report["failures"], ["history"])

    def test_legacy_field_loss_and_sanitized_url(self):
        old = self.root / "old.db"
        with sqlite3.connect(old) as db:
            db.execute("CREATE TABLE comments(target_id, rpid, content)")
            db.execute("INSERT INTO comments VALUES('test',42,'https://example.org/?a=1')")
        db.close()
        with self.store.connection(read_only=True) as db:
            db.execute("CREATE TEMP TABLE legacy_observations(kind,payload_json)")
            with patch("scripts.archive_v2.audit.LEGACY", {"comment": ("comments", "rpid")}):
                for content, expected in [("https://example.org/", 0), ("wrong", 1)]:
                    db.execute("DELETE FROM temp.legacy_observations")
                    db.execute("INSERT INTO temp.legacy_observations VALUES('comment',?)",
                               (json.dumps(dict(target_id="test", rpid=42, content=content)),))
                    self.assertEqual(compare_legacy(db, old)["comment"]["changed_fields"], expected)

    def test_part_coverage_and_count_mismatch(self):
        item = dict(group="bili_test", item_id="BVexample",
                    entity_key="bili_test:polished:BVexample", last_release_tag="base",
                    file_sizes={"x": 123}, part_count=2)
        with self.store.connection(read_only=True) as db:
            for parts in (2, 1):
                item["part_count"] = parts
                (self.root / "items_polished.jsonl").write_text(json.dumps(item), encoding="utf-8")
                errors = []
                coverage = _coverage(db, self.root, "polished", {"base"}, errors)
                self.assertEqual(coverage["covered"], 2)
                self.assertEqual(bool(errors), parts != 2)

    def test_cli_reports_failure_and_repairs(self):
        with self.store.connection() as db:
            db.execute("DELETE FROM search_fts")
            db.commit()
        for command, code in (("audit", 1), ("rebuild-search", 0), ("audit", 0)):
            result = subprocess.run(
                [sys.executable, "scripts/archive_v2.py", command, str(self.store.root)],
                capture_output=True, encoding="utf-8",
                env={**os.environ, "PYTHONIOENCODING": "utf-8"})
            self.assertEqual(result.returncode, code, result.stderr)
            report = json.loads(result.stdout)
            if command == "audit":
                self.assertEqual(report["ok"], code == 0)
