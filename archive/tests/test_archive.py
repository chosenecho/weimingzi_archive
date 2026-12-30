"""All tests use temporary synthetic sources. No publisher, media parser or network."""
from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import archive
from filing import timestamp
import library
import storage

B = "bilibili/bili_23191782/"
Y = "youtube/yt_wujixuanshi/"


class Archive(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.src = self.root / "交付"
        self.lib = self.root / "馆藏库"
        self.out = self.root / "还原"
        self.src.mkdir()

    def put(self, name, data=b"data"):
        path = self.src / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data if isinstance(data, bytes) else json.dumps(data, ensure_ascii=False).encode())
        return path

    def receive(self, **options):
        return library.receive(self.src, self.lib, **options)

    def query(self, sql, args=()):
        with library.connect(self.lib) as db:
            return [dict(x) for x in db.execute(sql, args)]

    def read(self, key):
        platform, target, path = storage.key_parts(key)
        row, = self.query("SELECT * FROM inventory WHERE platform=? AND target_id=? AND source_path=?",
                          (platform, target, path))
        return row

    def cli(self, *args):
        out, err = StringIO(), StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            rc = archive.main([str(v) for v in args])
        return rc, out.getvalue(), err.getvalue()

    def test_realistic_group(self):
        stem = B + "2020 - 某课 [BVabc]"
        self.put(stem+".info.json", dict(id="BVabc", title="某课", _type="playlist"))
        for i in range(1, 4):
            part = B + f"2020 - 某课 p{i} [BVabc_p{i}]"
            self.put(part+".info.json", dict(id=f"BVabc_p{i}", aid=22, title=f"课{i}", upload_date="20200102"))
            for ext in (".mkv", ".m4a", ".jpg", ".danmaku.xml"):
                self.put(part+ext)
        self.put(B+"comments/1-22.json", {"unknown": [1, 2]})
        self.receive()
        self.assertEqual(library.summary(self.lib)["works"], {"video": 1})
        self.assertEqual(self.read(B+"comments/1-22.json")["code"], "BVabc")
        key = B + "2020 - 某课 p2 [BVabc_p2].zh-CN.srt"
        self.put(key, b"\xef\xbb\xbf\r\n")
        with patch.object(storage, "digest", wraps=storage.digest) as read:
            report = self.receive(selected=[key])
            self.assertEqual(report["offered"], 1)
            self.assertEqual([x.args[0] for x in read.call_args_list], [self.src/key])
        row = self.read(key)
        self.assertEqual((row["part"], row["language"], row["title"]), ("P2", "zh-CN", "某课"))
        self.assertEqual(library.restore(self.lib, self.out, code="BVabc", part="P2", role="subtitle")["files"], 1)
        self.assertEqual((self.out/key).read_bytes(), (self.src/key).read_bytes())
        self.assertFalse(list(self.out.rglob("*.mkv")))

    def test_closed_world(self):
        for key in ["bilibili/unknown/a", "foreign/xyz/file", B+"config.yaml", B+"cookies/foo",
                    Y+"tmpfe0w4aly/audio.m4a", Y+"a.part", B+"foo.db", B+"x.ytdl", B+"state/x"]:
            self.put(key)
        self.put(B+"new.custom", b"arbitrary")
        r = self.receive()
        self.assertEqual(len(r["skipped"]), 9)
        self.assertEqual(self.read(B+"new.custom")["warning"], "unassigned")
        self.assertEqual(r["copied"], 1)
        self.assertEqual(self.receive(selected=[])["offered"], 0)

    def test_explicit_carrier_precedes_discussion_number(self):
        self.put(B+"BVdemo.info.json", dict(id="BVdemo", aid=22))
        for rt, oid in [(1,22),(14,33),(11,44),(17,55)]:
            k = B+f"comments/{rt}-{oid}"
            self.put(k+".json",dict(oid=str(oid), type=rt, carrier_kind="dynamic",
                                    source_url="https://t.bilibili.com/12345678"))
            self.put(k+".md",b"original")
        self.receive()
        files = self.query("SELECT kind,code,stored_path FROM inventory WHERE role='comment'")
        self.assertEqual(len(files),8)
        for row in files:
            self.assertEqual((row["kind"],row["code"]),("dynamic","12345678"))
            self.assertIn("/动态/12345678/评论/",row["stored_path"])
        self.assertEqual(library.restore(self.lib,self.out,code="12345678")["files"],8)

    def test_comment_conflict_or_untrusted_url_kept_separately(self):
        self.put(B+"BVdemo.info.json", dict(id="BVdemo", aid=22))
        first,second = B+"comments/1-22.json",B+"comments/1-23.json"
        self.put(first,dict(oid="22",type=1,carrier_kind="dynamic",
                            source_url="https://t.bilibili.com.invalid/123"))
        self.put(second,dict(oid="22",type=1,carrier_kind="video",
                             source_url="https://www.bilibili.com/video/BVdemo"))
        self.receive()
        self.assertEqual(self.read(first)["kind"],"comments")
        self.assertEqual(self.read(second)["warning"],"comment_key_mismatch")
        self.assertEqual(self.read(second)["kind"],"comments")

    def test_verbatim_and_no_dependencies(self):
        raw = b'{ "id": "BVx", "http_headers": {"test":"fixture"}, "new":true, "view_count":5 }\r\n'
        key = B+"BVx.info.json"
        source = self.put(key, raw)
        self.receive()
        stored = self.lib / self.read(key)["stored_path"]
        self.assertFalse(stored.samefile(source))
        self.assertEqual(stored.read_bytes(), raw)
        self.src.rename(self.root/"offline")
        self.assertEqual(library.restore(self.lib, self.out)["files"], 1)
        self.assertEqual((self.out/key).read_bytes(), raw)

    def test_same_path_changed_is_not_a_content_decision(self):
        k = B+"BVtest.info.json"
        self.put(k, {"id":"BVtest", "view_count":1})
        self.receive()
        first = self.lib/self.read(k)["stored_path"]
        self.put(k, {"id":"BVtest", "view_count":12})
        self.assertEqual(self.receive()["same_path_changed"], 1)
        self.assertNotEqual(first.read_bytes(), (self.lib/self.read(k)["stored_path"]).read_bytes())
        self.assertEqual(library.summary(self.lib)["retained"], 1)
        self.assertEqual(library.verify(self.lib)["verified"], 2)
        self.assertEqual(library.restore(self.lib, self.out)["files"], 1)
        self.assertEqual((self.out/k).read_bytes(), (self.src/k).read_bytes())

    def test_same_title_independent_targets_and_paths(self):
        for prefix, code in [(B, "BVx"), (Y, "abcdefghijk")]:
            for i in (1, 2):
                self.put(prefix+f"v{i}/intro.info.json", {"title":"same","id":code})
        self.receive()
        self.assertEqual(library.summary(self.lib)["works"], {"video":2})
        self.assertEqual(len({r["stored_path"] for r in self.query("select * from inventory")}), 4)
        self.assertEqual(library.restore(self.lib, self.out)["files"], 4)

    def test_comment_only_without_videos(self):
        k = Y+"comments/status/-foo0123456.json"
        self.put(k, dict(status="closed", id="-foo0123456"))
        self.put(B+"comments/1-32.json", b'{ "arbitrary": true }')
        self.receive()
        self.assertEqual(self.read(k)["role"], "comment_status")
        self.assertEqual(self.read(B+"comments/1-32.json")["kind"], "comments")
        self.assertEqual(len(self.query("SELECT * FROM inventory")), 2)

    def test_dynamic_and_article(self):
        raw = B+"dynamics/strange/dynamic.json"
        self.put(raw, {"id_str":"123456789012345678901", "modules":{"module_author":{"pub_ts":"1731703527"}}})
        self.put(B+"dynamics/strange/dynamic.md", b"![a](images/a.jpg)")
        self.put(B+"dynamics/strange/images/a.jpg")
        self.put(B+"articles/name/article.json", dict(cv_id="2",meta={"title":"文","publish_time":1700000000}))
        self.receive()
        self.assertEqual(self.read(raw)["published"], "2024-11-16")
        self.assertEqual(self.read(raw)["code"], "123456789012345678901")
        self.assertEqual(self.read(B+"articles/name/article.json")["published"], "2023-11-15")
        self.assertEqual(timestamp(-2), "")
        self.assertTrue((self.lib/self.read(raw)["stored_path"]).with_name("images").joinpath("a.jpg").is_file())

    def test_music_community_registry_profile(self):
        for k in (B+"audio/au123/au123.m4a", B+"audio/au123/cover.jpg", B+"audio/registry.json",
                  B+"comment_images/objects/ab/file.jpg", B+"card_images/links.json",
                  Y+"community/k/post.md", B+"profile/collections.json", B+"favorites/fav_42_x.json"):
            self.put(k)
        self.put(B+"audio/au123/au123.json", {"id":123,"title":"音乐"})
        self.receive()
        self.assertEqual(self.read(B+"audio/au123/cover.jpg")["title"], "音乐")
        self.assertEqual(self.read(B+"comment_images/objects/ab/file.jpg")["kind"],"attachments")
        self.assertEqual(self.read(Y+"community/k/post.md")["code"],"k")
        self.assertEqual(self.read(B+"favorites/fav_42_x.json")["code"],"42")
        self.assertEqual(library.restore(self.lib, self.out)["files"], 9)

    def test_malformed_saved_without_invention(self):
        p = self.put(B+"malformed.info.json", b"{")
        self.receive()
        row = self.read(B+"malformed.info.json")
        self.assertEqual(row["warning"],"invalid_metadata")
        self.assertEqual((self.lib/row["stored_path"]).read_bytes(),p.read_bytes())

    def test_exact_dotted_stem(self):
        self.put(B+"family.zh.info.json", dict(id="BVdemo"))
        k = B+"family.zh.srt"
        self.put(k)
        self.receive()
        self.assertEqual(self.read(k)["language"], "")
        self.assertEqual(self.read(k)["code"], "BVdemo")

    def test_hardlinks_explicit_only(self):
        k = B+"BVdemo.mkv"
        source = self.put(k)
        other = self.put(B+"BVdemo.srt")
        r = self.receive(link_media=True)
        self.assertEqual((r["copied"],r["linked"]), (1,1))
        self.assertTrue((self.lib/self.read(k)["stored_path"]).samefile(source))
        self.assertFalse((self.lib/self.read(B+"BVdemo.srt")["stored_path"]).samefile(other))
        self.assertEqual(library.restore(self.lib, self.out, link_media=True)["linked"], 1)
        self.assertTrue((self.out/k).samefile(source))
        source.write_bytes(b"upstream in-place edit")
        self.assertEqual(len(library.verify(self.lib)["damaged"]), 1)
        with self.assertRaises(ValueError):
            self.receive(link_media=True)

    def test_interrupted_copy_and_resume(self):
        self.put(B+"BVdemo.srt")
        with patch("library._work", side_effect=RuntimeError("interruption")):
            with self.assertRaises(RuntimeError):
                self.receive()
        self.assertEqual(library.summary(self.lib)["files"],0)
        self.assertEqual(len(library.verify(self.lib)["unregistered"]),1)
        self.assertEqual(self.receive()["recovered"],1)
        self.assertEqual(library.verify(self.lib)["unregistered"],[])

    def test_repeat_and_absence(self):
        k = B+"BVdemo.zh.srt"
        f = self.put(k)
        self.receive()
        with patch.object(storage, "digest",side_effect=AssertionError("rehash")):
            self.assertEqual(self.receive()["reused"], 1)
        f.unlink()
        self.receive()
        self.assertEqual(library.summary(self.lib)["files"],1)
        with self.assertRaises(ValueError):
            library.restore(self.lib,self.out,code="not-there")
        self.assertFalse(self.out.exists())
        library.restore(self.lib,self.out)
        self.assertEqual(library.restore(self.lib,self.out)["reused"],1)
        (self.out/k).write_bytes(b"keep")
        with self.assertRaises(ValueError):
            library.restore(self.lib,self.out)
        self.assertEqual((self.out/k).read_bytes(),b"keep")

    def test_snapshot_reader_releases_its_lock_before_streaming(self):
        self.put(B+"BVone.mp4")
        self.put(B+"BVtwo.mp4")
        self.receive()
        with library.connect(self.lib) as db:
            snapshot = iter(library.rows(db))
            first = next(snapshot)
            with library.connect(self.lib, create=True) as writer:
                writer.execute("PRAGMA busy_timeout=30")
                with writer:
                    writer.execute("UPDATE files SET warning='fixture' WHERE code=?", (first["code"],))
            self.assertEqual(len(list(snapshot)),1)
        info = library.summary(self.lib)
        self.assertEqual(info["warnings"], {"fixture":1})
        self.assertEqual(info["works"], {"video":2})
        self.assertEqual(info["files"],2)

    def test_distributed_catalog_can_receive_a_local_supplement(self):
        first = B+"BVone.zh.srt"
        self.put(first)
        self.receive()
        with library.connect(self.lib, create=True) as db:
            with db:
                db.execute("ALTER TABLE files ADD COLUMN asset TEXT NOT NULL DEFAULT ''")
                db.execute("UPDATE files SET source_stamp='', stored_stamp='', asset='part-001.zip'")
        self.put(B+"BVone.en.srt", b"another track")
        report = self.receive()
        self.assertEqual((report["reused"],report["copied"]),(1,1))
        self.assertEqual(self.query("SELECT asset FROM files ORDER BY language"),
                         [{"asset":""},{"asset":"part-001.zip"}])
        self.assertEqual(library.verify(self.lib)["verified"],2)
        self.assertEqual(library.restore(self.lib,self.out)["files"],2)

    def test_unsafe_and_overlap(self):
        self.put(B+"keep.srt")
        for bad in ("../x", B+"../escape", B+"C:/temp", B+"con.txt", "youtube/bad/a", B+"KEEP.srt"):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                self.receive(selected=[bad])
        with self.assertRaises(ValueError):
            library.receive(self.src,self.src/"nested")
        self.receive()
        with self.assertRaises(ValueError):
            library.restore(self.lib,self.lib/"output")

    def test_reparse_point(self):
        outside = self.root/"outside"
        outside.mkdir()
        path = self.src/B/"link"
        path.parent.mkdir(parents=True)
        if os.name == "nt":
            import _winapi
            _winapi.CreateJunction(str(outside),str(path))
        else:
            path.symlink_to(outside, target_is_directory=True)
        with self.assertRaises(ValueError):
            self.receive()

    def test_cli(self):
        self.put(B+"BVx.srt")
        keys = self.root/"keys.json"
        keys.write_text(json.dumps([B+"BVx.srt"]))
        self.assertEqual(self.cli("receive",self.lib,self.src,"--only",keys)[0],0)
        self.assertEqual(self.cli("status",self.lib)[0],0)
        self.assertEqual(self.cli("verify",self.lib)[0],0)
        self.assertEqual(self.cli("restore",self.lib,self.out,"--id","BVx")[0],0)
        self.assertEqual(self.cli("restore",self.lib,self.out,"--id","BVzz")[0],1)
        (self.lib/"馆藏"/"unexpected").write_bytes(b"unknown")
        self.assertEqual(self.cli("verify",self.lib)[0],2)
        self.assertTrue((self.lib/"馆藏"/"unexpected").exists())

    def test_ordinary_restore_of_link_is_independent(self):
        k = B+"BVsample.mp4"
        p = self.put(k, b"first file")
        self.receive(link_media=True)
        p.unlink()
        self.src.rename(self.root/"old")
        self.assertEqual(library.restore(self.lib, self.out)["copied"], 1)
        stored = self.lib/self.read(k)["stored_path"]
        self.assertFalse(stored.samefile(self.out/k))
        (self.out/k).write_bytes(b"changed copy")
        self.assertEqual(stored.read_bytes(), b"first file")

    def test_replacement_and_return_to_known_content(self):
        k = B+"BVsample.info.json"
        p = self.put(k, {"id":"BVsample","title":"原题"})
        self.receive()
        first = p.read_bytes()
        self.put(k, {"id":"BVsample","title":"后一次交付"})
        self.receive()
        p.write_bytes(first)
        self.assertEqual(self.receive(rehash=True)["reused"], 1)
        self.assertEqual(self.read(k)["title"], "原题")
        self.assertEqual(library.summary(self.lib)["retained"], 1)
        self.assertEqual(library.verify(self.lib)["verified"], 2)

    def test_rehash_finds_same_stamp_change(self):
        k = Y+"abcdef12345.en.vtt"
        p = self.put(k, b"abc")
        stat = p.stat()
        self.receive()
        p.write_bytes(b"def")
        os.utime(p, ns=(stat.st_atime_ns,stat.st_mtime_ns))
        self.assertEqual(self.receive(rehash=True)["same_path_changed"], 1)
        self.assertEqual((self.lib/self.read(k)["stored_path"]).read_bytes(), b"def")

    def test_unpaired_surrogate_cannot_prevent_intake(self):
        k = B+"BVsample.info.json"
        source = self.put(k, br'{"id":"BVsample","title":"\ud800"}')
        self.receive()
        self.assertEqual(self.read(k)["title"], "")
        self.assertEqual((self.lib/self.read(k)["stored_path"]).read_bytes(), source.read_bytes())

    def test_damaged_copy_does_not_leave_destination(self):
        k = B+"BVsample.zh.srt"
        self.put(k, b"original")
        self.receive()
        stored = self.lib/self.read(k)["stored_path"]
        stored.write_bytes(b"tampered")
        with self.assertRaises(ValueError):
            library.restore(self.lib, self.out)
        self.assertFalse((self.out/k).exists())
        self.assertFalse(list(self.out.rglob("*.tmp")))
        self.assertEqual(self.cli("verify",self.lib,"--id","BVabsent")[0],1)
        self.assertEqual(self.cli("verify",self.lib)[0],2)

    def test_receipt_requires_same_file_and_explicit_link(self):
        k = B+"BVsample.mp4"
        p = self.put(k, b"actual bytes")
        receipt = {k: dict(identity=[0]*5, sha256="0"*64)}
        result = self.receive(link_media=True, verified=receipt)
        self.assertNotIn("receipt_hits", result)
        self.assertEqual(self.read(k)["sha256"], storage.digest(p))

    def test_same_basename_in_two_directories_and_single_file_recovery(self):
        for sub in ["first", "second"]:
            self.put(B+sub+"/BVx.srt", sub.encode())
        self.receive()
        a, b = [self.read(B+sub+"/BVx.srt") for sub in ["first","second"]]
        self.assertNotEqual(a["stored_path"], b["stored_path"])
        self.assertEqual(library.restore(self.lib, self.out, code="BVx")["files"],2)
        for sub in ["first","second"]:
            self.assertEqual((self.out/B/sub/"BVx.srt").read_bytes(),sub.encode())
