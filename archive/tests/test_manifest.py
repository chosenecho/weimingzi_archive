import copy
import gzip
import hashlib
import json
import tempfile
import unittest
from pathlib import Path

import manifest
import restore

ROOT = "bilibili/bili_23191782/"
TAG = "archive-base-2026.12.28"
DELTA = "archive-delta-2026.12.28-2"


class SnapshotTests(unittest.TestCase):
    def setUp(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.workspace = Path(d.name)
        self.store = self.workspace / "store"
        self.key = ROOT + "长文件名.txt"
        data = b"0123456789abcdef"
        self.path = self.workspace / "original"
        self.path.write_bytes(data)
        self.sources = {self.key: self.path}
        self.files = {self.key: dict(platform="bilibili", target_id="bili_23191782",
                                     path=self.key[len(ROOT):], size=len(data), sha256=manifest.sha(self.path),
                                     role="other", language="", redacted=False, parts=[])}
        self.items = [dict(platform="bilibili", target_id="bili_23191782", kind="video", id="BVfoo",
                           files=[self.key], title="原始标题", links=[])]
        self.sha = hashlib.sha256(data).hexdigest()

    def base(self):
        return manifest.create(self.store, TAG, self.files, self.items, self.sources,
                               limits={"metadata": 6})

    def test_tag_and_primary_keys(self):
        self.assertLess(manifest.tag_order(TAG), manifest.tag_order(DELTA))
        for bad in ("archive-v2-base-2026.12.28", "archive-base-2026.02.30",
                    "archive-delta-2026.12.28-1", "../" + TAG, TAG + "-09"):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                manifest.tag_order(bad)
        for bad in ("NUL.txt", "AUX", "/other", "..", "x/../name", "a\\b", "ADS:stream"):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                manifest.split_key(ROOT + bad)
        for raw in (b'{"k":0,"k":2}', b'{"x":NaN}', b'{"y":Infinity}'):
            with self.assertRaises(ValueError):
                manifest.decode(raw)

    def test_broken_parts_and_invalid_volumes(self):
        snap = self.base()
        self.assertEqual(len(snap.files[self.key]["parts"]), 3)
        for mutation in ("gap", "overlap", "foreign", "repeat", "wrong_end", "offset", "duplicate"):
            with self.subTest(mutation=mutation), self.assertRaises(ValueError):
                s = copy.deepcopy(snap)
                parts = s.files[self.key]["parts"]
                if mutation == "gap":
                    parts[1]["position"] += 1
                elif mutation == "overlap":
                    parts[1]["position"] -= 1
                elif mutation == "foreign":
                    s.volumes[0]["release"] = DELTA
                elif mutation == "repeat":
                    parts.insert(0, parts[0])
                elif mutation == "wrong_end":
                    parts[-1]["length"] += 1
                elif mutation == "offset":
                    parts[0]["offset"] = 512
                elif mutation == "duplicate":
                    s.volumes.append(s.volumes[0])
                manifest.validate_layout(s.manifest, s.files, s.items)

    def test_pinned_snapshot_and_missing_changes(self):
        first = self.base()
        revised = [dict(self.items[0], title="修正标题")]
        delta = manifest.create(self.store, DELTA, self.files, revised, {}, parent=first)
        self.assertEqual(first.volumes, delta.volumes)
        self.assertEqual(delta.manifest["changes"], 1)
        folder = self.store / DELTA
        changes = folder / "changes.jsonl.gz"
        self.assertEqual(json.loads(gzip.decompress(changes.read_bytes()))["scope"], "item")
        changes.unlink()
        (self.store / TAG / "manifest.json").unlink()
        (self.store / "catalog/releases.json").unlink()
        loaded = manifest.load(self.store, DELTA, digest=delta.digest)
        self.assertEqual(loaded.items, revised)
        report = restore.restore(self.store, loaded.files, loaded.volumes, [self.key], self.workspace / "out")
        self.assertEqual(report["restored_files"], 1)
        with self.assertRaises(ValueError):
            manifest.load(self.store, DELTA, digest="0"*64)

    def test_unchanged_then_alias_then_explicit_withdrawal(self):
        first = self.base()
        self.assertIsNone(manifest.create(self.store, DELTA, self.files, self.items, {}, parent=first))
        self.assertFalse((self.store / DELTA).exists())
        alias = ROOT + "新名称.txt"
        files = {**self.files, alias: dict(self.files[self.key], path="新名称.txt")}
        second = manifest.create(self.store, DELTA, files, self.items, {}, parent=first)
        self.assertEqual(first.volumes, second.volumes)
        self.assertEqual(second.files[alias]["parts"], first.files[self.key]["parts"])
        tag = "archive-delta-2026.12.29"
        third = manifest.create(self.store, tag, {alias: files[alias]}, [], {}, parent=second)
        actions = gzip.decompress((self.store / tag / "changes.jsonl.gz").read_bytes()).splitlines()
        self.assertEqual([json.loads(a)["action"] for a in actions], ["withdraw", "withdraw"])
        self.assertNotIn(self.key, third.files)
        self.assertEqual(manifest.load(self.store, TAG).files, first.files)

    def test_missing_parent_volume_stale_parent_and_tampering(self):
        first = self.base()
        update = [dict(self.items[0], title="更新")]
        old = self.store / TAG / first.volumes[0]["name"]
        old.rename(old.with_suffix(".away"))
        with self.assertRaises(ValueError):
            manifest.create(self.store, DELTA, first.files, first.items, {}, parent=first)
        with self.assertRaises(ValueError):
            manifest.create(self.store, DELTA, first.files, update, {}, parent=first)
        self.assertEqual(manifest.registry(self.store)["latest"], TAG)
        self.assertFalse((self.store / DELTA).exists())
        old.with_suffix(".away").rename(old)
        manifest.create(self.store, DELTA, first.files, update, {}, parent=first)
        with self.assertRaises(ValueError):
            manifest.create(self.store, "archive-delta-2026.12.30", first.files, self.items, {}, parent=first)
        for name in ("files.jsonl.gz", "items.jsonl.gz", "manifest.json"):
            path = self.store / DELTA / name
            data = path.read_bytes()
            path.write_bytes(data[:-1] + bytes([data[-1] ^ 1]))
            with self.assertRaises(ValueError):
                manifest.load(self.store)
            path.write_bytes(data)

    def test_cyclic_cross_target_and_unsafe_metadata(self):
        for updates in (dict(links=[{"kind": "video", "id": "BVfoo"}]),
                        dict(files=["youtube/yt_wujixuanshi/foreign"]),
                        dict(title="D:/private/file"),
                        dict(meta={"cookie": "fake"})):
            with self.subTest(update=updates), self.assertRaises(ValueError):
                manifest.create(self.store, TAG, self.files, [dict(self.items[0], **updates)], self.sources)
        self.assertFalse((self.store / TAG).exists())

    def test_release_integrity_and_new_baseline_independence(self):
        first = self.base()
        next_tag = "archive-base-2026.12.29"
        second = manifest.create(self.store, next_tag, self.files, self.items, self.sources)
        self.assertEqual(second.manifest["lineage"], [next_tag])
        self.assertEqual({v["release"] for v in second.volumes}, {next_tag})
        self.assertEqual(first.digest, manifest.load(self.store, TAG).digest)
        for snap in (first, second):
            folder = self.store / snap.tag
            sums = (folder / "SHA256SUMS.txt").read_text("ascii").splitlines()
            self.assertEqual(len(sums), len(list(folder.iterdir())) - 1)
            for line in sums:
                digest, name = line.split("  ")
                self.assertEqual(manifest.sha(folder / name), digest)

    def test_writer_lock_and_failed_pack(self):
        self.store.mkdir()
        (self.store / ".building").write_text("occupied")
        with self.assertRaises(FileExistsError):
            self.base()
        self.assertEqual((self.store / ".building").read_text(), "occupied")
        (self.store / ".building").unlink()
        self.path.write_bytes(b"0"*16)
        with self.assertRaises(ValueError):
            self.base()
        self.assertEqual(list(self.store.iterdir()), [])

    def test_directory_aliases_and_unsupported_compressed_offsets(self):
        for pair in (("Folder/x", "folder/y"), ("é/a", "e\u0301/b"), ("A", "a/file")):
            rows = {ROOT + k: dict(self.files[self.key], path=k) for k in pair}
            with self.subTest(pair=pair), self.assertRaises(ValueError):
                manifest.estimate(rows)
        with self.assertRaises(ValueError):
            manifest.split_key(ROOT + "LPT1 .txt")
        snap = self.base()
        snap.files[self.key]["parts"][0]["offset"] = None
        with self.assertRaises(ValueError):
            manifest.validate_layout(snap.manifest, snap.files, snap.items)
