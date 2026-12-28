"""Synthetic releases only. The client exposes no registry, REST or upload API."""

import io
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import download
import loopback
import manifest
import restore


BASE = "archive-base-2026.12.28"
DELTA = "archive-delta-2026.12.29"
ROOT = "bilibili/bili_23191782/"
AUDIO = ROOT + "a.m4a"
ALIAS = ROOT + "alias.m4a"
SECOND = ROOT + "b.m4a"
VIDEO = ROOT + "v.mp4"
SUB = ROOT + "补交.zh.srt"


class Reply(io.BytesIO):
    def read(self, size=-1):
        data = super().read(size)
        self.client.received += len(data)
        return data


class Client:
    """Serve synthetic assets by stable path, with faults by request number."""

    def __init__(self, store, faults=None):
        self.assets = {loopback.download_path(folder.name, p.name): p.read_bytes()
                       for folder in store.glob("archive-*") for p in folder.iterdir()}
        self.received = 0
        self.calls = []
        self.faults = faults or {}

    def open(self, path, start=None, length=None):
        self.calls.append((path, start, length))
        fault = self.faults.get(len(self.calls))
        data = self.assets[path]
        status, headers = 200, {}
        if start is not None and fault not in ("ignore", "bad_padding"):
            end, total = start + length - 1, len(data)
            data = data[start:end + 1]
            status = 206
            start += fault == "offset"
            end += fault == "end"
            total += fault == "total"
            headers["Content-Range"] = f"bytes {start}-{end}/{total}"
        if fault != "unknown":
            headers["Content-Length"] = str(len(data) + (fault == "length"))
        if fault in ("short", "unknown"):
            data = data[:-1]
        if fault == "extra":
            data += b"x"
        if fault in ("corrupt", "bad_padding"):
            data = data[:-1] + bytes([data[-1] ^ 1])
        response = Reply(data)
        response.status = status
        response.client = self
        response.getheader = headers.get
        return response


class DownloadTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        self.output = root / "out"
        self.store = root / "store"
        self.files, self.sources = {}, {}

        def add(key, role, data):
            path = root / key.split("/")[-1]
            path.write_bytes(data)
            self.sources[key] = path
            self.files[key] = dict(platform="bilibili", target_id="bili_23191782",
                                   path=path.name, role=role, language="", redacted=False,
                                   size=len(data), sha256=manifest.sha(path))

        add(AUDIO, "audio", b"12345")
        add(ALIAS, "audio", b"12345")
        add(SECOND, "audio", b"678")
        add(VIDEO, "video", b"abcdefghijkl")
        items = [dict(platform="bilibili", target_id="bili_23191782", kind="video",
                      id="BVdemo_p2", files=[AUDIO, VIDEO])]
        base = manifest.create(self.store, BASE, self.files, items, self.sources,
                               limits={"video": 4})
        add(SUB, "subtitle", b"new subtitle")
        self.snap = manifest.create(self.store, DELTA, self.files, items, self.sources, parent=base)
        self.client = Client(self.store)

    def fetch(self, *keys, **kwargs):
        return download.fetch(self.client, self.snap, keys, self.output, **kwargs)

    def dest(self, key):
        return self.output / "downloads" / key

    def test_snapshot_and_selection_across_releases(self):
        snap = download.snapshot(self.client, DELTA, self.snap.digest)
        self.assertEqual(snap, self.snap)
        self.assertEqual(self.client.calls, [
            (loopback.download_path(DELTA, name), None, None)
            for name in ("manifest.json", "files.jsonl.gz", "items.jsonl.gz")])
        keys = restore.select_files(snap.files, snap.items, ids=["BVdemo_p2"], roles=["audio"])
        report = download.fetch(self.client, snap, keys, self.output)
        part, = snap.files[AUDIO]["parts"]
        self.assertEqual(self.client.calls[3:], [
            (loopback.download_path(BASE, part["volume"]), part["offset"], 5)])
        self.assertEqual(report["transfer_bytes"], 5)
        self.assertEqual(report["range_volumes"], [BASE + "/" + part["volume"]])
        self.assertEqual(report["verified_volumes"], [])
        self.assertEqual(self.dest(AUDIO).read_bytes(), b"12345")
        self.assertFalse(self.dest(VIDEO).exists())

    def test_reject_untrusted_manifest_and_either_corrupt_table(self):
        with self.assertRaises(ValueError):
            download.snapshot(self.client, DELTA, "0" * 64)
        self.assertEqual(len(self.client.calls), 1)
        for request in (1, 2, 3):
            with self.subTest(request=request), self.assertRaises(ValueError):
                download.snapshot(Client(self.store, {request: "corrupt"}), DELTA, self.snap.digest)

    def test_plan_alias_gzip_and_repeat(self):
        keys = AUDIO, ALIAS, SUB
        gz = next(v for v in self.snap.volumes if v["name"].endswith(".gz"))
        plan = self.fetch(*keys, plan=True)
        self.assertFalse(self.output.exists())
        self.assertFalse(self.client.calls)
        self.assertEqual(plan["minimum_bytes"], gz["size"] + 5)
        self.assertEqual(plan["required_bytes"], gz["size"] + plan["bytes"])
        report = self.fetch(*keys)
        self.assertEqual(len(self.client.calls), 2)
        self.assertEqual(self.client.calls[-1], (loopback.download_path(DELTA, gz["name"]), None, None))
        self.assertEqual(report["verified_volumes"], [DELTA + "/" + gz["name"]])
        self.assertEqual(report["transfer_bytes"], plan["minimum_bytes"])
        self.assertEqual(report["restored_files"], 3)
        restore.verify(self.snap.files, list(keys), self.output)
        again = self.fetch(*keys)
        self.assertEqual(again["reused_files"], 3)
        self.assertEqual(again["transfer_bytes"], 0)
        self.assertFalse(again["volumes"])
        self.assertEqual(len(self.client.calls), 2)

    def test_ignored_range_uses_same_response_and_counts_previous_range(self):
        self.client.faults[2] = "ignore"
        report = self.fetch(AUDIO, SECOND)
        self.assertEqual(len(self.client.calls), 2)
        self.assertEqual(report["transfer_bytes"], report["fallback_bytes"] + 5)
        self.assertEqual(report["verified_volumes"], report["volumes"])
        self.assertFalse(report["range_volumes"])
        restore.verify(self.snap.files, [AUDIO, SECOND], self.output)

    def test_invalid_response_never_commits(self):
        for fault in ("offset", "end", "total", "length", "unknown", "short",
                      "corrupt", "extra", "bad_padding"):
            with self.subTest(fault=fault):
                self.client = Client(self.store, {1: fault})
                with self.assertRaisesRegex(ValueError, "audio-"):
                    self.fetch(AUDIO)
                self.assertFalse(self.dest(AUDIO).exists())
                self.assertFalse(list((self.output / ".archive-restore").iterdir()))
        for fault in ("corrupt", "short"):
            self.client = Client(self.store, {1: fault})
            with self.assertRaisesRegex(ValueError, "subtitle-"):
                self.fetch(SUB)
            self.assertFalse(self.dest(SUB).exists())

    def test_resume_after_truncation_rechecks_saved_ranges(self):
        self.client.faults[3] = "short"
        with self.assertRaisesRegex(ValueError, "video-0003"):
            self.fetch(VIDEO)
        self.assertEqual(self.client.received, 11)
        self.assertFalse(self.dest(VIDEO).exists())
        self.assertEqual(self.fetch(VIDEO, plan=True)["resume_bytes"], 8)
        part, = (self.output / ".archive-restore").glob("*.part")
        with part.open("r+b") as stream:
            stream.write(b"X")
        retry = self.fetch(VIDEO)
        self.assertEqual(retry["resume_bytes"], 4)
        self.assertEqual(retry["transfer_bytes"], 8)
        self.assertEqual(len(self.client.calls), 5)
        self.assertEqual(self.dest(VIDEO).read_bytes(), b"abcdefghijkl")

    def test_retry_uses_whole_volume_at_original_file_position(self):
        self.client.faults.update({2: "corrupt", 3: "ignore"})
        with self.assertRaisesRegex(ValueError, "video-0002"):
            self.fetch(VIDEO)
        retry = self.fetch(VIDEO)
        self.assertEqual(retry["resume_bytes"], 4)
        self.assertEqual(retry["verified_volumes"], [BASE + "/video-0002.tar"])
        self.assertEqual(retry["range_volumes"], [BASE + "/video-0003.tar"])
        size = (self.store / BASE / "video-0002.tar").stat().st_size
        self.assertEqual(retry["transfer_bytes"], size + 4)
        self.assertEqual(self.dest(VIDEO).read_bytes(), b"abcdefghijkl")

    def test_space_for_cache_and_conflicts(self):
        plan = self.fetch(SUB, plan=True)
        with patch("restore._free", return_value=plan["required_bytes"]):
            with self.assertRaises(OSError):
                self.fetch(SUB, min_free=1)
        self.assertFalse(self.client.calls)
        self.client.faults[1] = "ignore"
        with patch("restore._free", return_value=100):
            with self.assertRaises(OSError):
                self.fetch(AUDIO)
        self.assertEqual(self.client.received, 0)
        self.dest(AUDIO).parent.mkdir(parents=True, exist_ok=True)
        self.dest(AUDIO).write_bytes(b"mine")
        with self.assertRaises(ValueError):
            self.fetch(AUDIO, SUB)
        self.assertEqual(len(self.client.calls), 1)
        self.assertEqual(self.dest(AUDIO).read_bytes(), b"mine")
