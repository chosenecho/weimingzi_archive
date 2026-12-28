"""CLI integration with the actual loopback fixture. All files are disposable."""
from contextlib import redirect_stderr, redirect_stdout
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import archive
import loopback
import manifest
from mock_releases import Server


BASE = "archive-base-2026.12.28"
DELTA = "archive-delta-2026.12.28-2"
REV = "e" * 40
PREFIX = "bilibili/bili_23191782/"


class LocalRelease(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.store = self.root / "local"
        self.state = self.root / "maintenance"
        self.out = self.root / "reader"
        self.server = self.enter_server()
        self.upload = ("simulate-upload", "--port", self.server.port, "--store", self.store,
                       "--state", self.state, "--revision", REV)
        self.fetch = ("simulate-fetch", "--port", self.server.port, "--output", self.out)
        self.key = PREFIX + "三分课 [BVdemo_p2]"
        self.audio = self.key + ".m4a"

    def enter_server(self):
        server = Server(self.root / "service", page_size=1)
        server.__enter__()
        self.addCleanup(server.__exit__, None, None, None)
        return server

    def cli(self, *args, fail=False):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            exit_code = archive.main(list(map(str, args)))
        self.assertNotIn("/signed/", out.getvalue() + err.getvalue())
        if fail:
            self.assertNotEqual(exit_code, 0, out.getvalue())
            return
        self.assertEqual(exit_code, 0, err.getvalue())
        return json.loads(out.getvalue())

    def fixture(self):
        def box(tag, payload):
            return (8 + len(payload)).to_bytes(4, "big") + tag + payload

        folder = self.root / "inputs"
        data = {self.key + ".info.json": manifest.canonical({"id": "BVdemo_p2", "title": "中文课"}),
                self.audio: box(b"ftyp", b"M4A ") + box(b"mdat", b"music" * 600),
                self.key + ".mp4": box(b"ftyp", b"isom") + box(b"mdat", b"video" * 500)}
        for key, raw in data.items():
            dest = folder / key
            dest.parent.mkdir(exist_ok=True, parents=True)
            dest.write_bytes(raw)
        build = ("build", "--downloads", folder, "--store", self.store, "--work", self.root / "work")
        self.cli(*build, "--tag", BASE)
        sub = self.key + ".zh-CN.srt"
        (folder / sub).write_text("1\n00:00:00,000 --> 00:00:01,000\n补课\n", encoding="utf-8")
        self.cli(*build, "--tag", DELTA, "--parent", BASE)
        return data, sub

    def test_local_history_and_anonymous_cli(self):
        data, sub = self.fixture()
        first = manifest.load(self.store, BASE)
        last = manifest.load(self.store, DELTA)
        original_index = (self.store / "catalog/releases.json").read_bytes()
        p2 = ("--id", "BVdemo_p2", "--type", "audio")
        self.cli(*self.upload, "--tag", BASE)
        self.cli(*self.fetch, "--tag", BASE, "--digest", first.digest, *p2, fail=True)
        self.assertFalse(self.out.exists())
        self.cli(*self.upload, "--tag", BASE, "--promote")
        self.cli(*self.upload, "--tag", DELTA, "--promote")
        self.assertEqual(manifest.registry(self.state)["latest"], DELTA)
        self.assertEqual((self.store / "catalog/releases.json").read_bytes(), original_index)
        again = self.cli(*self.upload, "--tag", DELTA, "--promote")
        self.assertEqual(again["sent_bytes"], 0)
        pin = (*self.fetch, "--tag", DELTA, "--digest", last.digest)
        self.cli(*pin, fail=True)
        self.cli(*pin, "--all", *p2, fail=True)
        self.cli(*self.fetch, "--tag", DELTA, "--digest", first.digest, *p2, fail=True)
        plan = self.cli(*pin, *p2, "--plan")
        self.assertEqual(plan["transfer_bytes"], 0)
        self.assertIn(sub, plan["related_not_selected"])
        self.assertFalse(self.out.exists())
        self.server.fault("expire", "audio-0001.tar")
        got = self.cli(*pin, *p2)
        self.assertTrue(got["simulation"])
        self.assertEqual(got["range_volumes"], [BASE + "/audio-0001.tar"])
        self.assertEqual(got["transfer_bytes"], len(data[self.audio]))
        self.assertEqual(got["received_bytes"], got["metadata_bytes"] + len(data[self.audio]))
        self.assertEqual((self.out / "downloads" / self.audio).read_bytes(), data[self.audio])
        self.assertEqual(self.cli(*pin, *p2)["transfer_bytes"], 0)
        self.cli(*pin, "--all")
        self.assertEqual(self.cli("verify", "--store", self.store, "--output", self.out,
                                  "--tag", DELTA, "--all")["verified_files"], 4)

    def test_disallow_cross_origin_and_non_simulator(self):
        for value in [0, 65536, True, "https://example.invalid", None]:
            with self.assertRaises(ValueError):
                loopback.Client(value)
        c = loopback.Client(self.server.port)
        for path in ["//example.invalid/a", "http://example.invalid/a",
                     "http://127.0.0.1:0/x", "/asset\r\nCookie: demo", "/x#y",
                     "https://127.0.0.1/a", "http://user@127.0.0.1:1/x"]:
            with self.assertRaises(ValueError), c.open(path):
                self.fail("unsafe redirect")
        with patch.object(c, "_decode", return_value={"simulation": "other"}):
            with self.assertRaises(ValueError):
                c.json("POST", "/not-written", {})
        self.assertFalse(self.server.events)
        with self.assertRaises(ValueError):
            c.json("DELETE", "/anything")

    def test_no_state_inside_source(self):
        self.cli(*self.upload, "--tag", BASE, "--state", self.store / "progress", fail=True)
        self.assertFalse(self.store.exists())
        self.assertFalse(self.server.events)

    def test_second_writer_cannot_touch_draft(self):
        import publish
        self.fixture()
        with publish._writer(self.state):
            with self.assertRaisesRegex(ValueError, "独占"):
                publish.rehearse(loopback.Client(self.server.port), self.store, BASE, self.state, REV)
        self.assertFalse(self.server.events)
        self.assertEqual(self.cli(*self.upload, "--tag", BASE)["phase"], "draft")

    def test_public_cli_failure_preserves_status(self):
        self.fixture()
        err = io.StringIO()
        args = [*self.upload, "--tag", BASE, "--promote"]
        with patch("publish._register", side_effect=OSError("simulation")), redirect_stderr(err):
            self.assertEqual(archive.main(list(map(str, args))), 1)
        self.assertIn("已公开、未登记", err.getvalue())
        self.assertIsNone(manifest.registry(self.state)["latest"])
        repaired = self.cli(*args)
        self.assertEqual((repaired["phase"], repaired["sent_bytes"]), ("registered", 0))
