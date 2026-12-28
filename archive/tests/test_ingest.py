from __future__ import annotations

import hashlib
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import ingest
import privacy
from manifest import canonical, sha

B = "bilibili/bili_23191782/"
Y = "youtube/yt_wujixuanshi/"


def put(root, name, content):
    path = root / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content if isinstance(content, bytes) else canonical(content))
    return path


class IntakeTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name)
        self.root = self.base / "downloads"
        self.work = self.base / "private"

    def test_ledger_includes_exclusions_and_unknown_files(self):
        original = put(self.root, B + "BVfoo.info.json", {"id": "BVfoo", "title": "讲义",
                         "http_headers": {"Authorization": "dummy"}, "filepath": "D:/local/path"})
        before = original.read_bytes()
        put(self.root, B + "独立.txt", b"unassociated")
        put(self.root, B + "cookies.txt", b"must not read")
        put(self.root, B + "incomplete.part", b"not ready")
        put(self.root, Y + "tmpabcd1234/audio.m4a", b"in progress")
        put(self.root, "bilibili/other/asset.json", b"foreign")
        intake = ingest.collect(self.root, self.work)
        intake.ready()
        report = intake.report(detail=True)
        self.assertEqual(report["input_files"], 5)
        self.assertEqual(report["completed"], 3)
        self.assertEqual(report["dispositions"], dict(redacted=1, excluded=1, original=1, temporary=2))
        self.assertEqual(report["other_trees"], {"foreign_tree": 1})
        self.assertEqual(intake.coverage()["warnings"]["unassociated"], 1)
        self.assertEqual(original.read_bytes(), before)
        self.assertEqual(json.loads(intake.sources[B + "BVfoo.info.json"].read_bytes()),
                         {"id": "BVfoo", "title": "讲义"})
        self.assertNotIn("dummy", str(report))
        self.assertNotIn("cookies.txt", str(report))
        self.assertNotIn(intake.originals[B + "BVfoo.info.json"]["sha256"], str(report))

    def test_unknowns_and_links_do_not_silently_pass(self):
        put(self.root, B + "attachments.json", {"private_attachment": True})
        put(self.root, B + "unsafe.txt", b"x D:/suspect/path")
        put(self.root, B + "malformed.json", b"{")
        put(self.root, B + "empty.mp4", b"")
        item = ingest.collect(self.root, self.work)
        self.assertEqual(item.report()["dispositions"], {"pending": 4})
        with self.assertRaises(ValueError):
            item.ready()
        with self.assertRaises(ValueError):
            ingest.collect(self.root, self.root / "nested")
        self.assertFalse((self.root / "nested").exists())
        with self.assertRaises(ValueError):
            ingest.collect(self.root, self.base / "another", keys=["bilibili/third/a"])
        with patch.object(ingest, "_entries", return_value=[("unsafe", "linked")]):
            with self.assertRaises(ValueError):
                ingest.collect(self.root, self.base / "links").ready()

    def test_mkv_read_only_view_checks_boundaries_and_hashes(self):
        raw = bytes(range(256)) * 8193
        path = put(self.root, B + "BVvideo.mkv", raw)
        pos = 2**20 - 3
        view = ingest.PublicMKV(path, ((0, b"HEAD"), (pos, b"0123456789"), (len(raw)-1, b"Z")))
        expected = b"HEAD" + raw[4:pos] + b"0123456789" + raw[pos+10:-1] + b"Z"
        self.assertEqual(view.hashes(), (sha(path), hashlib.sha256(expected).hexdigest()))
        with view.open("rb") as stream:
            for start in (0, 3, pos - 1, pos, pos + 4, pos + 10, len(raw)-1):
                stream.seek(start)
                self.assertEqual(stream.read(5), expected[start:start+5])
            stream.seek(pos - 1)
            block = bytearray(13)
            self.assertEqual(stream.readinto(block), len(block))
            self.assertEqual(block, expected[pos-1:pos+12])
            stream.seek(0)
            self.assertEqual(stream.read(), expected)
        with self.assertRaises(ValueError):
            ingest.PublicMKV(path, ((4, b"00"), (5, b"99")))
        with self.assertRaises(ValueError):
            ingest.PublicMKV(path, ((len(raw), b"1"),))
        self.assertEqual(path.read_bytes(), raw)

    def test_deferred_assets_inspect_metadata_without_hashing(self):
        put(self.root, B + "BVdemo.m4a", b"\0\0\0\x0cftypM4A ")
        put(self.root, B + "BVbad.mkv", b"not EBML")
        with patch.object(ingest, "sha", side_effect=AssertionError):
            stage = ingest.collect(self.root, self.work, defer_media=True)
        self.assertEqual(stage.deferred, 1)
        self.assertEqual(stage.decisions[B + "BVbad.mkv"][0], "pending")
        with self.assertRaises(ValueError):
            stage.ready()

    def test_music_registry_uses_original_then_public_digest(self):
        name = "au8/au8.json"
        path = put(self.root, B + "audio/" + name, {"id": 8, "uid": 9, "cookie": "example"})
        registry = {"total": 1, "items": [{"id": "au8", "owner": "9", "comment_key": "14:8",
                    "files": {name: {"size": path.stat().st_size, "sha256": sha(path)}}}]}
        reg_key = B + "audio/registry.json"
        original = put(self.root, reg_key, registry)
        stage = ingest.collect(self.root, self.work)
        stage.ready()
        public = json.loads(stage.sources[reg_key].read_bytes())
        public_ref = public["items"][0]["files"][name]
        detail = stage.files[B + "audio/" + name]
        self.assertEqual(public_ref, {"size": detail["size"], "sha256": detail["sha256"]})
        self.assertEqual(json.loads(original.read_bytes()), registry)
        self.assertTrue(stage.files[reg_key]["redacted"])
        registry["items"][0]["files"][name]["sha256"] = "0" * 64
        put(self.root, reg_key, registry)
        with self.assertRaises(ValueError):
            ingest.collect(self.root, self.base / "bad").ready()

    def test_rekey_image_ledger_and_reject_collision(self):
        url = "https://example.org/a.jpg"
        private = url + "?signature=fake"
        folder = B + "comment_images/"
        key = folder + "links.json"
        ref = [{"section": "1:22", "rpid": "8", "position": 1}]
        put(self.root, key, {private: ref})
        data = b"\xff\xd8\xff\xd9"
        digest = hashlib.sha256(data).hexdigest()
        name = f"objects/{digest[:2]}/{digest}.jpg"
        put(self.root, folder + name, data)
        ledger = folder + "images.jsonl"
        put(self.root, ledger, dict(path=name, url_sha256=hashlib.sha256(private.encode()).hexdigest(),
                                    size=len(data), sha256=digest))
        stage = ingest.collect(self.root, self.work)
        stage.ready()
        self.assertEqual(json.loads(stage.sources[key].read_bytes()), {url: ref})
        self.assertEqual(json.loads(stage.sources[ledger].read_bytes())["url_sha256"],
                         hashlib.sha256(url.encode()).hexdigest())
        put(self.root, key, {url: ref, private: ref})
        with self.assertRaises(ValueError):
            ingest.collect(self.root, self.base / "collision").ready()

    def test_mutation_during_read_stops_admission(self):
        def mutate(path):
            path.write_bytes(b"changed")
            return "0" * 64
        put(self.root, B + "file.txt", b"safe")
        with patch.object(ingest, "sha", mutate):
            stage = ingest.collect(self.root, self.work)
        self.assertEqual(stage.decisions[B + "file.txt"], ("pending", ["changed_during_read"]))

    def test_real_world_prose_and_image_trailers(self):
        for text in ("转发 //@作者:文字@读者", "第0.0.0.12讲", "进度%15", "上下\v两行"):
            self.assertFalse(privacy.unsafe_text(text))
        for text in ("http://user:password@host", "http://0.0.0.12", "0.0.0.0", "D:/secret.txt"):
            self.assertTrue(privacy.unsafe_text(text))
        key = B + "file.png"
        image = b"\x89PNG\r\n\x1a\n\0\0\0\0IEND\xaeB\x60\x82"
        path = put(self.root, key, image + bytes(range(24)))
        self.assertEqual(privacy.inspect_file(path, key, "image")[0], "original")
        path.write_bytes(image + b"Cookie: dummy")
        self.assertEqual(privacy.inspect_file(path, key, "image")[0], "pending")

    def test_gallery_paths_readdress_registered_public_images_without_exposing_mapping(self):
        folder = B + "comment_images/"
        url = "https://example.org/image.jpg"
        links = {url: [{"section": "1:47", "rpid": "127", "position": 1}]}
        put(self.root, folder + "links.json", links)
        jpg = b"\xff\xd8\xff\xd9"
        raw = jpg + b'\x00\x00{"originalPath":"\\/data\\/user\\/private\\/secret.jpg","edit":2}SEFT'
        old = hashlib.sha256(raw).hexdigest()
        path = f"objects/{old[:2]}/{old}.jpg"
        original = put(self.root, folder + path, raw)
        registry = folder + "images.jsonl"
        put(self.root, registry, dict(url_sha256=hashlib.sha256(url.encode()).hexdigest(),
                                     size=len(raw), path=path, sha256=old))
        stage = ingest.collect(self.root, self.work)
        stage.ready()
        self.assertEqual(original.read_bytes(), raw)
        self.assertNotIn(folder + path, stage.files)
        row = json.loads(stage.sources[registry].read_bytes())
        self.assertEqual(row["path"], "objects/{0}/{1}.jpg".format(row["sha256"][:2], row["sha256"]))
        key = folder + row["path"]
        self.assertNotEqual(old, row["sha256"])
        self.assertTrue(stage.files[key]["redacted"])
        self.assertEqual(sha(stage.sources[key]), row["sha256"])
        self.assertEqual(len(stage.sources[key].read_bytes()), len(raw))
        self.assertIn(b'"edit":2', stage.sources[key].read_bytes())
        self.assertNotIn(b"secret.jpg", stage.sources[key].read_bytes())
        self.assertNotIn(old, str(stage.items) + str(stage.files))
        self.assertIn(key, stage.items[0]["files"])
        without_registry = ingest.collect(self.root, self.base / "isolated", keys=[folder + path])
        with self.assertRaises(ValueError):
            without_registry.ready()

    def test_gallery_and_social_text_fail_closed(self):
        key = B + "comment_images/unknown.jpg"
        trailer = b'\0\0{"originalPath":"/storage/user/a","extra":"Cookie: abc"}SEFT'
        p = put(self.root, key, b"\xff\xd8\xff\xd9" + trailer)
        self.assertEqual(privacy.inspect_file(p, key, "image")[0], "pending")
        image = b'\xff\xd8\xff\xd9streamdata{"com.vivo.gallery.photo.base.image.path":"/storage/foo"}bum!'
        p.write_bytes(image)
        result, copy, _ = privacy.inspect_file(p, key, "image")
        self.assertEqual(result, "redacted")
        self.assertNotIn(b"/storage", copy)
        self.assertEqual(len(copy), len(image))
        comment = B + "comments/1-76.json"
        put(self.root, comment, {"member": {"sign": "bio /usr/docs/home end"}, "text": "http ://a.b/?a=1&key=fake"})
        stage = ingest.collect(self.root, self.work, keys=[comment])
        data = stage.sources[comment].read_bytes()
        self.assertNotIn(b"/usr", data)
        self.assertNotIn(b"fake", data)
        p = put(self.root, comment, {"member": {"sign": "sign\u0014"}})
        self.assertEqual(privacy.inspect_file(p, comment, "comment")[0], "original")
        p = put(self.root, comment, {"message": "Coo\u0000kie: fake"})
        self.assertEqual(privacy.inspect_file(p, comment, "comment")[0], "pending")

    def test_cdn_transport_change_keeps_raw_ledger_hash_and_position(self):
        url = "https://i0.hdslb.com/bfs/abc.jpg?view=full"
        comment = B + "comments/1-37.json"
        body = {"type": 1, "oid": 37, "top": [{"rpid": 89, "content": {"pictures": [
            {"img_src": "http:" + url[6:]}]}}]}
        put(self.root, comment, body)
        folder = B + "comment_images/"
        put(self.root, folder + "links.json", {url: [{"section": "1:37", "rpid": "89", "position": 1}]})
        image = b"\xff\xd8\xff\xd9"
        digest = hashlib.sha256(image).hexdigest()
        source = hashlib.sha256(url.encode()).hexdigest()
        rel = f"objects/{digest[:2]}/{digest}.jpg"
        put(self.root, folder + rel, image)
        put(self.root, folder + "images.jsonl", dict(path=rel, size=len(image), sha256=digest, url_sha256=source))
        stage = ingest.collect(self.root, self.work)
        stage.ready()
        self.assertEqual(stage.items[0]["meta"]["images"][0]["url_sha256"], source)
        body["top"][0]["content"]["pictures"][0]["img_src"] = url.split("?")[0]
        put(self.root, comment, body)
        with self.assertRaises(ValueError):
            ingest.collect(self.root, self.base / "mismatch").ready()

    def test_partial_delivery_requires_original_spelling(self):
        put(self.root, B + "Folder/Case.txt", b"real")
        with self.assertRaises(ValueError):
            ingest.collect(self.root, self.work, keys=[B + "folder/case.txt"])
        accepted = ingest.collect(self.root, self.base / "match", keys=[B + "Folder/Case.txt"])
        accepted.ready()
        self.assertEqual(list(accepted.files), [B + "Folder/Case.txt"])
