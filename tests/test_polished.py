"""Core tests for polished Markdown packaging, delta detection, and restore roundtrip."""
from __future__ import annotations

import csv
import sqlite3
import sys
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "scripts"))

import archive_common as common
import package_polished as pkg_pol
import polished_delta as pol_delta
import release_metadata as meta_mod
import restore as restore_mod


def _seed_polish_workspace(polish_root: Path, docs: list[dict]) -> None:
    (polish_root / ".data" / "output").mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(polish_root / ".data" / "state.db")) as con:
        con.executescript("""
            CREATE TABLE IF NOT EXISTS documents (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                source_group TEXT, file_name TEXT, video_id TEXT,
                publish_date TEXT, title TEXT, char_count INTEGER,
                status TEXT, flow_id TEXT, output_path TEXT,
                job_id INTEGER, updated_at TEXT
            );
            CREATE TABLE IF NOT EXISTS jobs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                model_id TEXT, total_chunks INTEGER, completed_chunks INTEGER
            );
            CREATE TABLE IF NOT EXISTS audits (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                job_id INTEGER, status TEXT, finding_count INTEGER,
                high_count INTEGER, medium_count INTEGER, low_count INTEGER
            );
            CREATE TABLE IF NOT EXISTS revisions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                job_id INTEGER, status TEXT, applied_count INTEGER,
                skipped_count INTEGER, failed_count INTEGER
            );
            DELETE FROM documents; DELETE FROM jobs; DELETE FROM audits; DELETE FROM revisions;
        """)
        for idx, doc in enumerate(docs, 1):
            out_path = polish_root / ".data" / "output" / doc["group"] / f"{Path(doc['file_name']).stem}.md"
            out_path.parent.mkdir(parents=True, exist_ok=True)
            out_path.write_text(doc["body"], encoding="utf-8")
            con.execute("INSERT INTO jobs (id, model_id, total_chunks, completed_chunks) VALUES (?, ?, 2, 2)", (idx, "qwen3-max"))
            con.execute("INSERT INTO audits (job_id, status, finding_count, high_count, medium_count, low_count) VALUES (?, 'passed', 0, 0, 0, 0)", (idx,))
            con.execute("INSERT INTO revisions (job_id, status, applied_count, skipped_count, failed_count) VALUES (?, 'done', 1, 0, 0)", (idx,))
            con.execute(
                """INSERT INTO documents
                   (source_group, file_name, video_id, publish_date, title, char_count, status, flow_id, output_path, job_id, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, 'completed', 'asr-polish', ?, ?, '2026-01-05T00:00:00Z')""",
                (doc["group"], doc["file_name"], doc["video_id"], doc["date"], doc["title"], len(doc["body"]), str(out_path), idx),
            )
        con.commit()


def _seed_repo(repo_root: Path) -> None:
    (repo_root / "catalog").mkdir(parents=True, exist_ok=True)
    with (repo_root / "catalog" / "asr_bili_23191782.csv").open("w", encoding="utf-8", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=["video_id", "upload_date", "title", "duration_sec", "source_url", "txt_rel_path"])
        writer.writeheader()
        writer.writerow({
            "video_id": "BV1pol",
            "upload_date": "2026-01-05",
            "title": "黑格尔辩证法精讲",
            "duration_sec": "600",
            "source_url": "https://www.bilibili.com/video/BV1pol",
            "txt_rel_path": "data/transcripts/bili_23191782/2026-01-05 - 黑格尔辩证法精讲 [BV1pol].txt",
        })
    (repo_root / "README.md").write_text(
        f"# test\n{meta_mod.README_TABLE_START}\nold\n{meta_mod.README_TABLE_END}\n",
        encoding="utf-8",
    )


class PolishedTests(unittest.TestCase):
    def test_polished_baseline_package_promote_restore_and_delta_roundtrip(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            repo_root = root / "repo"
            polish_root = root / "polish"
            _seed_repo(repo_root)
            _seed_polish_workspace(polish_root, [{
                "group": "bili_23191782",
                "file_name": "2026-01-05 - 黑格尔辩证法精讲 [BV1pol].txt",
                "video_id": "BV1pol",
                "date": "2026-01-05",
                "title": "黑格尔辩证法精讲",
                "body": "第一版润色正文。",
            }])

            base_tag = "polished-base-2026.01.05-2026.01.05"
            base_out = root / "dist" / base_tag
            manifest, _ = pkg_pol.package_polished(
                tag=base_tag, polish_root=polish_root, out_dir=base_out,
                groups=["bili_23191782"], update_repo_metadata=True, repo_root=repo_root,
            )
            meta_mod.promote_baseline_metadata(base_out, repo_root, "polished", manifest)

            dest = root / "restored"
            res = restore_mod.restore_single_release(
                repo="o/r", tag=base_tag, work_dir=base_out, dest_dir=dest,
                preset="full", groups=None, modules=None, tiers=None,
                online=False, skip_verify=False, list_only=False,
            )
            self.assertEqual(res.status, "applied")
            md_path = dest / "data/polished/bili_23191782/2026-01-05 - 黑格尔辩证法精讲 [BV1pol].md"
            self.assertEqual(md_path.read_text(encoding="utf-8"), "# 黑格尔辩证法精讲\n\n第一版润色正文。\n")

            # Unchanged upstream -> no delta
            self.assertIsNone(pol_delta.detect_polished_delta(polish_root, repo_root, root / "tmp1"))

            # Revise polished body -> delta detected, packaged, and merged on restore
            _seed_polish_workspace(polish_root, [{
                "group": "bili_23191782",
                "file_name": "2026-01-05 - 黑格尔辩证法精讲 [BV1pol].txt",
                "video_id": "BV1pol",
                "date": "2026-01-05",
                "title": "黑格尔辩证法精讲",
                "body": "第二版修订正文。",
            }])
            delta = pol_delta.detect_polished_delta(polish_root, repo_root, root / "tmp2")
            self.assertIsNotNone(delta)
            self.assertEqual(len(delta["items"]), 1)

            delta_tag = "polished-delta-2026.01.05-2026.01.06"
            delta_out = root / "dist" / delta_tag
            pol_delta.package_polished_delta(
                delta, tag=delta_tag, base_tag=base_tag, repo="o/r", out_dir=delta_out,
            )
            res2 = restore_mod.restore_single_release(
                repo="o/r", tag=delta_tag, work_dir=delta_out, dest_dir=dest,
                preset="full", groups=None, modules=None, tiers=None,
                online=False, skip_verify=False, list_only=False,
            )
            self.assertEqual(res2.status, "applied")
            self.assertEqual(md_path.read_text(encoding="utf-8"), "# 黑格尔辩证法精讲\n\n第二版修订正文。\n")
            with closing(sqlite3.connect(dest / "data/db/polished.db")) as con:
                row = con.execute("SELECT output_sha256 FROM polished_documents WHERE video_id='BV1pol'").fetchone()
            self.assertEqual(row[0], common.sha256_file(md_path))


if __name__ == "__main__":
    unittest.main()
