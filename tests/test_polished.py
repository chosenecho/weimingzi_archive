"""Offline tests for the polished Markdown + polished.db release stream."""
import csv
import json
import sqlite3
import sys
import tempfile
import unittest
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
        arc_cnt, file_cnt = restore.restore_single_release(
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
        self.assertEqual(arc_cnt, 3)
        self.assertEqual(file_cnt, 4)  # 3 md + 1 db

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

    def test_polished_delta_sqlite_merge(self):
        dest = self.root / "merge_dest"
        base_db = dest / "data/db/polished.db"
        delta_db = dest / "data/db/deltas/polished_delta.db"
        base_row = {
            "source_group": GROUP_BILI,
            "video_id": "BV1",
            "upload_date": "2020-01-01",
            "title": "旧标题",
            "source_url": "https://www.bilibili.com/video/BV1",
            "duration_sec": 100.0,
            "source_txt_path": f"data/transcripts/{GROUP_BILI}/2020-01-01 - test [BV1].txt",
            "polished_md_path": f"data/polished/{GROUP_BILI}/2020-01-01 - test [BV1].md",
            "flow_id": "asr-polish",
            "status": "completed",
            "model_id": "auto/deepseek-v4.1-flash",
            "input_chars": 100,
            "output_chars": 95,
            "output_bytes": 280,
            "output_sha256": "a" * 64,
            "total_chunks": 1,
            "completed_chunks": 1,
            "audit_status": "completed",
            "audit_findings": 0,
            "audit_high": 0,
            "audit_medium": 0,
            "audit_low": 0,
            "revision_status": "completed",
            "revision_applied": 0,
            "revision_skipped": 0,
            "revision_failed": 0,
            "updated_at": "2026-11-29T00:00:00Z",
        }
        policy.export_polished_db([base_row], base_db, [GROUP_BILI])
        updated_row = dict(base_row, title="新标题", output_chars=98, revision_applied=2)
        policy.export_polished_db([updated_row], delta_db, [GROUP_BILI])
        msg = restore.merge_delta_sqlite_db(
            "data/db/deltas/polished_delta.db", dest, "polished"
        )
        self.assertIn("polished.db", msg)
        with closing(sqlite3.connect(base_db)) as conn:
            row = conn.execute(
                "SELECT title, output_chars, revision_applied FROM polished_documents WHERE video_id='BV1'"
            ).fetchone()
            self.assertEqual(row, ("新标题", 98, 2))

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


if __name__ == "__main__":
    unittest.main()
