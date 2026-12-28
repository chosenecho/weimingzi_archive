import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

import archive

BASE = "archive-base-2026.12.28"
DELTA = "archive-delta-2026.12.29"
PREFIX = "bilibili/bili_23191782/"


class Cli(unittest.TestCase):
    def setUp(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.root = Path(d.name)
        self.input = self.root / "input"
        self.store = self.root / "store"
        self.output = self.root / "output"
        self.meta = PREFIX + "课 [BVdemo].info.json"
        self.sub = PREFIX + "课 [BVdemo].ai-zh.srt"
        self.write(self.meta, '{"id":"BVdemo","title":"中文讲义","http_headers":{"Cookie":"fixture-only"}}')
        self.write(self.sub, "1\n00:00:00,000 --> 00:00:01,000\n离线字幕\n")
        self.read = ("--store", self.store)
        self.intake = ("--downloads", self.input, "--work", self.root / "tmp", *self.read)

    def write(self, name, value):
        path = self.input / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(value, "utf8")

    def cli(self, *args, code=0):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            actual = archive.main(list(map(str, args)))
        self.assertEqual(actual, code, err.getvalue())
        self.assertNotIn("fixture-only", out.getvalue() + err.getvalue())
        if out.getvalue():
            return json.loads(out.getvalue())
        self.assertTrue(err.getvalue())

    def test_offline_flow(self):
        report = self.root / "reports" / "private.json"
        r = self.cli("audit", *self.intake, "--report", report)
        self.assertEqual(r["status"], "checked")
        self.assertFalse(self.store.exists())
        self.assertEqual(len(json.loads(report.read_bytes())["decisions"]), 2)
        self.cli("audit", *self.intake, "--report", report, code=1)
        first = self.cli("build", *self.intake, "--tag", BASE)
        self.assertEqual(first["status"], "local")
        self.assertEqual(self.cli("versions", *self.read)["latest"], BASE)
        self.assertEqual(self.cli("show", *self.read)["sha256"], first["sha256"])
        criteria = ("--id", "BVdemo", "--platform", "bilibili", "--type", "subtitle", "--language", "ai-zh")
        found = self.cli("list", *self.read, *criteria)
        self.assertEqual(list(found["files"]), [self.sub])
        out = ("--output", self.output)
        r = self.cli("restore", *self.read, *out, "--plan", *criteria)
        self.assertEqual(r["files"], 1)
        self.assertEqual(r["tag"], BASE)
        self.assertEqual(r["sha256"], first["sha256"])
        self.assertEqual(r["related_not_selected"], [self.meta])
        self.assertEqual(r["reserve_bytes"], 1024**3)
        self.assertTrue(all("/subtitle-" in v for v in r["volumes"]))
        full = self.cli("restore", *self.read, *out, "--plan", "--all", "--reserve-mib", 2**44)
        self.assertFalse(full["space_sufficient"])
        self.assertEqual(full["related_not_selected"], [])
        single = self.cli("restore", *self.read, *out, "--plan", "--path", self.meta)
        self.assertEqual(single["related_not_selected"], [self.sub])
        self.cli("restore", *self.read, *out, "--plan", "--all", "--reserve-mib", -1, code=1)
        self.assertFalse(self.output.exists())
        self.cli("restore", *self.read, *out, "--path", self.sub)
        db = self.root / "partial.sqlite"
        self.assertFalse(self.cli("index", *self.read, *out, "--db", db)["coverage"]["complete"])
        self.assertTrue(self.cli("search", "--db", db, "离线")["hits"])
        r = self.cli("restore", *self.read, *out, "--all")
        self.assertEqual(r["reused_files"], 1)
        self.assertEqual(self.cli("verify", *self.read, *out, "--all")["verified_files"], 2)
        self.assertEqual(len(self.cli("verify", *self.read, "--volumes")["verified_volumes"]), 2)
        browse = self.store / "browse"
        self.cli("catalog", *self.read, "--output", browse)
        self.assertTrue((browse / "README.md").is_file())
        self.assertEqual(self.cli("build", *self.intake, "--tag", DELTA, "--parent", BASE)["status"],
                         "unchanged")
        self.assertEqual(self.cli("versions", *self.read)["latest"], BASE)
        self.cli("show", *self.read, "--digest", "0"*64, code=1)
        pin = ("--digest", first["sha256"], "--tag", BASE)
        self.assertEqual(self.cli("show", *self.read, *pin)["manifest"]["files"], 2)
        self.cli("restore", *self.read, *out, "--id", "absent", code=1)
        self.cli("restore", *self.read, *out, code=1)
        self.cli("restore", *self.read, *out, "--all", *criteria, code=1)
        self.cli("restore", *self.read, "--output", self.store, "--all", code=1)

    def test_sibling_work_paths_are_valid_but_archive_keys_remain_strict(self):
        program = self.root / "program"
        program.mkdir()
        previous = Path.cwd()
        os.chdir(program)
        try:
            read = ("--store", "../store")
            out = ("--output", "../output")
            db = ("--db", "../search.sqlite")
            self.cli("build", "--downloads", "../input", *read, "--work", "../scratch", "--tag", BASE)
            self.cli("catalog", *read, "--output", "../store/browse")
            self.assertEqual(self.cli("restore", *read, *out, "--all", "--plan")["files"], 2)
            self.cli("restore", *read, *out, "--all")
            self.assertEqual(self.cli("verify", *read, *out, "--all")["verified_files"], 2)
            self.cli("index", *read, *out, *db)
            self.assertTrue(self.cli("search", *db, "离线")["hits"])
            self.cli("restore", *read, *out, "--path", "../" + self.sub, code=1)
            self.cli("restore", *read, "--output", "../output/../store", "--all", code=1)
        finally:
            os.chdir(previous)

    def test_blocked_no_install_and_explicit_selection(self):
        self.write(PREFIX + "odd.txt", "D:/tmp/fixture-only mixed body")
        report = self.root / "report.json"
        result = self.cli("build", *self.intake, "--report", report, "--tag", BASE, code=1)
        self.assertEqual(result["status"], "blocked")
        self.assertFalse(self.store.exists())
        keys = self.root / "paths.json"
        keys.write_text(json.dumps([self.meta, self.sub]), encoding="utf8")
        self.cli("build", *self.intake, "--include", keys, "--tag", BASE)
        self.assertEqual(self.cli("show", *self.read)["manifest"]["files"], 2)
        keys.write_text("[]", "utf8")
        delete = self.root / "remove.json"
        delete.write_text(json.dumps([self.sub]), "utf8")
        self.cli("build", *self.intake, "--include", keys, "--withdraw", delete,
                 "--parent", BASE, "--tag", DELTA)
        self.assertEqual(self.cli("show", *self.read)["manifest"]["files"], 1)
        self.assertTrue((self.input / self.sub).is_file())

    def test_output_guards_and_disk_reserve(self):
        self.cli("build", "--downloads", self.input, "--store", self.input / "nested", "--tag", BASE, code=1)
        self.assertFalse((self.input / "nested").exists())
        self.cli("audit", *self.intake, "--report", self.input / "oops.json", code=1)
        self.assertFalse((self.input / "oops.json").exists())
        self.cli("build", *self.intake, "--tag", BASE, "--reserve-mib", 2**44, code=1)
        self.assertFalse(self.store.exists())
        self.cli("build", *self.intake, "--tag", DELTA, code=1)
