import copy
import hashlib
import io
import json
import os
import tarfile
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import restore


BASE = "archive-base-2026.12.28"
DELTA = "archive-delta-2026.12.29"
BILI = "bilibili/bili_23191782/"
YT = "youtube/yt_wujixuanshi/"


def sha(data):
    return hashlib.sha256(data).hexdigest()


class RestoreTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.store = Path(temp.name) / "store"
        self.out = Path(temp.name) / "output"
        self.files = {}
        self.volumes = []

    def volume(self, name, entries, tag=BASE):
        """Build an independent PAX tar and read back the real data coordinates."""
        path = self.store / tag / name
        path.parent.mkdir(parents=True, exist_ok=True)
        gz = name.endswith(".gz")
        with tarfile.open(path, "w:gz" if gz else "w", format=tarfile.PAX_FORMAT) as tar:
            for member, data in entries:
                info = member if isinstance(member, tarfile.TarInfo) else tarfile.TarInfo(member)
                info.size = len(data)
                tar.addfile(info, io.BytesIO(data))
        blob = path.read_bytes()
        self.volumes.append(dict(release=tag, name=name, size=len(blob), sha256=sha(blob)))
        parts = []
        with tarfile.open(path) as tar:
            for info, (_, data) in zip(tar, entries):
                part = dict(release=tag, volume=name, member=info.name, position=0,
                            length=len(data), sha256=sha(data))
                if not gz:
                    part["offset"] = info.offset_data
                parts.append(part)
        return parts

    def file(self, key, data, parts, role="other", language=""):
        platform, target_id, path = key.split("/", 2)
        self.files[key] = dict(platform=platform, target_id=target_id, path=path, role=role,
                               language=language, size=len(data), sha256=sha(data),
                               redacted=False, parts=parts)
        return key

    def dest(self, key):
        return self.out / "downloads" / key

    def run_restore(self, keys=None, **kwargs):
        return restore.restore(self.store, self.files, self.volumes,
                               list(self.files) if keys is None else keys, self.out, **kwargs)

    def preview(self):
        return restore.preview(self.store, self.files, self.volumes, list(self.files), self.out)

    def split(self):
        parts = []
        data = b"ABCDEFGHIJKL"
        for index in range(3):
            piece = data[index * 4:index * 4 + 4]
            part, = self.volume(f"video-{index}.tar", [(f"segments/example/{index}", piece)])
            part["position"] = index * 4
            parts.append(part)
        return self.file(BILI + "video.mkv", data, parts, "video")

    def flip(self, part):
        path = self.store / part["release"] / part["volume"]
        with path.open("r+b") as stream:
            stream.seek(part["offset"])
            byte = stream.read(1)
            stream.seek(part["offset"])
            stream.write(bytes([byte[0] ^ 1]))

    def test_selection(self):
        audio = self.file(BILI + "demo_p2.m4a", b"", [], "audio")
        sub = self.file(BILI + "demo_p2.zh.srt", b"", [], "subtitle", "zh")
        p1 = self.file(BILI + "demo_p1.mp4", b"", [], "video")
        comments = self.file(BILI + "comments/1-42.json", b"", [], "comment")
        other = self.file(YT + "other.m4a", b"", [], "audio")
        orphan = self.file(BILI + "orphan", b"", [])

        def item(kind, id_, files, *children):
            return dict(platform="bilibili", target_id="bili_23191782", kind=kind,
                        id=id_, title="demo", files=files,
                        links=[dict(kind=k, id=i) for k, i in children])

        items = [item("work", "BVdemo", [], ("video", "BVdemo_p1"), ("video", "BVdemo_p2"),
                      ("comment", "1:42")),
                 item("video", "BVdemo_p1", [p1]), item("video", "BVdemo_p2", [audio, sub]),
                 item("comment", "1:42", [comments], ("image", "photo")),
                 item("image", "photo", [comments])]

        def select(**kwargs):
            return restore.select_files(self.files, items, **kwargs)

        self.assertEqual(select(), [])
        self.assertEqual(select(all_files=True), sorted(self.files))
        self.assertEqual(select(ids=["BVdemo"]), sorted([p1, audio, sub, comments]))
        self.assertEqual(select(ids=["BVdemo_p2"], roles=["audio"]), [audio])
        self.assertEqual(select(ids=["BVdemo"], languages=["zh"]), [sub])
        self.assertEqual(select(ids=["bvdemo"], roles=["audio"], all_files=True), [])
        self.assertEqual(select(ids=["BVdemo"], paths=[other, orphan]), [])
        self.assertEqual(select(paths=[orphan]), [orphan])
        self.assertEqual(select(platforms=["youtube"], roles=["video", "audio"]), [other])
        self.assertEqual(select(targets=["yt_wujixuanshi"], ids=["BVdemo"]), [])
        self.assertEqual(select(paths=["not-there"]), [])

    def test_raw_seek_and_verify_full_volume(self):
        audio = BILI + "中文很长的名字" * 12 + " [BVdemo_p2].m4a"
        data = b"track" * 123
        parts = self.volume("audio.tar", [("unused", b"x" * 100000), ("downloads/" + audio, data)])
        self.file(audio, data, parts[1:], "audio")
        video = self.file(BILI + "video", b"V", self.volume("video.tar", [("video", b"V")]))
        (self.store / BASE / "video.tar").unlink()
        self.flip(parts[0])
        result = self.run_restore([audio])
        self.assertEqual(self.dest(audio).read_bytes(), data)
        self.assertFalse(self.dest(video).exists())
        self.assertLess(result["read_bytes"], 10000)
        self.assertEqual(result["range_volumes"], [BASE + "/audio.tar"])
        self.assertEqual(result["verified_volumes"], [])
        with self.assertRaisesRegex(ValueError, "SHA-256"):
            restore.verify_volumes(self.store, self.volumes[:1])
        self.flip(parts[0])
        self.assertEqual(restore.verify_volumes(self.store, self.volumes[:1])["verified_volumes"],
                         [BASE + "/audio.tar"])
        json.dumps(result)

    def test_compressed_once_and_reused_members(self):
        paths = [YT + f"comments/{n}.json" for n in range(10)]
        entries = [("downloads/" + key, key.encode()) for key in paths]
        parts = self.volume("comments.tar.gz", entries, DELTA)
        for key, part in zip(paths, parts):
            self.file(key, key.encode(), [part])
        alias = self.file(YT + "renamed.json", paths[0].encode(), [parts[0]])
        plan = self.preview()
        self.assertFalse(self.out.exists())
        self.assertEqual(plan["volumes"], [DELTA + "/comments.tar.gz"])
        self.assertEqual(plan["minimum_bytes"], self.volumes[0]["size"])
        self.assertEqual(plan["fallback_bytes"], plan["minimum_bytes"])
        self.assertEqual(plan["required_bytes"], sum(row["size"] for row in self.files.values()))
        with patch("restore.gzip.GzipFile", wraps=restore.gzip.GzipFile) as reader:
            result = self.run_restore()
            self.assertEqual(reader.call_count, 1)
        self.assertEqual(self.dest(alias).read_bytes(), paths[0].encode())
        self.assertEqual(result["verified_volumes"], plan["volumes"])
        self.assertEqual(result["restored_files"], 11)
        (self.store / DELTA / "comments.tar.gz").unlink()
        repeat = self.run_restore()
        self.assertEqual(repeat["volumes_read"], 0)
        self.assertEqual(repeat["read_bytes"], 0)
        self.assertEqual(repeat["reused_files"], 11)
        self.assertEqual(repeat["required_bytes"], 0)
        self.assertEqual(repeat["reused_bytes"], plan["required_bytes"])
        extra = self.dest(YT + "user.md")
        extra.write_text("mine")
        report = restore.verify(self.files, list(self.files), self.out)
        self.assertEqual(report["verified_files"], 11)
        self.assertEqual(report["extra"], [YT + "user.md"])
        json.dumps([plan, repeat, report])
        self.dest(alias).write_bytes(b"bad")
        with self.assertRaises(ValueError):
            restore.verify(self.files, [alias], self.out)

    def test_multi_part_resumes_only_after_rehash(self):
        key = self.split()
        third = self.files[key]["parts"][2]
        self.flip(third)
        with self.assertRaisesRegex(ValueError, "video-2.tar"):
            self.run_restore()
        self.assertFalse(self.dest(key).exists())
        self.assertEqual(self.preview()["resume_bytes"], 8)
        temp, = (self.out / ".archive-restore").glob("*.part")
        with temp.open("r+b") as stream:
            stream.seek(5)
            stream.write(b"?")
        self.assertEqual(self.preview()["resume_bytes"], 4)
        self.flip(third)
        (self.store / BASE / "video-0.tar").unlink()
        result = self.run_restore()
        self.assertEqual(result["volumes_read"], 2)
        self.assertEqual(self.dest(key).read_bytes(), b"ABCDEFGHIJKL")
        self.assertFalse(list(temp.parent.iterdir()))

    def test_malformed_segments(self):
        key = self.split()
        original = copy.deepcopy(self.files[key]["parts"])
        for field, value in (("position", 3), ("position", 5), ("position", -1),
                             ("length", 0), ("offset", 1), ("offset", 512 * 1000),
                             ("release", "../outside"), ("member", "/outside")):
            with self.subTest(field=field, value=value):
                parts = self.files[key]["parts"] = copy.deepcopy(original)
                parts[1][field] = value
                with self.assertRaises(ValueError):
                    self.run_restore()
        for parts in (original[::-1], original[:-1], original + [original[0]]):
            self.files[key]["parts"] = parts
            with self.assertRaises(ValueError):
                self.run_restore()
        self.assertFalse(self.out.exists())

    def test_identical_bytes_wrong_member_or_offset(self):
        a, b = self.volume("same.tar", [("file1", b"same"), ("file2", b"same")])
        key = self.file(BILI + "output", b"same", [a])
        a["offset"] = b["offset"]
        with self.assertRaisesRegex(ValueError, "coordinates"):
            self.run_restore()
        a["member"] = "missing"
        with self.assertRaisesRegex(ValueError, "Missing TAR member"):
            self.run_restore()
        self.assertFalse(self.dest(key).exists())

    def test_bad_gzip_hash_never_decompresses(self):
        key = self.file(BILI + "text", b"A", self.volume("text.tar.gz", [("file", b"A")]))
        self.volumes[0]["sha256"] = "f" * 64
        with patch("restore.gzip.GzipFile") as reader, self.assertRaises(ValueError):
            self.run_restore()
        reader.assert_not_called()
        self.assertFalse(self.dest(key).exists())

    def test_whole_file_hash(self):
        key = self.split()
        self.files[key]["sha256"] = sha(b"different")
        with self.assertRaisesRegex(ValueError, "File SHA-256"):
            self.run_restore()
        self.assertFalse(self.dest(key).exists())


    def test_unsafe_key_and_collisions(self):
        for path in ("../user", "/root", "d:/file", "x\\y", "a//b", ".",
                     "file:stream", "Lpt¹.txt", "foo.", "tmp /x", "nul.txt", "con .txt",
                     "x\0x", "cOM1", "a|b", "x?y", "bad\x1f"):
            with self.subTest(path=path):
                key = self.file(BILI + path, b"", [])
                with self.assertRaises(ValueError):
                    self.run_restore([key])
        for left, right in (("Name", "name"), ("Dir/x", "dir/y"), ("a", "a/x"),
                            ("A\u0308", "Ä")):
            keys = [self.file(BILI + name, b"", []) for name in (left, right)]
            with self.assertRaises(ValueError):
                self.run_restore(keys)
        self.assertFalse(self.out.exists())

    def test_existing_files_protected_and_reported(self):
        key = self.split()
        self.dest(key).parent.mkdir(parents=True)
        self.dest(key).write_bytes(b"user")
        self.assertEqual(self.preview()["conflicts"], [key])
        with self.assertRaisesRegex(ValueError, "conflicts"):
            self.run_restore()
        self.assertEqual(self.dest(key).read_bytes(), b"user")
        key = self.file(BILI + "USER", b"", [])
        self.dest(BILI + "user").write_bytes(b"")
        with self.assertRaisesRegex(ValueError, "collision"):
            self.run_restore([key])

    def test_wrong_size_and_missing_volume_stop_before_writes(self):
        self.split()
        (self.store / BASE / "video-1.tar").unlink()
        (self.store / BASE / "video-2.tar").write_bytes(b"short")
        report = self.preview()
        self.assertEqual(report["missing_volumes"], [BASE + "/video-1.tar"])
        self.assertEqual(report["wrong_size_volumes"], [BASE + "/video-2.tar"])
        with self.assertRaises(ValueError):
            self.run_restore()
        self.assertFalse(self.out.exists())

    def test_unsafe_member_after_good_member_never_committed(self):
        for n, kind in enumerate((tarfile.SYMTYPE, tarfile.LNKTYPE, tarfile.CHRTYPE,
                                  tarfile.FIFOTYPE, tarfile.DIRTYPE, "duplicate", "escape")):
            with self.subTest(kind=kind):
                item = tarfile.TarInfo("bogus")
                if kind == "duplicate":
                    item.name = "good"
                elif kind == "escape":
                    item.name = "../escape"
                else:
                    item.type = kind
                name = f"malicious-{n}.tar" + (".gz" if n % 2 else "")
                parts = self.volume(name, [("good", b"X"), (item, b"")])
                key = self.file(YT + "wanted", b"X", [parts[0]])
                with self.assertRaises(ValueError):
                    self.run_restore()
                self.assertFalse(self.dest(key).exists())
                self.assertFalse((self.out / "escape").exists())

    def test_hardlinked_destination_or_volume_rejected(self):
        key = self.split()
        private = self.out.parent / "private"
        private.write_bytes(b"ABCDEFGHIJKL")
        self.dest(key).parent.mkdir(parents=True)
        os.link(private, self.dest(key))
        with self.assertRaises(ValueError):
            self.run_restore()
        self.dest(key).unlink()
        os.link(self.store / BASE / "video-2.tar", self.out / "other")
        with self.assertRaises(ValueError):
            self.run_restore()
        self.assertEqual(private.read_bytes(), b"ABCDEFGHIJKL")

    def test_no_symlink_following(self):
        self.split()
        self.out.mkdir()
        elsewhere = self.out.parent / "elsewhere"
        elsewhere.mkdir()
        link = self.out / "downloads"
        if os.name == "nt":
            # Junctions exercise real reparse-point handling without SeCreateSymbolicLink.
            import _winapi
            _winapi.CreateJunction(str(elsewhere), str(link))
        else:
            link.symlink_to(elsewhere, target_is_directory=True)
        with self.assertRaises(ValueError):
            self.run_restore()
        self.assertEqual(list(elsewhere.iterdir()), [])

    def test_space_reserve_and_write_interruption(self):
        key = self.split()
        with patch("restore._free", return_value=15), self.assertRaises(OSError):
            self.run_restore(min_free=4)
        self.assertFalse(self.out.exists())
        with patch("restore._free", side_effect=[100, 100, 0]), self.assertRaises(OSError):
            self.run_restore(min_free=4)
        self.assertFalse(self.dest(key).exists())
        self.assertEqual(self.preview()["resume_bytes"], 4)
        self.assertEqual(self.run_restore()["volumes_read"], 2)
        self.assertEqual(self.dest(key).read_bytes(), b"ABCDEFGHIJKL")

    def test_user_file_created_during_restore(self):
        key = self.file(BILI + "file", b"A", self.volume("misc.tar", [("file", b"A")]))
        original = restore._read_volume

        def race(*args):
            result = original(*args)
            self.dest(key).parent.mkdir(parents=True)
            self.dest(key).write_bytes(b"mine")
            return result

        with patch("restore._read_volume", side_effect=race), self.assertRaises(OSError):
            self.run_restore()
        self.assertEqual(self.dest(key).read_bytes(), b"mine")

    def test_empty_and_alias(self):
        a = self.file(BILI + "empty", b"", [])
        b = self.file(YT + "empty", b"", self.volume("empty.tar", [("e", b"")]))
        self.assertEqual(self.run_restore([])["files"], 0)
        self.assertFalse(self.out.exists())
        self.assertEqual(self.run_restore()["restored_files"], 2)
        self.assertEqual(self.dest(a).read_bytes(), self.dest(b).read_bytes())

    def test_tar_member_reuse_keeps_separate_outputs(self):
        parts = self.volume("one.tar", [("downloads/" + YT + "old", b"shared")])
        a = self.file(YT + "first", b"shared", parts)
        b = self.file(YT + "second", b"shared", parts)
        plan = self.preview()
        self.assertEqual(plan["minimum_bytes"], 6)
        self.assertEqual(plan["required_bytes"], 12)
        self.run_restore()
        self.dest(a).write_bytes(b"changed")
        self.assertEqual(self.dest(b).read_bytes(), b"shared")

    def test_compressed_unselected_data_is_bounded(self):
        parts = self.volume("text.tar.gz", [("wanted", b"A"), ("oversized", b"X" * 16384)])
        key = self.file(BILI + "wanted", b"A", [parts[0]])
        with patch("restore._MAX_TAR", 4096), self.assertRaisesRegex(ValueError, "outside"):
            self.run_restore()
        self.assertFalse(self.dest(key).exists())

    def test_new_subtitle_reuses_old_volume_and_old_snapshot(self):
        old = self.file(BILI + "demo.ai-zh.srt", b"A",
                        self.volume("text.tar.gz", [("ai", b"A")]), "subtitle", "ai-zh")
        snapshot = dict(self.files)
        new = self.file(BILI + "demo.zh-CN.srt", b"B",
                        self.volume("text.tar.gz", [("zh", b"B")], DELTA), "subtitle", "zh-CN")
        self.assertEqual(self.run_restore()["volumes_read"], 2)
        self.assertEqual(self.dest(new).read_bytes(), b"B")
        self.out = self.out.parent / "old"
        restore.restore(self.store, snapshot, self.volumes[:1], [old], self.out)
        self.assertTrue(self.dest(old).exists())
        self.assertFalse(self.dest(new).exists())

    def test_resume_rejects_replaced_temp_file(self):
        key = self.split()
        self.flip(self.files[key]["parts"][2])
        with self.assertRaises(ValueError):
            self.run_restore()
        temp, = (self.out / ".archive-restore").glob("*.part")
        temp.rename(temp.with_suffix(".previous"))
        temp.write_bytes(b"mine")
        with self.assertRaisesRegex(ValueError, "checkpoint"):
            self.run_restore()
        self.assertEqual(temp.read_bytes(), b"mine")


    def test_plan_handles_offsets_above_32_bits_without_allocating_media(self):
        length = 1536 * 1024**2
        parts = []
        for i in range(4):
            name = f"video-{i}.tar"
            self.volumes.append(dict(name=name, release=BASE, size=length + 10240,
                                     sha256="a" * 64))
            parts.append(dict(release=BASE, volume=name, member=f"segments/video/{i}",
                              position=i * length, length=length, offset=512, sha256="b" * 64))
        key = self.file(BILI + "big.mkv", b"", parts)
        self.files[key]["size"] = length * 4
        report = self.preview()
        self.assertEqual(report["required_bytes"], 6 * 1024**3)
        self.assertEqual(report["minimum_bytes"], 6 * 1024**3)
        self.assertEqual(len(report["missing_volumes"]), 4)
        self.assertFalse(self.out.exists())

    def test_stage_creation_failure_allows_retry(self):
        self.split()
        original = Path.open

        def no_checkpoint_space(path, *args, **kwargs):
            if path.suffix == ".resume":
                raise OSError("disk full")
            return original(path, *args, **kwargs)

        with patch.object(Path, "open", no_checkpoint_space), self.assertRaises(OSError):
            self.run_restore()
        self.assertEqual(self.run_restore()["restored_files"], 1)

