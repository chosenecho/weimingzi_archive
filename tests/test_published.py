"""Archive history checks use local fixtures only."""
from contextlib import closing
import json
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from archive_schema import PARENTS
from entity_index import content_digest
from published import restore_published, select_parents


class PublishedBaseline(unittest.TestCase):
    def test_corrupt_manifest_stops_before_download(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            tag = "archive-base-2020.01.01-2020.02.01"
            (root / "catalog").mkdir()
            folder = root / "manifests" / tag
            folder.mkdir(parents=True)
            (folder / "MANIFEST.json").write_bytes(b"{}")
            base = {"tag": tag, "manifest_sha256": "0" * 64}
            data = {"schema_version": 1, "streams": {"archive": {"base": base, "deltas": []}}}
            (root / "catalog/releases.json").write_text(json.dumps(data), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "manifest digest mismatch"):
                restore_published(root, "unused", root / "cache", root / "dest")

    def test_old_and_new_articles(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "published.db"
            before = "- **统计**: 阅读 100 | 点赞 2 | 评论 0"
            old = dict(cv_id="1", target_id="bili_23191782", title="标题", text_content=before)
            with closing(sqlite3.connect(path)) as db, db:
                db.execute("CREATE TABLE articles(cv_id, target_id, title, text_content)")
                db.execute("INSERT INTO articles VALUES(?,?,?,?)", tuple(old.values()))
            record = dict(entity_key="bili_23191782:article:1", item_id="1", files={})
            index = {record["entity_key"]: dict(record, content_sha256=content_digest(old))}
            item = dict(entity_record=record, group=old["target_id"],
                        row=dict(old, text_content=before.replace("100", "101")))
            new = dict(item, entity_record=dict(record, entity_key="bili_23191782:article:2", item_id="2"))
            parents = {key: [] for key in PARENTS}
            parents["articles"] = [item, new]
            select_parents(parents, index, path)
            self.assertEqual(parents["articles"], [new])
            item["row"]["text_content"] += "\n正文修订"
            parents["articles"] = [item]
            select_parents(parents, index, path)
            self.assertEqual(parents["articles"], [item])
            index[record["entity_key"]]["content_sha256"] = "0" * 64
            with self.assertRaisesRegex(ValueError, "row digest mismatch"):
                select_parents(parents, index, path)
