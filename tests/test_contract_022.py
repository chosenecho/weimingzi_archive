"""Contract boundaries that require more than a byte-for-byte round trip."""

from contextlib import redirect_stdout
from io import BytesIO, StringIO
import hashlib
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from scripts.archive_v2 import ArchiveStore, ArchiveV2Error
from scripts.archive_v2 import contract, contract_check
from scripts.archive_v2.audit import compare_history
from scripts.archive_v2.content import markdown_text
from scripts.archive_v2.store import canonical_json
from scripts.archive_v2.extract import subtitle_text, video_identity
from scripts.ops import vmz_audit


class ContractTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.store = ArchiveStore.initialize(self.root / "archive")

    def deliver(self, files):
        seq = self.store.next_sequence()
        tree = self.root / str(seq)
        for name, data in files.items():
            file = tree / name
            file.parent.mkdir(parents=True, exist_ok=True)
            file.write_text(data if isinstance(data, str) else json.dumps(data), encoding="utf-8")
        self.store.ingest_tree(tree, platform="bilibili", target_id="bili_23191782",
                               target_uid="42", delivery_key=str(seq), sequence=seq,
                               observed_at="2026-01-01T00:00:00Z")

    def rows(self, sql):
        with self.store.connection(read_only=True) as db:
            return list(map(tuple, db.execute(sql)))

    def test_subtitle_cues(self):
        vtt = ("\ufeffWEBVTT\nKind: captions\nLanguage: en\n\nNOTE private\nsecret\n\n"
               "STYLE\n::cue {color:red}\n\nREGION\nid:r1\n\ncue-aa\n"
               "00:01.000 --> 00:02.000 align:start\n2026\n<b>Hello</b>\n\n"
               "2\n00:00:02.000 --> 00:00:03.000\n123\n")
        self.assertEqual(subtitle_text(vtt, "vtt"), "2026\nHello\n123")
        self.assertEqual(subtitle_text("1\n00:01,000 --> 00:02,000\n42\n\n"
                                       "2\n00:00:02,000 --> 00:00:03,000\n2026", "srt"),
                         "42\n2026")

    def test_media_prefixes_and_parts(self):
        vid = "BV17x411w7KC_p2"
        self.deliver({f"{p}/clip.info.json": {"id": vid, "cid": 23}
                      for p in ("profile", "articles", "dynamics", "favorites", "comments")})
        self.deliver({"comments/clip.comments.json": {"top": [{"rpid": 7}]}})
        self.assertEqual(self.rows("SELECT item_key,json_extract(payload_json,'$.aid') "
                                   "FROM records WHERE kind='video'"), [(vid, "170001")] * 5)
        self.assertEqual(self.rows("SELECT carrier_kind,rtype,oid FROM comments"),
                         [("video", 1, "170001")])
        self.assertEqual(video_identity({"display_id": vid})[0], "170001")
        self.assertEqual(video_identity({"aid": 44, "bvid": vid})[0], "44")
        self.assertEqual(video_identity({"id": "BVshort_p2", "cid": 11})[0], "")

    def test_article_markdown_edits_and_fallback(self):
        self.assertEqual(markdown_text("# Title\r\r\n\r\nBody"), "Title\n\nBody")
        name = "articles/old/article."
        self.deliver({name + "json": {"meta": {"id": "cv17", "summary": "摘要"},
                                     "opus_detail": {}, "html_text": " ",
                                     "view": {"content": "<p>正文关键词</p>"}}})
        self.assertEqual(len(self.store.search("正文关键词")), 1)
        self.deliver({name + "md": "# [手工关键词](link)\n![图片](url)",
                      "articles/alone/article.md": "无编号孤稿"})
        self.assertEqual(len(self.store.search("手工关键词")), 1)
        self.assertFalse(self.store.search("正文关键词"))
        self.assertEqual(self.rows("SELECT item_key,body,json_extract(payload_json,'$.json_body') "
                                   "FROM records"), [("17", "手工关键词", "正文关键词")])
        self.deliver({name + "md": "![image](url)"})
        self.assertEqual(len(self.store.search("正文关键词")), 1)
        self.assertFalse(self.store.search("手工关键词"))

    def test_directory_reuse_and_standalone_files(self):
        self.deliver({"articles/a/article.json": {"cv_id": 1},
                      "articles/a/article.md": "第一篇手稿",
                      "clip.comments.json": [{"rpid": 1}],
                      "list.info.json": {"id": "L", "entries": []},
                      "profile/profile.json": {"uid": 42},
                      "profile/collections.json": [{"series_id": 2}]})
        self.deliver({"articles/a/article.json": {"cv_id": 2, "meta": {"summary": "第二篇摘要"}}})
        self.assertEqual(self.rows("SELECT body FROM records WHERE kind='article' ORDER BY item_key"),
                         [("第一篇手稿",), ("第二篇摘要",)])
        self.assertEqual(self.rows("SELECT carrier_kind,rtype FROM comments"), [("video", 1)])
        self.assertEqual(self.rows("SELECT kind FROM records WHERE item_key='L'"), [("playlist",)])
        self.assertEqual(self.rows("SELECT json_extract(payload_json,'$.collection_count') "
                                   "FROM records WHERE kind='profile'"), [(1,)])

    def test_historical_comment_correction_must_match_original(self):
        self.deliver({"clip.info.json": {"id": "BV17x411w7KC"},
                      "clip.comments.json": [{"rpid": 2, "rtype": 1, "oid": "170001",
                                              "content": "original"}]})
        import sqlite3
        old = self.root / "baseline.sqlite"
        with self.store.connection() as db:
            old_db = sqlite3.connect(old)
            try:
                db.backup(old_db)
                payload = json.loads(old_db.execute("SELECT payload_json FROM comments").fetchone()[0])
                inferred = payload["_archive_v2"]["inferred"]
                del inferred["oid"]
                inferred["type"] = "adjacent-json"
                old_db.execute("UPDATE comments SET oid='',payload_json=?", (canonical_json(payload),))
                old_db.execute("UPDATE records SET item_key='clip.comments.json' WHERE kind='comment_bundle'")
                old_db.commit()
            finally:
                old_db.close()
            result = compare_history(db, old, [])
            self.assertEqual(result["corrected_comment_oids"], 1)
            self.assertEqual(result["missing_records"], 0)
            for field in ("body", "oid"):
                db.execute(f"UPDATE comments SET {field}='changed'")
                self.assertEqual(compare_history(db, old, [])["missing_or_changed_comments"], 1)
                db.rollback()

    def test_collection_positions_and_image_filter(self):
        unknown = {"meta": {"season_id": 2, "series_id": 7, "extra": 42}}
        items = [unknown, unknown, {"name": "empty"}, {"series_id": 7}]
        self.deliver({"profile/profile.json": {"uid": 42, "collections": items},
                      "profile/collections.json": items,
                      "articles/a/images/empty.jpg": "", "articles/a/images/a.avif": "x",
                      "articles/a/images/b.png.part": "x", "articles/a/images/c.txt": "x",
                      "dynamics/a/images/x.gif": "x", "videos/images/demo.jpg": "x"})
        rows = self.rows("SELECT item_key,payload_json FROM records WHERE kind='collection'")
        self.assertEqual(len(set(k for k, _ in rows)), 4)
        self.assertEqual([json.loads(v)["raw"] for k, v in rows if k.startswith("unknown:")],
                         items[:3])
        self.assertEqual(self.rows("SELECT count(*) FROM records WHERE kind='image' "
                                   "AND json_extract(payload_json,'$.image_kind')='inline'"), [(2,)])
        self.assertEqual(self.rows("SELECT count(*) FROM file_versions WHERE size=0"), [(1,)])

    def test_comment_flags_and_historical_merge(self):
        self.deliver({"comments/77-55.json": {"pinned": [{"rpid": 1, "member": {"mid": 42},
                                                          "content": "旧评论"}],
                                              "top": [{"rpid": 9, "content": "历史保留"}]}})
        bundle = {"type": 77, "oid": "55", "carrier_kind": "dynamic",
                  "top": [{"rpid": 1, "content": "新评论"}, {"rpid": 2, "replies": [
                      {"rpid": 3, "member": {"mid": 42}}]}, {"rpid": 4, "up_action": {"reply": True}}]}
        self.deliver({"comments/77-55.json": bundle})
        self.assertFalse(self.store.search("旧评论"))
        self.assertEqual(len(self.store.search("历史保留")), 1)
        self.assertEqual(self.rows("SELECT item_key,is_pinned,has_up_reply "
                                   "FROM current_comment_flags ORDER BY item_key"),
                         [(":77:55:9", 0, 0), ("dynamic:77:55:1", 1, 1), ("dynamic:77:55:2", 0, 1),
                          ("dynamic:77:55:3", 0, 0), ("dynamic:77:55:4", 0, 1)])
        self.store.upgrade_search(force=True)
        self.assertFalse(self.store.search("旧评论"))
        self.deliver({"comments/77-55.json": dict(bundle, carrier_kind="video")})
        self.assertFalse(self.store.search("旧评论"))
        self.assertEqual(len(self.store.search("新评论")), 1)

    def test_upgrade_atomic_and_idempotent(self):
        self.deliver({"v.srt": "1\n00:01,000 --> 00:02,000\n2026\n"})
        with self.store.connection() as db:
            db.execute("DELETE FROM meta WHERE key='contract_sha256'")
            db.execute("DELETE FROM records")
            db.commit()
        original = self.rows("SELECT sha256 FROM file_versions")
        with patch.object(contract, "_digest_file", return_value="bad"), \
                self.assertRaises(ArchiveV2Error):
            self.store.upgrade_search()
        self.assertFalse(self.rows("SELECT 1 FROM meta WHERE key='contract_sha256'"))
        self.assertTrue(self.store.upgrade_search())
        self.assertFalse(self.store.upgrade_search())
        self.assertEqual(len(self.store.search("2026")), 1)
        self.assertEqual(self.rows("SELECT sha256 FROM file_versions"), original)

    def test_contract_change_and_network_failure(self):
        doc = self.root / "DATA_CONTRACT.md"
        doc.write_bytes(b"test\r\n")
        with patch.object(contract, "DIGEST", hashlib.sha256(b"test\n").hexdigest()), \
                patch("urllib.request.urlopen", return_value=BytesIO(b"changed")):
            result = contract.check_contract(self.root, online=True)
            self.assertEqual(result["errors"], ["contract main changed"])
        with patch("urllib.request.urlopen", side_effect=OSError("sensitive")):
            result = contract.check_contract(self.root, online=True)
            self.assertEqual(result["errors"], ["contract local changed", "contract main unavailable"])
            self.assertNotIn("sensitive", str(result))

    def test_github_api_and_raw_fallback(self):
        with patch("urllib.request.urlopen", side_effect=[OSError(), BytesIO(b"contract")]) as read:
            self.assertEqual(contract_check._remote_document(contract.DIGEST)["source"], "raw")
            self.assertEqual(read.call_args_list[0].args[0].full_url, contract_check.API)
        with patch("urllib.request.urlopen", return_value=BytesIO(b"changed")) as read:
            self.assertEqual(contract_check._remote_document(contract.DIGEST)["status"], "changed")
            read.assert_called_once()

    def test_private_manifests_and_shared_threads(self):
        from scripts.archive_v2.snapshot import create_snapshot
        post = dict(type=1, oid="52", fetched_at="2025-02-01T00:00:00Z")
        self.deliver({".biliyt/manifests/legacy.comments.json": dict(post, top=[{"rpid": 4}]),
                      "series.comments.json": dict(post, top=[{"rpid": 1, "content": "视频原话"}]),
                      "dynamics/a/comments.json": dict(post, top=[{"rpid": 1, "content": "动态内容"}]),
                      "comments/17-52.json": dict(post, type=17, top=[{"rpid": 1, "content": "另一话题"}])})
        with self.assertRaises(ArchiveV2Error):
            create_snapshot(self.store, self.root / "unsafe", kind="public")
        self.assertEqual(self.rows("SELECT count(*) FROM comments"), [(3,)])
        self.assertTrue(self.store.search("视频原话"))
        self.assertFalse(self.store.search("动态内容"))
        self.deliver({"dynamics/a/comments.json": dict(post, fetched_at="2025-02-02T00:00:00Z",
                                                       top=[{"rpid": 1, "content": "动态更新"}])})
        self.assertFalse(self.store.search("视频原话"))
        self.assertTrue(self.store.search("动态更新"))
        self.assertTrue(self.store.search("另一话题"))
        self.store.upgrade_search(force=True)
        self.assertEqual(self.rows("SELECT count(*) FROM search_keys WHERE kind='comment'"), [(2,)])

    def test_profile_history_fallback_and_current(self):
        from scripts.archive_v2.snapshot import build_public_store
        a = dict(uid=42, user_info={"name": "旧名称", "birthday": "private-date"},
                 fetched_at="2025-01-01T00:00:00Z", snapshot_id="a")
        b = dict(a, fetched_at="2025-01-02T00:00:00Z", snapshot_id="b")
        self.deliver({"profile/snapshots/b.json": b, "profile/snapshots/a.json": a})
        self.assertEqual(self.rows("SELECT published_at FROM records WHERE kind='profile'"),
                         [(b["fetched_at"],)])
        self.deliver({"profile/profile.json": dict(a, user_info={"name": "新名称"})})
        self.assertEqual(self.rows("SELECT title FROM records WHERE kind='profile'"), [("新名称",)])
        self.assertEqual(self.rows("SELECT count(*) FROM profile_samples"), [(3,)])
        public, _ = build_public_store(self.store, self.root / "public")
        for row in public.current_file_versions():
            self.assertNotIn(b"private-date", public.blob_path(row["sha256"]).read_bytes())

    def test_partial_opus_and_string_reply_ids(self):
        self.deliver({"articles/a/article.json": {"cv_id": 2, "opus_detail": {
            "opus_id": 9007199254740993, "content": {"paragraphs": [
                {"para_type": 9, "text": {"nodes": [{"node_type": 90}]}},
                {"para_type": 1, "text": {"nodes": [{"text": "普通段落"}]}}]},
            "h5_content": "<h2>潮汐观测</h2><p>普通段落</p>"}},
            "comments/14-12.json": {"top": [{"rpid": 1, "replies": [
                {"rpid_str": "2", "mid_str": "42", "root_str": "1", "parent_str": "3"}]}]}})
        self.assertTrue(self.store.search("潮汐观测"))
        self.assertEqual(self.rows("SELECT root_rpid,parent_rpid,is_up FROM comments WHERE rpid='2'"),
                         [("1", "3", 1)])
        self.assertEqual(self.rows("SELECT has_up_reply FROM current_comment_flags ORDER BY item_key"),
                         [(1,), (0,)])

    def test_both_schedules_fail_on_drift_and_continue_other_checks(self):
        for full in (False, True):
            with patch.object(vmz_audit, "BASE", self.root), \
                    patch.object(vmz_audit, "run") as run, redirect_stdout(StringIO()), \
                    patch.object(vmz_audit, "check_contract",
                                 return_value={"errors": ["contract main changed"]}) as check:
                self.assertEqual(vmz_audit.main(full), 1)
                check.assert_called_once_with(vmz_audit.B, online=True)
                run.assert_called_once()
                report = json.loads((self.root / ("weekly.json" if full else "latest.json")).read_bytes())
                self.assertEqual(report["errors"], ["contract main changed"])
