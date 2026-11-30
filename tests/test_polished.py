"""Offline tests for the polished Markdown + polished.db release stream."""
import csv
import json
import sqlite3
import sys
import tempfile
import unittest
import shutil
from unittest import mock
import tarfile
from contextlib import closing
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import archive_common as common
import export_policy as policy
import package_delta as delta
import package_polished as polished
import restore

GROUP_BILI = "bili_23191782"
GROUP_YT = "yt_wujixuanshi"
BASE_TAG = "polished-base-2017.12.14-2026.11.26"
DELTA_TAG = "polished-delta-2026.11.27-2026.11.29"


class PolishedStreamTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()
        restore.MANIFEST_PINS.clear()
        restore.RELEASE_ENTRIES.clear()

    def _make_fake_repo(self) -> Path:
        repo = self.root / "repo"
        (repo / "catalog").mkdir(parents=True)
        (repo / "manifests").mkdir(parents=True)
        with (repo / "catalog" / f"asr_{GROUP_BILI}.csv").open(
            "w", encoding="utf-8", newline=""
        ) as f:
            w = csv.DictWriter(
                f,
                fieldnames=[
                    "video_id",
                    "upload_date",
                    "title",
                    "duration_sec",
                    "source_url",
                    "txt_rel_path",
                    "srt_rel_path",
                    "json_rel_path",
                    "asr_status",
                    "asr_finished_at",
                ],
            )
            w.writeheader()
            w.writerow(
                {
                    "video_id": "BV1gW411a7yC",
                    "upload_date": "2017-12-14",
                    "title": "2017-12-14 - 【人文】哲学入门教程—导言 [BV1gW411a7yC]",
                    "duration_sec": "1123.99",
                    "source_url": "https://www.bilibili.com/video/BV1gW411a7yC",
                    "txt_rel_path": f"data/transcripts/{GROUP_BILI}/2017-12-14 - 【人文】哲学入门教程—导言 [BV1gW411a7yC].txt",
                    "srt_rel_path": "",
                    "json_rel_path": "",
                    "asr_status": "done",
                    "asr_finished_at": "2026-11-25T17:04:57Z",
                }
            )
            for part in (1, 2):
                w.writerow(
                    {
                        "video_id": f"BV19h411Y7bv_p{part}",
                        "upload_date": "2021-05-24",
                        "title": f"2021-05-24 - 【主义主义】致分哲小将2.0 [BV19h411Y7bv_p{part}]",
                        "duration_sec": "846.98",
                        "source_url": f"https://www.bilibili.com/video/BV19h411Y7bv?p={part}",
                        "txt_rel_path": f"data/transcripts/{GROUP_BILI}/2021-05-24 - 【主义主义】致分哲小将2.txt",
                        "srt_rel_path": "",
                        "json_rel_path": "",
                        "asr_status": "done",
                        "asr_finished_at": "2026-11-25T18:58:09Z",
                    }
                )
        with (repo / "catalog" / f"asr_{GROUP_YT}.csv").open(
            "w", encoding="utf-8", newline=""
        ) as f:
            w = csv.DictWriter(
                f,
                fieldnames=[
                    "video_id",
                    "upload_date",
                    "title",
                    "duration_sec",
                    "source_url",
                    "txt_rel_path",
                    "srt_rel_path",
                    "json_rel_path",
                    "asr_status",
                    "asr_finished_at",
                ],
            )
            w.writeheader()
            w.writerow(
                {
                    "video_id": "AfkwAfkiHDk",
                    "upload_date": "2020-12-23",
                    "title": "2020-12-23 - 【二十分钟哲学】主体是什么 [AfkwAfkiHDk]",
                    "duration_sec": "1200.0",
                    "source_url": "https://www.youtube.com/watch?v=AfkwAfkiHDk",
                    "txt_rel_path": f"data/transcripts/{GROUP_YT}/2020-12-23 - 【二十分钟哲学】主体是什么 [AfkwAfkiHDk].txt",
                    "srt_rel_path": "",
                    "json_rel_path": "",
                    "asr_status": "done",
                    "asr_finished_at": "2026-11-25T19:00:00Z",
                }
            )
        common.atomic_write_json(
            repo / "catalog" / "releases.json",
            {"schema_version": 1, "streams": {}},
        )
        return repo

    def _make_fake_polish_root(self) -> Path:
        root = self.root / "polish"
        (root / ".data").mkdir(parents=True)
        out_bili = root / "output" / "asr-polish" / GROUP_BILI
        out_yt = root / "output" / "asr-polish" / GROUP_YT
        out_bili.mkdir(parents=True)
        out_yt.mkdir(parents=True)

        f1 = "2017-12-14 - 【人文】哲学入门教程—导言 [BV1gW411a7yC].txt"
        f2 = "2021-05-24 - 【主义主义】致分哲小将2.txt"
        f3 = "2020-12-23 - 【二十分钟哲学】主体是什么 [AfkwAfkiHDk].txt"
        (out_bili / f1).write_text("第一段正文。\n\n第二段正文。\n", encoding="utf-8")
        (out_bili / f2).write_text("共享路径的润色文稿。\n", encoding="utf-8")
        (out_yt / f3).write_text("YouTube 润色文稿。\n", encoding="utf-8")

        db = root / ".data" / "state.db"
        with closing(sqlite3.connect(db)) as conn:
            conn.executescript(
                """
                CREATE TABLE documents (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    source_group TEXT NOT NULL,
                    file_name TEXT NOT NULL,
                    rel_path TEXT NOT NULL UNIQUE,
                    source_origin_path TEXT,
                    video_id TEXT,
                    publish_date TEXT,
                    title TEXT NOT NULL,
                    size_bytes INTEGER NOT NULL,
                    char_count INTEGER NOT NULL,
                    line_count INTEGER NOT NULL,
                    sha256 TEXT NOT NULL,
                    status TEXT NOT NULL,
                    flow_id TEXT NOT NULL,
                    job_id TEXT,
                    output_path TEXT,
                    imported_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE TABLE jobs (
                    id TEXT PRIMARY KEY,
                    model_id TEXT NOT NULL,
                    provider TEXT NOT NULL,
                    total_chunks INTEGER NOT NULL,
                    completed_chunks INTEGER NOT NULL,
                    error_message TEXT
                );
                CREATE TABLE audits (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    job_id TEXT NOT NULL,
                    status TEXT NOT NULL,
                    finding_count INTEGER NOT NULL,
                    high_count INTEGER NOT NULL,
                    medium_count INTEGER NOT NULL,
                    low_count INTEGER NOT NULL
                );
                CREATE TABLE revisions (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    job_id TEXT NOT NULL,
                    status TEXT NOT NULL,
                    applied_count INTEGER NOT NULL,
                    skipped_count INTEGER NOT NULL,
                    failed_count INTEGER NOT NULL
                );
                CREATE TABLE private_rounds (secret TEXT);
                INSERT INTO private_rounds VALUES ('C:\\secret\\token');
                """
            )
            docs = [
                (1, GROUP_BILI, f1, "BV1gW411a7yC", "2017-12-14", "【人文】哲学入门教程—导言", 100, "completed", "job1", f"output/asr-polish/{GROUP_BILI}/{f1}"),
                (2, GROUP_BILI, f2, None, "2021-05-24", "【主义主义】致分哲小将2", 200, "completed_with_failures", "job2", f"output/asr-polish/{GROUP_BILI}/{f2}"),
                (3, GROUP_YT, f3, "AfkwAfkiHDk", "2020-12-23", "【二十分钟哲学】主体是什么", 150, "completed", "job3", f"output/asr-polish/{GROUP_YT}/{f3}"),
                (4, "other_creator", "skip.txt", "BVskip", "2022-01-01", "skip", 50, "failed", "job4", "C:\\private\\skip.txt"),
            ]
            for doc_id, grp, fn, vid, pdate, title, chars, st, jid, outp in docs:
                conn.execute(
                    "INSERT INTO documents(id,source_group,file_name,rel_path,source_origin_path,video_id,publish_date,title,size_bytes,char_count,line_count,sha256,status,flow_id,job_id,output_path,imported_at,updated_at) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (doc_id, grp, fn, f"source/{grp}/{fn}", r"C:\private\origin.txt", vid, pdate, title, chars, chars, 5, "a" * 64, st, "asr-polish", jid, outp, "2026-11-28T00:00:00Z", "2026-11-29T00:00:00Z"),
                )
                conn.execute(
                    "INSERT INTO jobs VALUES (?,?,?,?,?,?)",
                    (jid, "auto/deepseek-v4.1-flash", "http://127.0.0.1:8080", 3, 3, "C:\\private\\err"),
                )
                conn.execute(
                    "INSERT INTO audits(job_id,status,finding_count,high_count,medium_count,low_count) VALUES (?,?,?,?,?,?)",
                    (jid, "completed", 2, 0, 1, 1),
                )
                conn.execute(
                    "INSERT INTO revisions(job_id,status,applied_count,skipped_count,failed_count) VALUES (?,?,?,?,?)",
                    (jid, "completed", 3, 0, 0),
                )
            conn.commit()
        return root

    def test_package_and_offline_restore_roundtrip(self):
        repo = self._make_fake_repo()
        polish_root = self._make_fake_polish_root()
        out_dir = self.root / "dist"
        tag = polished.detect_latest_polished_tag(
            polish_root / ".data" / "state.db",
            list(policy.ALLOWED_GROUPS),
            repo_root=repo,
        )
        self.assertEqual(tag, "polished-base-2017.12.14-2021.05.24")

        manifest, stats = polished.package_polished(
            tag=tag,
            polish_root=polish_root,
            out_dir=out_dir,
            groups=list(policy.ALLOWED_GROUPS),
            repo_root=repo,
        )
        self.assertEqual(manifest["modules"], ["polished"])
        self.assertEqual(len(manifest["assets"]), 3)
        pol_stats = stats["modules"]["polished"]
        self.assertEqual(pol_stats["total_db_records"], 4)
        self.assertEqual(pol_stats["total_md_files"], 3)

        # Offline restore using restore.py
        dest = self.root / "restored"
        dest.mkdir()
        result = restore.restore_single_release(
            repo="o/r",
            tag=tag,
            work_dir=out_dir,
            dest_dir=dest,
            preset="light",
            groups=None,
            modules=["polished"],
            tiers=None,
            online=False,
            skip_verify=False,
            list_only=False,
        )
        self.assertEqual(result.archive_count, 3)
        self.assertEqual(result.extracted_file_count, 4)  # 3 md + 1 db

        md1 = dest / "data/polished" / GROUP_BILI / "2017-12-14 - 【人文】哲学入门教程—导言 [BV1gW411a7yC].md"
        self.assertTrue(md1.is_file())
        content = md1.read_text(encoding="utf-8")
        self.assertTrue(content.startswith("# 【人文】哲学入门教程—导言\n\n第一段正文。"))

        md_shared = dest / "data/polished" / GROUP_BILI / "2021-05-24 - 【主义主义】致分哲小将2.md"
        self.assertTrue(md_shared.is_file())
        self.assertTrue(
            md_shared.read_text(encoding="utf-8").startswith("# 【主义主义】致分哲小将2.0\n\n")
        )

        db_path = dest / "data/db/polished.db"
        self.assertTrue(db_path.is_file())
        with closing(sqlite3.connect(db_path)) as conn:
            tables = {
                r[0]
                for r in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
                )
            }
            self.assertEqual(tables, {"polished_documents"})
            self.assertEqual(
                conn.execute("SELECT COUNT(*) FROM polished_documents").fetchone()[0], 4
            )
            # Ensure no private paths leaked
            dumped = "\n".join(conn.iterdump())
            self.assertNotIn("C:\\", dumped)
            self.assertNotIn("127.0.0.1", dumped)
            self.assertNotIn("other_creator", dumped)

    def test_readme_snapshot_includes_polished_when_present(self):
        repo = self.root / "readme_repo"
        repo.mkdir()
        (repo / "README.md").write_text(
            f"before\n{delta.README_TABLE_START}\nold\n{delta.README_TABLE_END}\nafter\n",
            encoding="utf-8",
        )
        stats = {
            "modules": {
                "asr": {
                    "latest_tag": "asr-base-2017.12.14-2026.07.17",
                    "delta_tags": [],
                    "total_db_records": 2088,
                    "total_duration_hours": 1690.18,
                    "content_date_max": "2026-11-26",
                },
                "archive": {
                    "latest_tag": "archive-base-2017.12.14-2026.11.27",
                    "delta_tags": [],
                    "total_videos": 1799,
                    "total_dynamics": 2776,
                    "total_articles": 71,
                    "total_comments": 216971,
                },
                "polished": {
                    "latest_tag": BASE_TAG,
                    "delta_tags": [],
                    "content_date_min": "2017-12-14",
                    "content_date_max": "2026-11-26",
                    "total_db_records": 2088,
                    "total_md_files": 2087,
                    "total_output_chars": 23731808,
                    "groups": {
                        GROUP_BILI: {"md_files": 1982},
                        GROUP_YT: {"md_files": 105},
                    },
                },
            }
        }
        delta.update_readme_snapshot_section(repo, stats)
        rendered = (repo / "README.md").read_text(encoding="utf-8")
        self.assertIn("润色精校", rendered)
        self.assertIn(BASE_TAG, rendered)
        self.assertIn("catalog/polished_bili_23191782.csv", rendered)


    def _baseline(self):
        repo = self._make_fake_repo()
        source = self._make_fake_polish_root()
        out = self.root / "base"
        manifest, _ = polished.package_polished(BASE_TAG, source, out,
            list(policy.ALLOWED_GROUPS), repo_root=repo)
        from release_metadata import promote_baseline_metadata
        promote_baseline_metadata(out, repo, "polished", manifest)
        return repo, source, out

    def _detect(self, repo, source, name):
        return delta.detect_polished_delta(source, repo, self.root / name)

    def _package(self, detected, tag, name):
        return delta.package_polished_delta(detected, tag=tag,
            base_tag=BASE_TAG, repo="fixture/archive", out_dir=self.root / name,
            max_part_raw_mb=450, compresslevel=1)

    def _restore(self, out, dest):
        return restore.restore_single_release(repo="fixture/archive", tag=out.name,
            work_dir=out, dest_dir=dest, preset="full", groups=None,
            modules=["polished"], tiers=None, online=False, skip_verify=False,
            list_only=False)

    def test_baseline_is_noop_and_missing_outputs_are_not_deletions(self):
        repo, source, _ = self._baseline()
        before = (repo / "catalog/items_polished.jsonl").read_bytes()
        self.assertIsNone(self._detect(repo, source, "noop"))
        next((source / "output/asr-polish" / GROUP_BILI).glob("*.txt")).unlink()
        self.assertIsNone(self._detect(repo, source, "missing"))
        self.assertEqual((repo / "catalog/items_polished.jsonl").read_bytes(), before)

    def test_shared_update_two_deltas_and_repeat_restore(self):
        repo, source, base = self._baseline()
        untouched = (repo / "catalog" / f"asr_{GROUP_BILI}.csv").read_bytes()
        shared = next((source / "output/asr-polish" / GROUP_BILI).glob("*2.txt"))
        shared.write_text("修订后的共享正文。\n", encoding="utf-8")
        detected = self._detect(repo, source, "d1-input")
        self.assertEqual(len(detected["items"]), 2)
        self.assertTrue(all(i["operation"] == "update" for i in detected["items"]))
        package = self._package(detected, DELTA_TAG, "delta1")
        markdown_assets = [a for a in package["manifest"]["assets"] if a["kind"] == "markdown"]
        self.assertEqual(sum(a["files"] for a in markdown_assets), 1)
        delta.update_repo_metadata(repo, None, None, package)
        first_stats = (repo / "catalog/stats.json").read_bytes()
        delta.update_repo_metadata(repo, None, None, package)
        self.assertEqual((repo / "catalog/stats.json").read_bytes(), first_stats)
        self.assertIsNone(self._detect(repo, source, "d1-noop"))
        with closing(sqlite3.connect(source / ".data/state.db")) as conn:
            conn.execute("UPDATE documents SET status='completed' WHERE id=2")
            conn.commit()
        second = self._detect(repo, source, "d2-input")
        self.assertEqual(second["dependency"]["parent_tag"], DELTA_TAG)
        self.assertEqual(second["dependency"]["sequence"], 2)
        package2 = self._package(second, DELTA_TAG + "-r2", "delta2")
        delta.update_repo_metadata(repo, None, None, package2)
        stats = json.loads((repo / "catalog/stats.json").read_text(encoding="utf-8"))
        self.assertEqual(stats["modules"]["polished"]["total_db_records"], 4)
        self.assertEqual(stats["modules"]["polished"]["total_md_files"], 3)
        self.assertEqual((repo / "catalog" / f"asr_{GROUP_BILI}.csv").read_bytes(), untouched)
        dest = self.root / "chain-restored"
        self._restore(base, dest)
        self._restore(package["out_dir"], dest)
        self._restore(package2["out_dir"], dest)
        self._restore(package2["out_dir"], dest)
        self.assertIn("修订后的共享正文", next((dest / "data/polished" / GROUP_BILI).glob("*2.md")).read_text(encoding="utf-8"))
        with closing(sqlite3.connect(dest / "data/db/polished.db")) as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM polished_documents").fetchone()[0], 4)
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM polished_documents WHERE status='completed'").fetchone()[0], 4)

    def test_new_output_and_document_are_detected(self):
        repo, source, _ = self._baseline()
        path = source / "output/asr-polish" / GROUP_YT / "new.txt"
        with closing(sqlite3.connect(source / ".data/state.db")) as conn:
            conn.execute("INSERT INTO documents(source_group,file_name,rel_path,video_id,publish_date,title,size_bytes,char_count,line_count,sha256,status,flow_id,job_id,output_path,imported_at,updated_at) SELECT source_group,'new.txt','source/new.txt','new-id','2026-11-29','new title',size_bytes,char_count,line_count,sha256,status,flow_id,job_id,?,imported_at,updated_at FROM documents WHERE id=3", (path.relative_to(source).as_posix(),))
            conn.commit()
        self.assertIsNone(self._detect(repo, source, "not-ready"))
        path.write_text("new body", encoding="utf-8")
        detected = self._detect(repo, source, "ready")
        self.assertEqual([i["row"]["video_id"] for i in detected["items"]], ["new-id"])
        self.assertEqual(detected["items"][0]["operation"], "add")

    def test_polished_bootstrap_requires_full_matching_restore(self):
        repo, source, base = self._baseline()
        dest = self.root / "bootstrap-restored"
        self._restore(base, dest)
        target = repo / "catalog/items_polished.jsonl"
        expected = delta.load_item_index(target)
        target.unlink()
        delta.bootstrap_indexes(dest, repo, {"polished"})
        actual = delta.load_item_index(target)
        self.assertEqual(set(actual), set(expected))
        self.assertTrue(all(not delta.record_changed(r, expected[k]) for k, r in actual.items()))
        target.unlink()
        next((dest / "data/polished" / GROUP_BILI).glob("*.md")).write_text("tampered", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "differs"):
            delta.bootstrap_indexes(dest, repo, {"polished"})
        self.assertFalse(target.exists())
        state_path = dest / ".weimingzi-restore.json"
        state = json.loads(state_path.read_text(encoding="utf-8"))
        for release in state["releases"].values():
            release["scopes"][0]["preset"] = "light"
        common.atomic_write_json(state_path, state)
        with self.assertRaisesRegex(ValueError, "full preset"):
            delta.bootstrap_indexes(dest, repo, {"polished"})

    def test_polished_cli_dry_run_and_package(self):
        repo, source, _ = self._baseline()
        path = next((source / "output/asr-polish" / GROUP_YT).glob("*.txt"))
        path.write_text("changed body", encoding="utf-8")
        args = ["package_delta", "--modules", "polished", "--polish-root", str(source), "--repo-root", str(repo)]
        before = (repo / "catalog/items_polished.jsonl").read_bytes()
        with mock.patch.object(sys, "argv", args + ["--dry-run"]):
            self.assertEqual(delta.main(), 0)
        self.assertFalse((repo / "release_dist").exists())
        self.assertEqual((repo / "catalog/items_polished.jsonl").read_bytes(), before)
        with mock.patch.object(sys, "argv", args), mock.patch.object(delta, "smoke_verify_release", wraps=delta.smoke_verify_release) as smoke:
            self.assertEqual(delta.main(), 0)
        self.assertEqual(smoke.call_count, 1)
        self.assertEqual(len(list((repo / "release_dist/.staging").glob("*/*/MANIFEST.json"))), 1)
        self.assertEqual((repo / "catalog/items_polished.jsonl").read_bytes(), before)


    def test_polished_publication_resumes_without_duplicate_metadata(self):
        # All remote interruption points are covered once by test_publish_recovery.
        # Here a real polished package checks its stream-specific metadata callback.
        import publish_state
        from test_publish_recovery import FakeBackend
        repo, source, _ = self._baseline()
        old_index = (repo / "catalog/items_polished.jsonl").read_bytes()
        before_other = (repo / "catalog" / f"asr_{GROUP_YT}.csv").read_bytes()
        next((source / "output/asr-polish" / GROUP_YT).glob("*.txt")).write_text("publish revision", encoding="utf-8")
        package = self._package(self._detect(repo, source, "publish-input"), DELTA_TAG, "publish-out")
        class PolishedBackend(FakeBackend):
            def make_public(backend, pkg):
                self.assertEqual((repo / "catalog/items_polished.jsonl").read_bytes(), old_index)
                backend.releases[pkg["tag"]]["draft"] = False
                backend.trip("public")
        backend = PolishedBackend(repo)
        backend.fault = "public"
        with self.assertRaisesRegex(RuntimeError, "injected interruption"):
            publish_state.publish_packages([package], repo, "fixture/archive",
                lambda shadow: delta.update_repo_metadata(shadow, None, None, package),
                backend=backend, keep_dist=True)
        self.assertEqual((repo / "catalog/items_polished.jsonl").read_bytes(), old_index)
        self.assertTrue(publish_state.recover_pending(repo, "fixture/archive", backend=backend, keep_dist=True))
        self.assertFalse(publish_state.recover_pending(repo, "fixture/archive", backend=backend, keep_dist=True))
        self.assertEqual(backend.created_commits, 1)
        stats = json.loads((repo / "catalog/stats.json").read_text(encoding="utf-8"))
        self.assertEqual(stats["delta_tags"]["polished"], [DELTA_TAG])
        self.assertEqual(stats["modules"]["polished"]["total_db_records"], 4)
        self.assertEqual(stats["modules"]["polished"]["total_md_files"], 3)
        self.assertEqual((repo / "catalog" / f"asr_{GROUP_YT}.csv").read_bytes(), before_other)

    def test_all_detects_three_streams_and_missing_polish_source_is_optional(self):
        repo, source, _ = self._baseline()
        args = ["package_delta", "--module", "all", "--repo-root", str(repo),
                "--polish-root", str(source), "--dry-run"]
        with mock.patch.object(sys, "argv", args), mock.patch.object(delta, "detect_asr_delta", return_value=None) as asr, mock.patch.object(delta, "detect_archive_delta", return_value=None) as archive, mock.patch.object(delta, "detect_polished_delta", wraps=delta.detect_polished_delta) as pol:
            self.assertEqual(delta.main(), 0)
        self.assertEqual((asr.call_count, archive.call_count, pol.call_count), (1, 1, 1))
        delta.write_item_index(repo / "catalog/items_asr.jsonl", [])
        delta.write_item_index(repo / "catalog/items_archive.jsonl", [])
        (repo / "catalog/items_polished.jsonl").unlink()
        args = ["package_delta", "--module", "all", "--repo-root", str(repo),
                "--polish-root", str(self.root / "absent")]
        with mock.patch.object(sys, "argv", args):
            self.assertEqual(delta.main(), 0)
        self.assertFalse((repo / "catalog/items_polished.jsonl").exists())

    def test_uninitialized_polished_source_requires_explicit_replay(self):
        repo, source, _ = self._baseline()
        (repo / "catalog/items_polished.jsonl").unlink()
        args = ["package_delta", "--modules", "polished", "--repo-root", str(repo), "--polish-root", str(source)]
        with mock.patch.object(sys, "argv", args), self.assertRaisesRegex(ValueError, "Initialize fingerprints"):
            delta.main()

    def test_public_row_changes_preserve_v1_fingerprint_and_trigger_delta(self):
        repo, source, _ = self._baseline()
        old = delta.load_item_index(repo / "catalog/items_polished.jsonl")
        key = f"{GROUP_YT}:polished:AfkwAfkiHDk"
        with closing(sqlite3.connect(source / ".data/state.db")) as conn:
            conn.execute("UPDATE audits SET high_count=5 WHERE job_id='job3'")
            conn.commit()
        detected = self._detect(repo, source, "audit-only")
        self.assertEqual(len(detected["items"]), 1)
        record = detected["items"][0]["entity_record"]
        self.assertEqual(record["content_sha256"], old[key]["content_sha256"])
        self.assertEqual(record["fingerprint_version"], 1)
        package = self._package(detected, DELTA_TAG, "audit-package")
        delta.update_repo_metadata(repo, None, None, package)
        self.assertIsNone(self._detect(repo, source, "audit-noop"))
        with closing(sqlite3.connect(source / ".data/state.db")) as conn:
            conn.execute("UPDATE jobs SET model_id='updated-model' WHERE id='job3'")
            conn.commit()
        detected = self._detect(repo, source, "model-only")
        self.assertEqual(len(detected["items"]), 1)
        self.assertEqual(detected["items"][0]["row"]["model_id"], "updated-model")

    def test_source_path_update_is_published_and_restored(self):
        repo, source, base = self._baseline()
        index_path = repo / "catalog/items_polished.jsonl"
        old = delta.load_item_index(index_path)
        key = f"{GROUP_YT}:polished:AfkwAfkiHDk"
        catalog = repo / "catalog" / f"asr_{GROUP_YT}.csv"
        with catalog.open(encoding="utf-8", newline="") as handle:
            reader = csv.DictReader(handle)
            fieldnames, rows = reader.fieldnames, list(reader)
        path = Path(rows[0]["txt_rel_path"])
        corrected = (path.parent / "corrected" / path.name).as_posix()
        rows[0]["txt_rel_path"] = corrected
        with catalog.open("w", encoding="utf-8", newline="") as handle:
            writer = csv.DictWriter(handle, fieldnames=fieldnames)
            writer.writeheader()
            writer.writerows(rows)
        detected = self._detect(repo, source, "path-input")
        self.assertIsNotNone(detected)
        self.assertEqual(len(detected["items"]), 1)
        record = detected["items"][0]["entity_record"]
        self.assertEqual(record["content_sha256"], old[key]["content_sha256"])
        self.assertEqual(record["files"], old[key]["files"])
        package = self._package(detected, DELTA_TAG, "path-delta")
        delta.smoke_verify_release(package["out_dir"], repo)
        delta.update_repo_metadata(repo, None, None, package)
        self.assertIsNone(self._detect(repo, source, "path-noop"))
        with (repo / "catalog" / f"polished_{GROUP_YT}.csv").open(encoding="utf-8", newline="") as handle:
            self.assertEqual(next(csv.DictReader(handle))["source_txt_rel_path"], corrected)
        dest = self.root / "path-restored"
        self._restore(base, dest)
        self._restore(package["out_dir"], dest)
        with closing(sqlite3.connect(dest / "data/db/polished.db")) as conn:
            self.assertEqual(conn.execute(
                "SELECT source_txt_path FROM polished_documents WHERE source_group=?",
                (GROUP_YT,)).fetchone()[0], corrected)

    def test_bootstrap_preserves_per_entity_release_tags(self):
        repo, source, base = self._baseline()
        next((source / "output/asr-polish" / GROUP_YT).glob("*.txt")).write_text("updated body", encoding="utf-8")
        package = self._package(self._detect(repo, source, "tag-input"), DELTA_TAG, "tag-delta")
        delta.update_repo_metadata(repo, None, None, package)
        target = repo / "catalog/items_polished.jsonl"
        expected = delta.load_item_index(target)
        self.assertEqual({r["last_release_tag"] for r in expected.values()}, {BASE_TAG, DELTA_TAG})
        dest = self.root / "tag-restored"
        self._restore(base, dest)
        self._restore(package["out_dir"], dest)
        target.unlink()
        delta.bootstrap_indexes(dest, repo, {"polished"})
        self.assertEqual(delta.load_item_index(target), expected)

    def test_bootstrap_checks_public_paths_but_ignores_timestamp_noise(self):
        repo, source, base = self._baseline()
        dest = self.root / "path-bootstrap"
        self._restore(base, dest)
        target = repo / "catalog/items_polished.jsonl"
        expected = delta.load_item_index(target)
        db = dest / "data/db/polished.db"
        with closing(sqlite3.connect(db)) as conn:
            conn.execute("UPDATE polished_documents SET updated_at='2099-01-01T00:00:00Z'")
            conn.commit()
        target.unlink()
        delta.bootstrap_indexes(dest, repo, {"polished"})
        self.assertEqual(set(delta.load_item_index(target)), set(expected))
        before = target.read_bytes()
        with closing(sqlite3.connect(db)) as conn:
            conn.execute("UPDATE polished_documents SET source_txt_path='data/transcripts/changed.txt'")
            conn.commit()
        with self.assertRaisesRegex(ValueError, "differs"):
            delta.bootstrap_indexes(dest, repo, {"polished"})
        self.assertEqual(target.read_bytes(), before)

    def test_exported_json_private_fields_never_reenter_public_records(self):
        repo, source, _ = self._baseline()
        with closing(sqlite3.connect(source / ".data/state.db")) as conn:
            conn.execute("UPDATE jobs SET model_id=? WHERE id='job3'",
                         (json.dumps({"model": "changed", "cookie": "PRIVATE_MARKER"}),))
            conn.commit()
        detected = self._detect(repo, source, "sanitized-input")
        self.assertEqual(len(detected["items"]), 1)
        self.assertNotIn("PRIVATE_MARKER", json.dumps(detected["items"][0]["entity_record"]))
        package = self._package(detected, DELTA_TAG, "sanitized-package")
        delta.update_repo_metadata(repo, None, None, package)
        for path in (package["out_dir"] / "CHANGES.jsonl", repo / "catalog/items_polished.jsonl", repo / "catalog" / f"polished_{GROUP_YT}.csv"):
            self.assertNotIn("PRIVATE_MARKER", path.read_text(encoding="utf-8"))
        self.assertIsNone(self._detect(repo, source, "sanitized-noop"))

    def test_bootstrap_rejects_wrong_sqlite_schema_and_creator(self):
        repo, source, base = self._baseline()
        dest = self.root / "invalid-bootstrap"
        self._restore(base, dest)
        target = repo / "catalog/items_polished.jsonl"
        before = target.read_bytes()
        db = dest / "data/db/polished.db"
        with closing(sqlite3.connect(db)) as conn:
            conn.execute("UPDATE polished_documents SET source_group='other_creator'")
            conn.commit()
        with self.assertRaisesRegex(ValueError, "Unexpected creator"):
            delta.bootstrap_indexes(dest, repo, {"polished"})
        self.assertEqual(target.read_bytes(), before)
        db.write_bytes(b"")
        with self.assertRaisesRegex(ValueError, "Unsupported database schema"):
            delta.bootstrap_indexes(dest, repo, {"polished"})
        self.assertEqual(target.read_bytes(), before)


    def test_legacy_polished_index_enriches_only_from_verified_restore(self):
        repo, source, base = self._baseline()
        target = repo / "catalog/items_polished.jsonl"
        legacy = delta.load_item_index(target)
        for record in legacy.values():
            record.pop("polished_row")
        delta.write_item_index(target, legacy)
        with self.assertRaisesRegex(ValueError, "bootstrap-from"):
            self._detect(repo, source, "legacy-live")
        dest = self.root / "legacy-restored"
        self._restore(base, dest)
        delta.bootstrap_indexes(dest, repo, {"polished"})
        enriched = delta.load_item_index(target)
        for key, record in enriched.items():
            self.assertIn("polished_row", record)
            self.assertEqual({k: v for k, v in record.items() if k != "polished_row"}, legacy[key])
        self.assertIsNone(self._detect(repo, source, "legacy-migrated"))
        before = target.read_bytes()
        with closing(sqlite3.connect(dest / "data/db/polished.db")) as conn:
            conn.execute("UPDATE polished_documents SET audit_high=99")
            conn.commit()
        with self.assertRaisesRegex(ValueError, "differs"):
            delta.bootstrap_indexes(dest, repo, {"polished"})
        self.assertEqual(target.read_bytes(), before)


if __name__ == "__main__":
    unittest.main()
