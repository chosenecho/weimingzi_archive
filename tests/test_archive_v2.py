from __future__ import annotations

from contextlib import closing
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest

from scripts.archive_v2 import ArchiveStore, ArchiveV2Error
from scripts.archive_v2.legacy import import_legacy_database
from scripts.archive_v2.snapshot import (
    build_public_store,
    bundle_snapshot,
    create_snapshot,
    restore_snapshot,
    unbundle_snapshot,
    update_public_store,
    verify_snapshot,
)


class ArchiveV2StoreTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.source = self.root / "source"
        self.source.mkdir()
        self.store = ArchiveStore.initialize(self.root / "store")

    def tearDown(self) -> None:
        self.temp.cleanup()

    def write(self, relative: str, value: str | bytes) -> Path:
        path = self.source / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(value, bytes):
            path.write_bytes(value)
        else:
            path.write_text(value, encoding="utf-8", newline="\n")
        return path

    def ingest(self, key: str, sequence: int):
        return self.store.ingest_tree(
            self.source,
            platform="bilibili",
            target_id="bili_test",
            target_uid="42",
            delivery_key=key,
            sequence=sequence,
            observed_at=f"2026-01-0{sequence + 1}T00:00:00+00:00",
            source_kind="test",
        )

    def test_original_bytes_versions_unknown_fields_and_idempotence(self) -> None:
        info = {
            "id": "BV1demo_p2",
            "aid": 77,
            "title": "旧标题",
            "description": "旧正文",
            "unknown_future": {"保留": [1, None, "值"]},
        }
        first_path = self.write(
            "2023-01-01 - old [BV1demo_p2].info.json", json.dumps(info, ensure_ascii=False)
        )
        first_bytes = first_path.read_bytes()
        result = self.ingest("snapshot-1", 0)
        self.assertEqual(result["new_file_versions"], 1)
        with self.store.connection() as connection:
            rows = list(connection.execute("SELECT * FROM records"))
        self.assertEqual(rows[0]["title"], "旧标题")
        digest = rows[0]["payload_json"]
        self.assertNotIn("unknown_future", digest)
        with self.store.connection() as connection:
            version = connection.execute(
                "SELECT sha256 FROM file_versions"
            ).fetchone()
        self.assertEqual(self.store.blob_path(version["sha256"]).read_bytes(), first_bytes)

        again = self.ingest("snapshot-1", 0)
        self.assertTrue(again["unchanged_delivery"])

        info["title"] = "新标题"
        info["description"] = "新正文"
        self.write(
            "2023-01-01 - old [BV1demo_p2].info.json",
            json.dumps(info, ensure_ascii=False),
        )
        result = self.ingest("snapshot-2", 1)
        self.assertEqual(result["new_file_versions"], 1)
        with self.store.connection() as connection:
            versions = connection.execute(
                "SELECT * FROM file_versions WHERE relpath LIKE '%info.json' ORDER BY id"
            ).fetchall()
            records = connection.execute(
                "SELECT title,body FROM records ORDER BY id"
            ).fetchall()
        self.assertEqual(len(versions), 2)
        self.assertEqual([r["title"] for r in records], ["旧标题", "新标题"])
        self.assertEqual(records[0]["body"], "旧正文")

    def test_independent_files_comments_and_new_types(self) -> None:
        video_id = "BV1independent"
        info = {
            "id": video_id,
            "aid": 123,
            "title": "作品",
            "description": "可检索正文",
            "webpage_url": "https://www.bilibili.com/video/BV1independent",
            "opaque": True,
        }
        self.write(
            "2026-01-01 - 作品 [BV1independent].info.json",
            json.dumps(info, ensure_ascii=False),
        )
        srt = "1\n00:00:00,000 --> 00:00:01,000\n普通字幕\n"
        self.write(
            "2026-01-01 - 作品 [BV1independent].zh-Hans.srt", srt
        )
        self.write(
            "2026-01-01 - 作品 [BV1independent].danmaku.xml",
            '<i><d p="0,1,25,16777215,1,0">不是普通字幕</d></i>',
        )
        self.write("standalone.en.ass", "[Events]\nDialogue: 0,0,0,0,0,0,0,0,文本,样式")
        self.write("standalone.fr.srv3", "<body/>")
        self.write("mystery.future", b"\x00\x01new file")
        self.write("movie.mka", b"excluded audio")
        self.write("cover.avif", b"image bytes")
        comments = {
            "oid": "123",
            "type": 1,
            "fetched_at": "2026-01-01T00:00:00+00:00",
            "pinned": [
                {
                    "rpid": 100,
                    "member": {"mid": "9", "uname": "甲"},
                    "content": {"message": "置顶仍保留"},
                    "replies": [],
                }
            ],
            "up_replied": [
                {
                    "rpid": 100,
                    "member": {"mid": "9", "uname": "甲"},
                    "content": {"message": "置顶仍保留"},
                    "replies": [],
                },
                {
                    "rpid": 200,
                    "member": {"mid": "10", "uname": "乙"},
                    "content": {"message": "提问"},
                    "replies": [
                        {
                            "rpid": 201,
                            "member": {"mid": "42", "uname": "UP"},
                            "content": {"message": "回复"},
                        }
                    ],
                },
            ],
            "top": [
                {
                    "rpid": 100,
                    "member": {"mid": "9", "uname": "甲"},
                    "content": {"message": "置顶仍保留"},
                    "replies": [],
                }
            ],
        }
        self.write(
            "2026-01-01 - 作品 [BV1independent].comments.json",
            json.dumps(comments, ensure_ascii=False),
        )
        result = self.ingest("files", 0)
        self.assertEqual(result["new_file_versions"], 8)
        with self.store.connection() as connection:
            roles = dict(
                connection.execute(
                    "SELECT relpath,role FROM file_versions"
                ).fetchall()
            )
            subtitles = connection.execute(
                """
                SELECT r.item_key,fv.format,r.body
                FROM records r JOIN file_versions fv ON fv.id=r.file_version_id
                WHERE r.kind='subtitle' ORDER BY fv.format
                """
            ).fetchall()
            comments_out = connection.execute(
                "SELECT rpid,root_rpid,parent_rpid,carrier_kind,labels_json,is_up FROM comments ORDER BY rpid"
            ).fetchall()
            excluded = connection.execute(
                "SELECT relpath,reason FROM excluded_files"
            ).fetchall()
        self.assertEqual(roles["standalone.en.ass"], "subtitle")
        self.assertEqual(roles["standalone.fr.srv3"], "subtitle")
        self.assertEqual(roles["mystery.future"], "unknown")
        formats = {row["format"] for row in subtitles}
        self.assertEqual(formats, {"ass", "srt"})
        self.assertNotIn("不是普通字幕", "\n".join(r["body"] for r in subtitles))
        self.assertEqual([r["rpid"] for r in comments_out], ["100", "200", "201"])
        root_100 = comments_out[0]
        self.assertEqual(json.loads(root_100["labels_json"]), ["pinned", "top", "up_replied"])
        self.assertEqual(comments_out[1]["root_rpid"], "200")
        self.assertEqual(comments_out[2]["root_rpid"], "200")
        self.assertEqual(comments_out[2]["parent_rpid"], "200")
        self.assertEqual(comments_out[2]["is_up"], 1)
        self.assertTrue(all(row["carrier_kind"] == "video" for row in comments_out))
        self.assertEqual([(r["relpath"], r["reason"]) for r in excluded], [("movie.mka", "audio-or-video-not-distributed")])

    def test_partial_comments_append_and_never_delete(self) -> None:
        self.write(
            "clip [BV1keep].info.json",
            json.dumps({"id": "BV1keep", "aid": 88, "title": "旧"}),
        )
        first = {
            "type": 1,
            "oid": "88",
            "top": [
                {"rpid": 1, "member": {"mid": "2"}, "content": {"message": "早先评论"}}
            ],
        }
        self.write(
            "clip [BV1keep].comments.json", json.dumps(first, ensure_ascii=False)
        )
        self.ingest("first", 0)
        second = {
            "type": 1,
            "oid": "88",
            "carrier_kind": "video",
            "carrier_title": "新",
            "source_url": "https://www.bilibili.com/video/BV1keep",
            "up_uid": 42,
            "top": [
                {
                    "rpid": 2,
                    "member": {"mid": "3"},
                    "content": {"message": "后来新增"},
                }
            ],
        }
        self.write(
            "clip [BV1keep].comments.json", json.dumps(second, ensure_ascii=False)
        )
        self.ingest("second", 1)
        with self.store.connection() as connection:
            ids = [
                row["rpid"]
                for row in connection.execute("SELECT rpid FROM comments ORDER BY rpid")
            ]
            hits = connection.execute(
                "SELECT local_path FROM search_fts WHERE search_fts MATCH ?",
                ('"早先评论"',),
            ).fetchall()
        self.assertEqual(ids, ["1", "2"])
        self.assertEqual(len(hits), 1)

    def test_same_comment_in_two_carriers_and_missing_fields(self) -> None:
        comment = {
            "type": 12,
            "oid": "900",
            "top": [
                {"rpid": 55, "member": {"mid": "8"}, "content": {"message": "跨载体"}}
            ],
        }
        self.write("comments/12-900.json", json.dumps(comment, ensure_ascii=False))
        self.write(
            "other.comments.json",
            json.dumps(
                {
                    "type": 12,
                    "oid": "901",
                    "carrier_kind": "article",
                    "top": [
                        {
                            "rpid": 55,
                            "member": {"mid": "8"},
                            "content": {"message": "跨载体"},
                        }
                    ],
                },
                ensure_ascii=False,
            ),
        )
        self.ingest("cross", 0)
        with self.store.connection() as connection:
            rows = connection.execute(
                "SELECT carrier_kind,oid,rpid,payload_json FROM comments ORDER BY oid"
            ).fetchall()
        self.assertEqual([(r["carrier_kind"], r["oid"], r["rpid"]) for r in rows], [("article", "900", "55"), ("article", "901", "55")])
        self.assertNotIn("carrier_title", json.loads(rows[0]["payload_json"]))

    def test_zero_byte_metadata_is_kept_but_not_an_entity(self) -> None:
        zero = self.write("broken [BV1zero].info.json", b"")
        self.assertEqual(zero.stat().st_size, 0)
        self.ingest("zero", 0)
        with self.store.connection() as connection:
            version = connection.execute(
                "SELECT status,sha256 FROM file_versions"
            ).fetchone()
            count = connection.execute("SELECT count(*) FROM records").fetchone()[0]
        self.assertEqual(version["status"], "empty")
        self.assertEqual(self.store.blob_path(version["sha256"]).stat().st_size, 0)
        self.assertEqual(count, 0)
        self.write(
            "broken [BV1zero].info.json",
            json.dumps({"id": "BV1zero", "title": "后来有效"}),
        )
        self.ingest("valid", 1)
        with self.store.connection() as connection:
            statuses = [
                row["status"]
                for row in connection.execute(
                    "SELECT status FROM file_versions ORDER BY id"
                )
            ]
        self.assertEqual(statuses, ["empty", "ok"])

    def test_reused_delivery_key_rejects_changed_input(self) -> None:
        self.write("a.txt", "one")
        self.ingest("fixed", 0)
        self.write("a.txt", "two")
        with self.assertRaisesRegex(ArchiveV2Error, "reused"):
            self.ingest("fixed", 0)

    def test_internal_snapshot_round_trip_and_public_projection(self) -> None:
        private = {
            "id": "BV1private",
            "title": "公开标题",
            "webpage_url": "https://www.bilibili.com/video/BV1private?p=2&token=secret",
            "headers": {
                "Cookie": "SESSDATA=secret",
                "Authorization": "Bearer abc",
                "Accept": "*/*",
            },
            "thumbnail": "https://i0.hdslb.com/private.jpg?token=secret",
            "local_path": r"C:\Users\someone\secret.txt",
            "future_field": {"keep": "公开值"},
        }
        self.write(
            "video [BV1private].info.json",
            json.dumps(private, ensure_ascii=False),
        )
        self.write("unsupported.future", b"kept privately")
        self.ingest("private-source", 0)

        snapshot = create_snapshot(
            self.store,
            self.root / "complete",
            created_at="2026-02-01T00:00:00+00:00",
        )
        self.assertEqual(verify_snapshot(snapshot)["kind"], "internal")
        restored = restore_snapshot(snapshot, self.root / "restored")
        self.assertEqual(restored.stats()["blobs"], self.store.stats()["blobs"])
        self.assertEqual(restored.verify_objects()["failures"], [])

        bundle = bundle_snapshot(snapshot, self.root / "complete.tar.gz")
        unpacked = unbundle_snapshot(bundle, self.root / "unpacked")
        verify_snapshot(unpacked)

        public_store, report = build_public_store(
            self.store,
            self.root / "public-store",
            observed_at="2026-02-01T00:00:00+00:00",
        )
        self.assertEqual(report["accepted"], 1)
        self.assertEqual(report["omitted"]["unknown"], 1)
        with public_store.connection() as connection:
            row = connection.execute(
                "SELECT sha256 FROM file_versions WHERE role='video_metadata'"
            ).fetchone()
        public_bytes = public_store.blob_path(row["sha256"]).read_text(encoding="utf-8")
        public_value = json.loads(public_bytes)
        self.assertEqual(public_value["webpage_url"], "https://www.bilibili.com/video/BV1private?p=2")
        self.assertNotIn("headers", public_value)
        self.assertNotIn("local_path", public_value)
        self.assertEqual(
            public_value["thumbnail"], "https://i0.hdslb.com/private.jpg"
        )
        self.assertEqual(public_value["future_field"], {"keep": "公开值"})
        self.assertNotIn("secret", public_bytes.lower())

        with self.store.connection() as connection:
            row = connection.execute(
                "SELECT sha256 FROM file_versions WHERE role='video_metadata'"
            ).fetchone()
        original = json.loads(
            self.store.blob_path(row["sha256"]).read_text(encoding="utf-8")
        )
        self.assertEqual(original["headers"]["Cookie"], "SESSDATA=secret")

        unchanged = update_public_store(
            self.store,
            public_store,
            observed_at="2026-02-02T00:00:00+00:00",
        )
        self.assertEqual(unchanged["changed_count"], 0)
        private["title"] = "更新后的公开标题"
        private["view_count"] = 2
        self.write(
            "video [BV1private].info.json",
            json.dumps(private, ensure_ascii=False),
        )
        self.ingest("private-source-2", 1)
        delta = self.root / "public-delta"
        updated = update_public_store(
            self.store,
            public_store,
            observed_at="2026-02-03T00:00:00+00:00",
            delta_directory=delta,
        )
        self.assertEqual(updated["changed_count"], 1)
        with public_store.connection() as connection:
            hits = connection.execute(
                "SELECT title FROM search_fts WHERE search_fts MATCH ?",
                ('"更新后的公开标题"',),
            ).fetchall()
        self.assertEqual([row["title"] for row in hits], ["更新后的公开标题"])
        self.assertTrue(
            next(delta.rglob("*.info.json")).is_file()
        )
        repeated = update_public_store(
            self.store,
            public_store,
            observed_at="2026-02-04T00:00:00+00:00",
        )
        self.assertEqual(repeated["changed_count"], 0)

    def test_legacy_database_fills_missing_without_overriding_raw(self) -> None:
        self.write(
            "clip [BV1legacy].info.json",
            json.dumps({"id": "BV1legacy", "aid": 7, "title": "当前作品"}),
        )
        self.write(
            "clip [BV1legacy].comments.json",
            json.dumps(
                {
                    "type": 1,
                    "oid": "7",
                    "top": [
                        {
                            "rpid": 1,
                            "member": {"mid": "2"},
                            "content": {"message": "原件里的新正文"},
                        }
                    ],
                },
                ensure_ascii=False,
            ),
        )
        self.ingest("raw", 0)
        legacy = self.root / "legacy.db"
        with closing(sqlite3.connect(legacy)) as database:
            database.executescript(
                """
                CREATE TABLE schema_migrations(version INTEGER);
                INSERT INTO schema_migrations VALUES(1);
                CREATE TABLE comments(
                    target_id TEXT,carrier_kind TEXT,oid TEXT,rtype INTEGER,
                    rpid TEXT,root_rpid TEXT,author_mid TEXT,author_name TEXT,
                    is_up INTEGER,is_pinned INTEGER,has_up_reply INTEGER,
                    content TEXT,like_count INTEGER,ctime INTEGER,
                    published_at TEXT,fetched_at TEXT
                );
                CREATE TABLE videos(
                    target_id TEXT,platform TEXT,video_id TEXT,aid TEXT,title TEXT,
                    description TEXT,uploader TEXT,upload_date TEXT,duration REAL,
                    view_count INTEGER,like_count INTEGER,comment_count INTEGER,
                    webpage_url TEXT,subtitle_text TEXT,video_relpath TEXT,
                    info_json_relpath TEXT,subtitle_relpath TEXT,
                    thumbnail_relpath TEXT,raw_json TEXT,archived_at TEXT,
                    updated_at TEXT
                );
                """
            )
            database.execute(
                "INSERT INTO comments VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    "bili_test",
                    "video",
                    "7",
                    1,
                    "1",
                    "",
                    "2",
                    "旧作者",
                    0,
                    0,
                    0,
                    "旧数据库正文",
                    1,
                    100,
                    "2020-01-01",
                    "2020-01-01T00:00:00+00:00",
                ),
            )
            database.execute(
                "INSERT INTO comments VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    "bili_test",
                    "video",
                    "7",
                    1,
                    "2",
                    "",
                    "3",
                    "旧作者",
                    0,
                    0,
                    0,
                    r"只在数据库中 C:\Users\private\cookie.txt",
                    1,
                    101,
                    "2020-01-02",
                    "2020-01-02T00:00:00+00:00",
                ),
            )
            database.commit()
        result = import_legacy_database(
            self.store,
            legacy,
            source_key="old",
            label="旧数据库",
            observed_at="2020-01-02T00:00:00+00:00",
            platform="bilibili",
            target_id="bili_test",
        )
        self.assertEqual(result["comment"], 2)
        with self.store.connection() as connection:
            hits_1 = connection.execute(
                "SELECT body FROM search_fts WHERE search_fts MATCH ?", ('"原件里的新正文"',)
            ).fetchall()
            hits_old = connection.execute(
                "SELECT body FROM search_fts WHERE search_fts MATCH ?", ('"旧数据库正文"',)
            ).fetchall()
            hits_missing = connection.execute(
                "SELECT body FROM search_fts WHERE search_fts MATCH ?", ('"只在数据库中"',)
            ).fetchall()
        self.assertEqual(len(hits_1), 1)
        self.assertEqual(hits_old, [])
        self.assertEqual(len(hits_missing), 1)
        public_store, _ = build_public_store(self.store, self.root / "public-legacy")
        with public_store.connection() as connection:
            public_body = connection.execute(
                """
                SELECT body FROM legacy_observations
                WHERE kind='comment' AND item_key LIKE '%:2'
                """
            ).fetchone()["body"]
        self.assertNotIn(r"C:\Users", public_body)
        self.assertIn("[private-path]", public_body)


if __name__ == "__main__":
    unittest.main()
