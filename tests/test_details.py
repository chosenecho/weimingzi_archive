import json
from pathlib import Path
import tempfile
import unittest

from scripts.archive_v2 import ArchiveStore


class DetailTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.store = ArchiveStore.initialize(self.root / "store")

    def ingest(self, files):
        source = self.root / "source"
        for name, data in files.items():
            path = source / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps(data), encoding="utf-8")
        self.store.ingest_tree(
            source,
            platform="bilibili",
            target_id="bili_test",
            target_uid="42",
            delivery_key="snapshot",
            sequence=0,
            observed_at="2026-01-01T00:00:00+00:00",
            source_kind="test",
        )
        with self.store.connection() as db:
            self.store.rebuild_search(db)
            self.rows = list(db.execute("SELECT * FROM records ORDER BY id"))

    def payloads(self, kind):
        return [json.loads(r["payload_json"]) for r in self.rows if r["kind"] == kind]

    def hits(self, term):
        with self.store.connection() as db:
            return [
                r[0]
                for r in db.execute(
                    "SELECT kind FROM search_fts WHERE search_fts MATCH ?", (term,)
                )
            ]

    def test_profile_and_sidecar(self):
        items = [
            {"meta": {"season_id": 7, "name": "合集关键词", "total": 0}},
            {"series_id": 7, "title": "系列标题", "description": "系列介绍"},
        ]
        profile = {
            "uid": 42,
            "collections": items,
            "avatar_relpath": "profile/assets/a.jpg",
            "user_info": {"mid": 42, "top_photo_v2": {"l_img": "cover"}},
        }
        self.ingest(
            {"profile/profile.json": profile, "profile/collections.json": items}
        )
        saved = self.payloads("profile")[0]
        self.assertEqual(saved["avatar_relpath"], profile["avatar_relpath"])
        self.assertEqual(saved["top_photo_v2"]["l_img"], "cover")
        self.assertEqual(len(self.payloads("collection")), 2)
        self.assertEqual(self.hits("合集关键词"), ["collection"])
        self.assertEqual(self.hits("系列介绍"), ["collection"])

    def test_profile_alone(self):
        self.ingest(
            {
                "profile/profile.json": {
                    "uid": 42,
                    "collections": [{"name": "无编号合集"}],
                }
            }
        )
        self.assertEqual(self.hits("无编号合集"), ["collection"])

    def test_favorites(self):
        self.ingest(
            {
                "favorites/fav_123_x.json": {
                    "folder": {"id": 123, "media_count": 7, "mtime": 18, "ctime": 12},
                    "medias": [
                        {
                            "id": 9,
                            "title": "独立收藏条目",
                            "type": 2,
                            "upper": {"mid": 71},
                        },
                        {"id": 9, "type": 3},
                        {},
                    ],
                }
            }
        )
        folder = self.payloads("favorite")[0]
        self.assertEqual(
            (folder["mtime"], folder["ctime"], folder["saved_count"]), (18, 12, 3)
        )
        members = self.payloads("favorite_item")
        self.assertEqual(len(members), 3)
        self.assertEqual(members[0]["upper_mid"], "71")
        self.assertFalse(any(r["source_url"] for r in self.rows))
        self.assertEqual(self.hits("独立收藏条目"), ["favorite_item"])

    def test_comment_packages(self):
        root = {
            "rpid": 1,
            "content": {"message": "唯一评论内容"},
            "replies": [{"rpid": 2}],
        }
        strategy = {"include_pinned": False, "top_n": 0}
        self.ingest(
            {
                "comments/1-78.json": {
                    "total_count": None,
                    "strategy": strategy,
                    "fetched_at": "2026-01-01T00:00:00Z",
                    "top": [],
                },
                "comments/1-79.json": {
                    "total_count": 77,
                    "top": [root],
                    "up_replied": [root],
                },
            }
        )
        packages = {p["oid"]: p for p in self.payloads("comment_bundle")}
        empty, selected = packages["78"], packages["79"]
        self.assertEqual(empty["strategy"], strategy)
        self.assertEqual(empty["saved_count"], 0)
        self.assertIsNone(empty["total_count"])
        self.assertEqual(empty["up_uid"], "42")
        self.assertEqual(selected["total_count"], 77)
        self.assertEqual(selected["saved_count"], 2)
        self.assertEqual(selected["up_replied_count"], 1)
        self.assertEqual(self.hits("唯一评论内容"), ["comment"])
