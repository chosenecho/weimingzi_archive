"""Cross-module tests use fictional material and no network."""
import hashlib
import json
import tempfile
import unittest
from pathlib import Path

import catalog
import ingest
import manifest
import restore

B = "bilibili/bili_23191782/"
BV = "BVdemo"
BASE = "archive-base-2026.12.28"


def put(root, key, data):
    dest = root / key
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_bytes(data if isinstance(data, bytes) else manifest.canonical(data))


def box(kind, data):
    return (len(data) + 8).to_bytes(4, "big") + kind + data


def media(i):
    return box(b"ftyp", b"M4A ") + box(b"mdat", bytes([i]) * 400)


def stem(i):
    return B + f"课程/同名课 [{BV}_p{i}]"


def sub(text):
    return f"1\n00:00:00,000 --> 00:00:01,000\n{text}\n".encode()


class Integration(unittest.TestCase):
    def setUp(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.temp = Path(d.name)
        self.store = self.temp / "store"
        self.root = self.temp / "inputs"
        self.n = 0

    def build(self, root, parent=None, *, withdraw=()):
        self.n += 1
        batch = ingest.collect(root, self.temp / f"private{self.n}", parent=parent, store=self.store,
                               withdraw=withdraw)
        batch.ready()
        tag = f"archive-delta-2026.12.28-{self.n}" if parent else BASE
        return manifest.create(self.store, tag, batch.files, batch.items, batch.sources,
                               parent=parent, coverage=batch.coverage(), limits={"video": 200})

    def test_two_deltas_and_independent_recovery(self):
        put(self.root, B + "课程/同名课 [BVdemo].info.json",
            {"_type": "playlist", "id": BV, "title": "同名课"})
        for i in (1, 2, 3):
            key = stem(i)
            put(self.root, key + ".info.json", {"id": BV + "_p" + str(i), "aid": 11,
                                                "title": "中文课程", "http_headers": {"Cookie": "fixture-only"}})
            put(self.root, key + ".mp4", media(i))
            put(self.root, key + ".m4a", media(i+10))
            put(self.root, key + ".jpg", b"\xff\xd8\xff\xd9")
            put(self.root, key + ".danmaku.xml", b"<i/>")
        for n, lang in ((1, "zh-CN"), (1, "ai-zh"), (2, "ai-zh")):
            put(self.root, stem(n) + "." + lang + ".srt", sub("旧文字"))
        shared = B + "comments/1-11.json"
        url = "https://example.org/shared.jpg"
        link = B + "comment_images/links.json"
        img = b"\xff\xd8\xff\xd9"
        digest = hashlib.sha256(img).hexdigest()
        rel = f"objects/{digest[:2]}/{digest}.jpg"
        image = B + "comment_images/" + rel
        put(self.root, image, img)
        put(self.root, B + "comment_images/images.jsonl", dict(
            url_sha256=hashlib.sha256(url.encode()).hexdigest(), sha256=digest, size=len(img), path=rel))

        def comment(root, rid):
            put(root, shared, {"type": 1, "oid": 11, "top": [{"rpid": rid, "content": {
                "message": "观点", "pictures": [{"img_src": url}]}}]})
            put(root, link, {url: [{"section": "1:11", "rpid": str(rid), "position": 1}]})

        comment(self.root, 501)
        orphan = B + "暂时无归属.txt"
        put(self.root, orphan, b"unassigned")
        first = self.build(self.root)
        self.assertEqual(sum(BV in k for k in first.files), 19)
        self.assertEqual(first.manifest["coverage"]["redacted"], 3)
        self.assertEqual(len(first.files[stem(1) + ".mp4"]["parts"]), 3)
        extra = self.temp / "delta"
        newsub = stem(2) + ".zh-CN.srt"
        put(extra, newsub, sub("补交字幕"))
        second = self.build(extra, first)
        self.assertEqual(sum(BV in k for k in second.files), 20)
        self.assertEqual([v["name"] for v in second.volumes if v["release"] == second.tag],
                         ["subtitle-0001.tar.gz"])
        for key in first.files:
            self.assertEqual(first.files[key], second.files[key])
        next_batch = self.temp / "delta2"
        comment(next_batch, 502)
        put(next_batch, B + "新作品 [BVother].info.json", {"id": "BVother", "title": "中文课程"})
        put(next_batch, B + "新作品 [BVother].mp4", media(2))
        third = self.build(next_batch, second)
        self.assertIsNone(self.build(next_batch, third))
        self.assertEqual(len(manifest.registry(self.store)["versions"]), 3)
        self.assertEqual(third.files[image], first.files[image])
        self.assertNotEqual(third.files[shared]["sha256"], first.files[shared]["sha256"])
        ref = next(i for i in third.items if i["kind"] == "comment")["meta"]["images"][0]
        self.assertEqual(ref["rpid"], "502")
        self.assertEqual(third.files[B + "新作品 [BVother].mp4"]["parts"],
                         first.files[stem(2) + ".mp4"]["parts"])
        self.assertIn(orphan, third.files)
        p2 = restore.select_files(third.files, third.items, ids=["BVdemo_p2"], roles=["audio"])
        self.assertEqual(p2, [stem(2) + ".m4a"])
        folder = self.temp / "p2"
        r = restore.restore(self.store, third.files, third.volumes, p2, folder)
        self.assertEqual(r["volumes_read"], 1)
        self.assertTrue(r["volumes"][0].startswith(BASE + "/audio-"))
        self.assertEqual(restore.select_files(third.files, third.items, ids=[BV], roles=["image"]), [image])
        self.assertEqual(restore.select_files(third.files, third.items, ids=["BVdemo_p2"],
                                             languages=["zh-CN"]), [newsub])
        (self.store / second.tag / "changes.jsonl.gz").unlink()
        (self.store / second.tag / "manifest.json").unlink()
        (self.store / "catalog/releases.json").unlink()
        for snap in (first, third):
            s = manifest.load(self.store, snap.tag, digest=snap.digest)
            output = self.temp / snap.tag
            r = restore.restore(self.store, s.files, s.volumes, list(s.files), output)
            self.assertEqual(r["restored_files"], len(s.files))
            self.assertEqual(restore.verify(s.files, list(s.files), output)["extra"], [])
            self.assertEqual((output / "downloads" / newsub).exists(), s.tag == third.tag)
            self.assertEqual((output / "downloads" / orphan).read_bytes(), b"unassigned")
            self.assertNotIn(b"fixture-only", (output / "downloads" / (stem(1) + ".info.json")).read_bytes())
        current = self.temp / third.tag / "downloads"
        db = self.temp / "search.db"
        report = catalog.index(db, current, third.tag, third.files, third.items)
        self.assertTrue(report["coverage"]["complete"])
        self.assertEqual(catalog.search(db, "补交")["hits"][0]["key"], newsub)
        pages = self.store / "browse"
        self.assertEqual(catalog.render(pages, third.tag, third.files, third.items)["ungrouped"], 1)
        combined = "".join(p.read_text("utf8") for p in pages.rglob("*.md"))
        self.assertIn(second.tag + "/subtitle-", combined)
        self.assertIn(BASE + "/audio-", combined)
        self.assertNotIn("fixture-only", combined)
        missing = self.store / BASE / first.files[orphan]["parts"][0]["volume"]
        missing.rename(missing.with_suffix(".disabled"))
        with self.assertRaises(ValueError):
            restore.restore(self.store, third.files, third.volumes, [orphan], self.temp / "missing")

    def test_changes_in_private_values_only_and_confirmed_withdrawal(self):
        info = B + "BVtest.info.json"
        other = B + "independent.txt"
        put(self.root, info, {"id": "BVtest", "cookie": "A"})
        put(self.root, other, b"preserve")
        snap = self.build(self.root)
        batch = self.temp / "later"
        put(batch, info, {"id": "BVtest", "cookie": "B"})
        self.assertIsNone(self.build(batch, snap))
        updated = self.build(batch, snap, withdraw=[other])
        self.assertNotIn(other, updated.files)
        self.assertIn(other, manifest.load(self.store, BASE).files)
        self.assertTrue((self.root / other).is_file())
        with self.assertRaises(ValueError):
            self.build(batch, updated, withdraw=[info])
