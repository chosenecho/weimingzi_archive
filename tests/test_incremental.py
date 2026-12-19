"""Isolated merge checks for automatic archive deltas."""
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from archive_schema import DELTA_DDL
from entity_index import comment_batches, content_digest
from incremental import merge_comments

GROUP = "bili_23191782"
KEY = (GROUP, "video", "1")
OLD = "2025-02-02T01:00:00Z"
NEW = "2025-02-02T10:00:00+08:00"


def add(db, rid, body, fetched=OLD, *, pinned=0, oid="1", author="A", likes=0):
    db.execute("""INSERT INTO comments(target_id,carrier_kind,oid,rtype,rpid,content,
                   fetched_at,is_pinned,author_name,like_count) VALUES (?, 'video', ?, 1, ?,?,?,?,?,?)""",
               (GROUP, oid, rid, body, fetched, pinned, author, likes))


class IncrementalComments(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "archive.db"
        self.old = sqlite3.connect(self.path)
        self.db = sqlite3.connect(":memory:")
        for db in (self.old, self.db):
            self.addCleanup(db.close)
            for sql in DELTA_DDL:
                db.execute(sql)

    def catalog(self):
        self.old.commit()
        return {f"{group}:comments:{kind}:{oid}": {"content_sha256": content_digest(rows)}
                for (group, kind, oid), rows, _ in comment_batches(self.old, ())}

    def rows(self):
        return self.db.execute("SELECT oid,rpid,content,is_pinned FROM comments ORDER BY oid,rpid").fetchall()

    def test_union_preserves_missing_rows_and_ignores_local_ids(self):
        add(self.old, "2", "missing", pinned=1)
        add(self.old, "10", "edit")
        add(self.old, "2", "history only", oid="2")
        add(self.db, "3", "added", NEW)
        add(self.db, "10", "edited", NEW)
        add(self.db, "2", "unrelated", NEW, oid="3")
        catalog = self.catalog()
        before = self.path.read_bytes()
        self.assertEqual(merge_comments(self.db, self.path, catalog), {KEY, (GROUP, "video", "3")})
        self.assertEqual(self.rows(), [("1", "10", "edited", 0), ("1", "2", "missing", 1),
                                       ("1", "3", "added", 0), ("3", "2", "unrelated", 0)])
        self.assertEqual(before, self.path.read_bytes())

    def test_noisy_partial_snapshot_and_invalid_edits(self):
        for rid in "123456":
            add(self.old, rid, "original", pinned=int(rid == "6"))
        add(self.db, "1", "original", NEW, author="B", likes=99)
        add(self.db, "2", "stale", "2025-02-02T08:00:00+08:00", pinned=1)
        add(self.db, "3", "unknown", "")
        add(self.db, "4", "same time", OLD)
        add(self.db, "5", "  ", NEW)
        self.assertEqual(merge_comments(self.db, self.path, self.catalog()), set())
        self.assertEqual(self.rows(), [("1", rid, "original", int(rid == "6")) for rid in "123456"])

    def test_new_pin_displaces_absent_old_pin(self):
        add(self.old, "1", "a", pinned=1)
        add(self.db, "2", "b", NEW, pinned=1)
        self.assertEqual(merge_comments(self.db, self.path, self.catalog()), {KEY})
        self.assertEqual(self.rows(), [("1", "1", "a", 0), ("1", "2", "b", 1)])

    def test_explicit_unpin_and_missing_old_timestamp(self):
        add(self.old, "1", "a", "", pinned=1)
        add(self.db, "1", "a", NEW)
        self.assertEqual(merge_comments(self.db, self.path, self.catalog()), {KEY})
        self.assertEqual(self.rows(), [("1", "1", "a", 0)])

    def test_digest_mismatch_rolls_back_prior_group(self):
        for oid in "12":
            add(self.old, "1", "original", oid=oid)
            add(self.db, "2", "new", NEW, oid=oid)
        before = self.rows()
        catalog = self.catalog()
        catalog[f"{GROUP}:comments:video:2"]["content_sha256"] = "incorrect"
        with self.assertRaisesRegex(ValueError, "digest mismatch"):
            merge_comments(self.db, self.path, catalog)
        self.assertEqual(self.rows(), before)
        self.assertTrue(self.db.in_transaction)
