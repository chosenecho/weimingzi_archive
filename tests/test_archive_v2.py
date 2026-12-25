from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from scripts.archive_v2 import ArchiveStore, ArchiveV2Error
from scripts.archive_v2.audit import audit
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
        self.assertEqual(self.store.video_metadata("BV1demo_p2"), info)
        with self.assertRaises(ArchiveV2Error):
            self.store.video_metadata("BV1demo")

    def test_metadata_requires_unambiguous_target_and_checks_blob(self):
        for i, target in enumerate(("one", "two")):
            self.write("demo.info.json", json.dumps({"id": "Demo", "extra": target}))
            self.store.ingest_tree(
                self.source, platform="youtube", target_id=target, delivery_key=target,
                sequence=i, observed_at="2026-01-01T00:00:00Z",
            )
        with self.assertRaisesRegex(ArchiveV2Error, "Ambiguous"):
            self.store.video_metadata("Demo")
        with self.assertRaisesRegex(ArchiveV2Error, "No video"):
            self.store.video_metadata("Demo", platform="bilibili")
        self.assertEqual(self.store.video_metadata("Demo", target_id="one")["extra"], "one")
        row, = self.store.current_file_versions(target_id="one")
        self.store.blob_path(row["sha256"]).write_bytes(b"{}")
        with self.assertRaisesRegex(ArchiveV2Error, "checksum"):
            self.store.video_metadata("Demo", target_id="one")

    def test_chapter_search_latest_version_rebuild_and_public_metadata(self):
        info = {"id": "BVdemo", "description": "原始简介", "secret": "private-only",
                "extra": {"opaque": "9007199254740993"},
                "chapters": [None, {}, {"title": 42}, {"title": "旧章节标题"}]}
        self.write("demo.info.json", json.dumps(info))
        self.ingest("first", 0)
        self.assertTrue(self.store.search("旧章节标题"))
        info["chapters"] = [{"title": "开场"}, {"title": "历史唯物主义"}]
        self.write("demo.info.json", json.dumps(info))
        self.ingest("second", 1)
        self.assertEqual(self.store.video_metadata("BVdemo"), info)
        with self.store.connection() as db:
            self.assertEqual(db.execute("SELECT DISTINCT body FROM records").fetchone()[0], "原始简介")
        public, _ = build_public_store(self.store, self.root / "public")
        metadata = public.video_metadata("BVdemo")
        self.assertNotIn("secret", metadata)
        self.assertEqual(metadata["extra"], info["extra"])
        for store in (self.store, public):
            self.assertFalse(store.search("旧章节标题"))
            for word in ("历史唯物主义", "开场", "原始简介"):
                hit, = store.search(word)
                self.assertEqual((hit["kind"], hit["item_key"]), ("video", "BVdemo"))
                self.assertIn(word, hit["snippet"])

    def test_metadata_cli_and_old_video_index(self):
        info = {"id": "BVdemo_p1", "chapters": [{"title": "章节检索样本"}], "extra": [1, False]}
        self.write("demo.info.json", json.dumps(info))
        self.ingest("old", 0)
        with self.store.connection() as db, db:
            db.execute("UPDATE search_fts SET body='' WHERE kind='video'")
        self.assertFalse(self.store.search("章节检索样本"))
        cli = Path(__file__).resolve().parents[1] / "scripts/archive_v2.py"

        def run(command, *args):
            return json.loads(subprocess.check_output(
                [sys.executable, "-X", "utf8", str(cli), command, str(self.store.root), *args]
            ))

        self.assertEqual(run("metadata", "BVdemo_p1", "--target", "bili_test"), info)
        for _ in range(2):
            self.assertEqual(run("reindex-videos"), {"videos": 1})
            hit, = run("search", "章节检索样本")
            self.assertEqual(hit["item_key"], "BVdemo_p1")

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

    def test_companion_comment_identity_and_legacy_arrays(self) -> None:
        self.write("articles/old/article.json", '{"cv_id": 101, "meta": {"title": "标题"}}')
        self.write("articles/old/comments.md", "评论正文")
        self.write("articles/old/comments.json", json.dumps([
            {"rpid": 77, "root": 0, "content": {"message": "评论正文"}},
            {"rpid": 79, "root": 77, "parent": 78, "member": {"mid": 42}},
        ]))
        self.write("dynamics/a/dynamic.json", json.dumps({
            "id_str": "200", "basic": {"comment_type": 11, "comment_id_str": "201"},
        }))
        self.write("dynamics/a/comments.json", '[{"rpid":77}]')
        self.write("dynamics/b/dynamic.json", '{"id_str":"202"}')
        self.write("dynamics/b/comments.json", '{"top":[{"rpid":77}]}')
        self.write("dynamics/c/comments.json", '[{"rpid":77,"oid":"203","type":11}]')
        self.write("dynamics/d/comments.json", '{"oid":"204","type":1,"top":[{"rpid":77}]}')
        self.write("other/x/comments.json", '[{"rpid":999}]')
        self.write("comments/12-102.md", "独立评论")
        self.assertEqual(self.ingest("companions", 0)["new_comments"], 6)
        with self.store.connection() as connection:
            rows = list(connection.execute("SELECT * FROM comments ORDER BY oid,rpid"))
            roles = dict(connection.execute("SELECT relpath,role FROM file_versions"))
        self.assertEqual(roles["articles/old/comments.md"], "comment_markdown")
        self.assertEqual(roles["comments/12-102.md"], "comment_markdown")
        self.assertEqual(roles["other/x/comments.json"], "json")
        self.assertEqual(
            [(r["carrier_kind"], r["rtype"], r["oid"]) for r in rows],
            [("article", 12, "101"), ("article", 12, "101"), ("dynamic", 11, "201"),
             ("dynamic", 17, "202"), ("dynamic", 11, "203"), ("dynamic", 1, "204")],
        )
        self.assertEqual(rows[0]["root_rpid"], "77")
        self.assertEqual(json.loads(rows[0]["inferred_json"])["oid"], "adjacent-json")
        self.assertEqual((rows[1]["root_rpid"], rows[1]["parent_rpid"], rows[1]["is_up"]),
                         ("77", "78", 1))
        self.assertEqual(len(self.store.search("评论正文")), 1)

    def test_nul_text_search_upgrade_and_audit(self):
        text = "这是隐喻\0\0\0性的吗[哦呼]"
        path = self.write("articles/old/comments.json", json.dumps([
            {"oid": "101", "rpid": 1, "content": text}
        ]))
        raw = path.read_bytes()
        self.write("demo [BV1test].info.json", json.dumps({
            "id": "BV1test", "title": "测\0试标题", "description": "开头\0后半部分",
        }))
        self.ingest("nul", 0)
        self.assertEqual(len(self.store.search("隐喻性")), 1)
        self.assertEqual(len(self.store.search("测试标题")), 1)
        self.assertEqual(len(self.store.search("后半部分")), 1)
        with self.store.connection() as db:
            db.execute("DELETE FROM meta WHERE key='search_version'")
            db.execute("UPDATE search_fts SET body='这是隐喻' WHERE kind='comment'")
            db.commit()
        self.assertFalse(audit(self.store)["ok"])
        self.assertTrue(self.store.upgrade_search())
        self.assertFalse(self.store.upgrade_search())
        self.assertEqual(len(self.store.search("性的吗")), 1)
        with self.store.connection(read_only=True) as db:
            self.assertEqual(db.execute("SELECT body FROM comments").fetchone()[0], text)
            digest = db.execute("SELECT sha256 FROM file_versions WHERE role='comments'").fetchone()[0]
            self.assertEqual(self.store.blob_path(digest).read_bytes(), raw)
        before = self.store.database.read_bytes()
        probes = ["隐喻性", "喻性的", "性的吗", "的吗[", "吗[哦", "[哦呼", "哦呼]"]
        result = audit(self.store, probes=probes, baseline=self.store.database)
        self.assertTrue(result["ok"], result)
        self.assertEqual(self.store.database.read_bytes(), before)
        self.assertEqual(result["history"]["missing_files"], 0)
        self.store.blob_path(digest).write_bytes(b"broken")
        self.assertIn("objects", audit(self.store)["failures"])

    def test_rebuild_rollback_and_missing_keys(self):
        self.write("demo [BV1test].info.json", '{"id":"BV1test","title":"测试标题"}')
        self.ingest("demo", 0)
        with self.store.connection() as db:
            db.execute("CREATE TRIGGER reject_key BEFORE INSERT ON search_keys "
                       "BEGIN SELECT RAISE(ABORT, 'rejected'); END")
            db.commit()
        import sqlite3
        with self.assertRaises(sqlite3.IntegrityError):
            self.store.upgrade_search(force=True)
        self.assertEqual(len(self.store.search("测试标题")), 1)
        with self.store.connection() as db:
            db.execute("DELETE FROM search_keys")
            db.commit()
        self.assertIn("search", audit(self.store)["failures"])

    def test_flat_comment_bodies_and_newer_versions(self) -> None:
        path = "articles/old/comments.json"
        self.write(path, json.dumps([
            {"oid": "101", "rpid": 1, "content": "历史正文"},
            {"oid": "101", "rpid": 2, "content": "保留正文"},
            {"oid": "101", "rpid": 3, "content": ""},
        ]))
        self.ingest("flat", 0)
        self.assertEqual(len(self.store.search("保留正文")), 1)
        self.write(path, json.dumps([
            {"oid": "101", "rpid": 1, "content": {"message": "新版正文"}},
        ]))
        self.ingest("newer", 1)
        self.assertEqual(len(self.store.search("保留正文")), 1)
        self.assertEqual(len(self.store.search("新版正文")), 1)
        self.assertFalse(self.store.search("历史正文"))
        with self.store.connection() as db:
            db.execute("INSERT INTO search_fts(search_fts) VALUES('integrity-check')")
            self.assertEqual([r[0] for r in db.execute("SELECT body FROM comments ORDER BY id")],
                             ["历史正文", "保留正文", "", "新版正文"])

    def test_original_thread_ids_and_inferred_parent(self) -> None:
        self.write("dynamics/post/comments.json", json.dumps([
            {"oid": "51", "rpid": 12, "root": 0, "replies": [
                {"rpid": 13}, {"rpid": 14, "root": 12, "parent": 13},
            ]},
            {"oid": "51", "rpid": 15, "root_rpid": "12", "parent_rpid": "14"},
        ]))
        self.ingest("thread", 0)
        with self.store.connection() as db:
            rows = db.execute("SELECT rpid,root_rpid,parent_rpid FROM comments ORDER BY rpid")
            self.assertEqual(list(map(tuple, rows)), [
                ("12", "12", ""), ("13", "12", "12"),
                ("14", "12", "13"), ("15", "12", "14"),
            ])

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



if __name__ == "__main__":
    unittest.main()
