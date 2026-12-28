import errno
import gzip
import hashlib
import os
from pathlib import Path
import tarfile
import tempfile
import unittest
from unittest.mock import patch

import package


ROOT = "bilibili/bili_23191782/"
YT = "youtube/yt_wujixuanshi/"
TAG = "archive-base-2026.12.28"


def sha(data):
    return hashlib.sha256(data).hexdigest()


class PackageTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(dir=Path(__file__).resolve().parent)
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.dest = self.root / "volumes"
        self.dest.mkdir()
        self.files = {}
        self.sources = {}
        self.originals = {}

    def add(self, name, role, data, root=ROOT):
        key = root + name
        src = self.root / f"private-source-{len(self.files)}"
        src.write_bytes(data)
        platform, target, _ = root.split("/")
        self.files[key] = dict(platform=platform, target_id=target, path=name,
                               role=role, language="", redacted=False,
                               size=len(data), sha256=sha(data), parts=[])
        self.sources[key] = src
        self.originals[key] = data
        return key

    def pack(self, **kwargs):
        return package.pack(self.files, self.sources, self.dest, TAG, **kwargs)

    def verify(self, parts, volumes):
        self.assertEqual(set(parts), set(self.files))
        self.assertEqual({v["name"] for v in volumes}, {p.name for p in self.dest.iterdir()})
        members = {}
        for v in volumes:
            path = self.dest / v["name"]
            raw = path.read_bytes()
            self.assertEqual(v, dict(release=TAG, name=path.name,
                                     size=len(raw), sha256=sha(raw)))
            self.assertNotIn(b"private-source-", raw)
            if path.suffix == ".gz":
                self.assertEqual(raw[3:8], bytes(5))  # no FNAME, epoch
                self.assertTrue(gzip.decompress(raw).endswith(bytes(1024)))
            with tarfile.open(path, "r:*") as archive:
                for info in archive:
                    self.assertTrue(info.isreg())
                    self.assertEqual((info.mode, info.mtime, info.uid, info.gid,
                                      info.uname, info.gname), (0o644, 0, 0, 0, "", ""))
                    identity = (path.name, info.name)
                    self.assertNotIn(identity, members)
                    data = archive.extractfile(info).read()
                    members[identity] = (info.offset_data, data)
        for key, sequence in parts.items():
            self.assertTrue(sequence)
            self.assertEqual(self.files[key]["parts"], [])
            restored = bytearray()
            for part in sequence:
                name, member = part["volume"], part["member"]
                offset, data = members.pop((name, member))
                expected = dict(release=TAG, volume=name, member=member,
                                position=len(restored), length=len(data), sha256=sha(data))
                if name.endswith(".tar"):
                    expected["offset"] = offset
                    with (self.dest / name).open("rb") as source:
                        source.seek(part["offset"])
                        self.assertEqual(source.read(len(data)), data)
                self.assertEqual(part, expected)
                if len(sequence) == 1:
                    self.assertEqual(member, "downloads/" + key)
                else:
                    self.assertRegex(member, r"^parts/[a-f0-9]{64}-[0-9]{4}$")
                restored.extend(data)
            self.assertEqual(restored, self.originals[key])
        self.assertFalse(members)

    def test_pax_offsets_unicode_empty_and_gzip(self):
        long_name = "中文目录/" * 50 + "讲座【长标题】📚 [BVdemo_p2]"
        self.add(long_name + ".m4a", "audio", b"a" * 513)
        self.add("audio/au7/au7.m4a", "music", b"b" * 512)
        self.add("empty.m4a", "audio", b"")
        self.add(long_name + ".zh-Hans.srt", "subtitle", "原文\r\n".encode())
        self.add("empty.srt", "subtitle", b"", YT)
        self.add("comments/1-23.json", "comment", b'{"a": 1}')
        self.add("comments/status/Ab_cd.json", "comment_status", b"{}", YT)
        self.add("封面.jpg", "thumbnail", b"\x01\x02")
        self.add("说明.md", "article", "# 格式说明\n\n字幕使用 UTF-8。\n".encode())
        parts, volumes = self.pack()
        self.assertEqual({v["name"] for v in volumes}, {
            "audio-0001.tar", "subtitle-0001.tar.gz", "text-0001.tar.gz",
            "image-0001.tar", "comment-0001.tar.gz"})
        self.verify(parts, volumes)

    def test_reproducible_regardless_of_input_order_and_mtime(self):
        for name in ("B", "A", "a2"):
            self.add(name + ".mkv", "video", name.encode() * 5)
            self.add(name + ".info.json", "metadata", b"{}")
        limits = {"video": 7, "metadata": 4}
        first = self.pack(limits=limits)
        self.verify(*first)
        first_dest = self.dest
        self.dest = self.root / "second"
        self.dest.mkdir()
        self.files = dict(reversed(self.files.items()))
        for path in self.sources.values():
            os.utime(path, (10, 10))
        self.assertEqual(self.pack(limits=limits), first)
        for path in first_dest.iterdir():
            self.assertEqual(path.read_bytes(), (self.dest / path.name).read_bytes())

    def test_balanced_split_first_fit_and_single_pass_order(self):
        # The 3-byte file fits the gap after a. The 9-byte file splits 5+4.
        self.add("a.mp4", "video", b"x" * 5)
        key = self.add("b.mp4", "video", b"123456789")
        self.add("c.mp4", "video", b"abc")
        self.add("d.xml", "danmaku", b"0123456789")
        self.add("e.json", "comment", b"abcdefghij" * 3)
        limits = {"video": 8, "danmaku": 4, "comment": 11}
        preview = package.plan(self.files, limits=limits)
        parts, volumes = self.pack(limits=limits)
        self.assertEqual([p["length"] for p in parts[key]], [5, 4])
        self.assertEqual([v["payload"] for v in preview if v["group"] == "video"], [8, 5, 4])
        self.assertEqual(len(preview), len(volumes))
        for planned, actual in zip(preview, volumes):
            self.assertEqual(planned["name"], actual["name"])
            self.assertLessEqual(planned["payload"], limits[planned["group"]])
            self.assertLessEqual(actual["size"], planned["size_bound"])
            if planned["name"].endswith(".tar"):
                self.assertEqual(actual["size"], planned["tar_size"])
        self.verify(parts, volumes)

    def test_plan_large_offsets_without_sources(self):
        size = 7_944_379_301
        volumes = package.plan({ROOT + "large.mkv": {"size": size, "role": "video"}})
        self.assertEqual(len(volumes), 5)
        entries = [v["entries"][0] for v in volumes]
        self.assertGreater(entries[-1]["position"], 2**32)
        self.assertEqual(sum(e["length"] for e in entries), size)
        self.assertEqual(entries[-1]["position"] + entries[-1]["length"], size)
        self.assertEqual(entries[0]["length"] - entries[-1]["length"], 1)
        self.assertTrue(all(v["size_bound"] <= 1900 * 1024**2 for v in volumes))

    def test_streamed_file_hash_across_blocks_and_volumes(self):
        data = bytes(range(256)) * 10000 + b"end"
        key = self.add("large.mkv", "video", data)
        writes = []
        write = package._VolumeWriter.write

        def record(writer, block):
            writes.append(len(block))
            return write(writer, block)

        with patch.object(package._VolumeWriter, "write", record):
            parts, volumes = self.pack(limits={"video": 1500000})
        self.assertEqual(len(parts[key]), 2)
        self.assertLessEqual(max(writes), 1024**2)
        self.verify(parts, volumes)

    def test_empty_batch(self):
        self.assertEqual([], package.plan({}))
        self.assertEqual(({}, []), self.pack())
        self.assertFalse(list(self.dest.iterdir()))

    def test_space_reserve_and_recheck_before_next_volume(self):
        self.add("a.jpg", "image", b"123456")
        limits = {"image": 3}
        bound = sum(v["size_bound"] for v in package.plan(self.files, limits=limits))
        usage = package.shutil.disk_usage(self.dest)
        for free in ([bound + 9], [bound + 10, bound + 10, 9]):
            with patch("package.shutil.disk_usage",
                       side_effect=[usage._replace(free=n) for n in free]):
                with self.assertRaises(OSError) as err:
                    self.pack(limits=limits, min_free=10)
                self.assertEqual(err.exception.errno, errno.ENOSPC)
                self.assertFalse(list(self.dest.iterdir()))

    def test_source_size_and_whole_digest_failure_leave_no_volumes(self):
        self.add("earlier.m4a", "audio", b"audio")
        key = self.add("split.mkv", "video", b"123456789")
        for data, error in [(b"12345", "size"), (b"123456780", "SHA-256")]:
            self.sources[key].write_bytes(data)
            with self.assertRaisesRegex(ValueError, error):
                self.pack(limits={"video": 3})
            self.assertFalse(list(self.dest.iterdir()))
            self.assertEqual(self.sources[key].read_bytes(), data)

    def test_source_timestamp_changes_while_reading(self):
        key = self.add("a.mkv", "video", b"same bytes")
        write = package._VolumeWriter.write

        def touch(writer, data):
            if data == b"same bytes":
                os.utime(self.sources[key], (100, 100))
            return write(writer, data)

        with patch.object(package._VolumeWriter, "write", touch):
            with self.assertRaisesRegex(ValueError, "source changed"):
                self.pack()
        self.assertFalse(list(self.dest.iterdir()))

    def test_segment_and_release_ceiling(self):
        key = self.add("x.mkv", "video", b"x")
        maximum = package.MAX_VOLUME_BYTES
        self.files[key]["size"] = maximum
        with self.assertRaisesRegex(ValueError, "single entry"):
            self.pack(limits={"video": maximum})
        with self.assertRaisesRegex(ValueError, "budget"):
            self.pack(limits={"video": 1})
        self.files[key]["size"] = 1
        self.add("y.m4a", "audio", b"y")
        with patch.object(package, "MAX_VOLUMES", 1):
            with self.assertRaisesRegex(ValueError, "budget"):
                self.pack()
        self.assertFalse(list(self.dest.iterdir()))

    def test_invalid_targets_and_keys(self):
        for limits in ({"typo": 1}, {"image": 0}, {"audio": -1}, {"comment": True},
                       {"video": 2**31}):
            with self.assertRaises(ValueError):
                package.plan({}, limits=limits)
        for key in (ROOT + "../x", ROOT + "/x", ROOT + "a\\b", ROOT + "bad\0name",
                    ROOT + "c:/x", "bilibili/another/x", "/absolute"):
            with self.assertRaises(ValueError):
                package.plan({key: {"role": "video", "size": 1}})

    def test_nonempty_destination_is_protected(self):
        self.add("a.mkv", "video", b"x")
        original = self.dest / "video-0001.tar"
        original.write_bytes(b"keep")
        with self.assertRaises(FileExistsError):
            self.pack()
        self.assertEqual(original.read_bytes(), b"keep")

    def test_late_conflict_is_not_overwritten(self):
        self.add("a.mkv", "video", b"x")
        original = self.dest / "video-0001.tar"
        with patch("package.os.fsync", side_effect=lambda fd: original.write_bytes(b"keep")):
            with self.assertRaises(FileExistsError):
                self.pack()
        self.assertEqual(list(self.dest.iterdir()), [original])
        self.assertEqual(original.read_bytes(), b"keep")

    def test_fsync_failure_discards_temporary_volumes(self):
        self.add("clip.mkv", "video", b"123456")
        with patch("package.os.fsync", side_effect=[None, OSError("simulated error")]):
            with self.assertRaisesRegex(OSError, "simulated error"):
                self.pack(limits={"video": 3})
        self.assertFalse(list(self.dest.iterdir()))
