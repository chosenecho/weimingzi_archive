"""Regression cases for archive consistency. All data lives in temporary directories."""
from contextlib import closing
import sqlite3
import tempfile
import unittest
from pathlib import Path

from test_polished import _seed_polish_workspace, pol_delta, package_delta

GROUP = "bili_23191782"


class Consistency(unittest.TestCase):
    def test_truncated_link_preview_is_not_a_complete_host(self):
        from export_policy import assert_public
        for fragment in ("https://a...", "http://abc..."):
            assert_public(fragment)
        for url in ("http://abc", "http://abc.", "https://abc.../private", "http://localhost...",
                    "https://api.internal", "http://127.0.0.1", "https://abc...:80"):
            with self.subTest(url=url), self.assertRaisesRegex(ValueError, "Private URL"):
                assert_public(url)

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        (self.root / "catalog").mkdir()

    def test_sanitize_multiple_batches_and_sparse_rowids(self):
        import json
        from export_policy import sanitize_database
        with closing(sqlite3.connect(":memory:")) as db:
            db.execute("CREATE TABLE videos(raw_json TEXT)")
            keys = list(range(-12, 100, 2))
            db.executemany("INSERT INTO videos(rowid,raw_json) VALUES (?,?)",
                           [(i, json.dumps({"number": i, "api_token": "private"})) for i in keys])
            sanitize_database(db)
            actual = [json.loads(r[0]) for r in db.execute("SELECT raw_json FROM videos ORDER BY rowid")]
            self.assertEqual(actual, [{"number": i} for i in keys])
            db.execute("INSERT INTO videos VALUES (?)", (json.dumps({"body": "http://localhost"}),))
            with self.assertRaisesRegex(ValueError, "Private URL"):
                sanitize_database(db)

    def test_missing_completed_polish(self):
        _seed_polish_workspace(self.root, [dict(group=GROUP, video_id="BV1", date="2026-01-01",
            title="example", file_name="test.md", markdown="original")])
        p = self.root / "output" / GROUP / "test.md"
        p.unlink()
        with self.assertRaisesRegex(FileNotFoundError, "BV1"):
            pol_delta.detect_polished_delta(self.root, self.root, self.root / "missing")
        p.write_text("changed")
        with self.assertRaisesRegex(ValueError, "BV1"):
            pol_delta.detect_polished_delta(self.root, self.root, self.root / "changed")

    def test_missing_upstream(self):
        for detect in (pol_delta.detect_polished_delta, package_delta.detect_asr_delta):
            with self.subTest(detect=detect), self.assertRaises(FileNotFoundError):
                detect(self.root, self.root, self.root / "tmp")
