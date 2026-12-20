"""Core tests for video-centric polished Markdown packaging, delta detection, and restore roundtrip."""
# ruff: noqa: E402
from __future__ import annotations

import csv
import hashlib
import sqlite3
import sys
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "scripts"))

import archive_common as common
import entity_index
import export_policy as policy
import package_delta
import package_polished as pkg_pol
import polished_delta as pol_delta
import polished_export
import release_metadata as meta_mod
import restore as restore_mod


def _seed_polish_workspace(polish_root: Path, videos: list[dict]) -> None:
    (polish_root / ".data").mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(polish_root / ".data" / "state.db")) as con:
        con.executescript("""
            CREATE TABLE IF NOT EXISTS videos (
                source_group TEXT NOT NULL,
                video_id TEXT NOT NULL,
                publish_date TEXT,
                title TEXT NOT NULL,
                part_count INTEGER NOT NULL DEFAULT 1,
                status TEXT NOT NULL DEFAULT 'pending',
                model_id TEXT,
                input_chars INTEGER NOT NULL DEFAULT 0,
                output_chars INTEGER NOT NULL DEFAULT 0,
                output_path TEXT,
                output_sha256 TEXT,
                updated_at TEXT NOT NULL,
                PRIMARY KEY (source_group, video_id)
            );
            CREATE TABLE IF NOT EXISTS video_parts (
                source_group TEXT NOT NULL,
                video_id TEXT NOT NULL,
                part_index INTEGER NOT NULL,
                source_video_id TEXT NOT NULL,
                part_title TEXT NOT NULL DEFAULT '',
                source_file TEXT NOT NULL,
                source_sha256 TEXT,
                input_chars INTEGER NOT NULL DEFAULT 0,
                status TEXT NOT NULL DEFAULT 'pending',
                model_id TEXT,
                chunk_size INTEGER NOT NULL DEFAULT 2200,
                total_chunks INTEGER NOT NULL DEFAULT 0,
                completed_chunks INTEGER NOT NULL DEFAULT 0,
                attempts INTEGER NOT NULL DEFAULT 0,
                output_chars INTEGER NOT NULL DEFAULT 0,
                output_sha256 TEXT,
                error TEXT,
                updated_at TEXT NOT NULL,
                PRIMARY KEY (source_group, video_id, part_index)
            );
            DELETE FROM videos;
            DELETE FROM video_parts;
        """)
        for video in videos:
            rel_path = f"output/{video['group']}/{video['file_name']}"
            out_path = polish_root / rel_path
            out_path.parent.mkdir(parents=True, exist_ok=True)
            content = video["markdown"]
            with out_path.open("w", encoding="utf-8", newline="\n") as fh:
                fh.write(content)
            sha = hashlib.sha256(out_path.read_bytes()).hexdigest()
            part_count = int(video.get("part_count", 1))
            con.execute(
                """INSERT INTO videos
                   (source_group, video_id, publish_date, title, part_count, status, model_id,
                    input_chars, output_chars, output_path, output_sha256, updated_at)
                   VALUES (?, ?, ?, ?, ?, 'completed', ?, ?, ?, ?, ?, '2026-01-05T00:00:00Z')""",
                (
                    video["group"],
                    video["video_id"],
                    video["date"],
                    video["title"],
                    part_count,
                    video.get("model_id", "auto/deepseek-v4.1-flash"),
                    len(content),
                    len(content.strip()),
                    rel_path,
                    sha,
                ),
            )
            for idx in range(1, part_count + 1):
                src_vid = video["video_id"] if part_count == 1 else f"{video['video_id']}_p{idx}"
                con.execute(
                    """INSERT INTO video_parts
                       (source_group, video_id, part_index, source_video_id, part_title, source_file,
                        input_chars, status, model_id, total_chunks, completed_chunks, attempts,
                        output_chars, output_sha256, updated_at)
                       VALUES (?, ?, ?, ?, ?, ?, ?, 'completed', ?, 1, 1, 1, ?, ?, '2026-01-05T00:00:00Z')""",
                    (
                        video["group"],
                        video["video_id"],
                        idx,
                        src_vid,
                        f"分P{idx}" if part_count > 1 else "",
                        f"{src_vid}.txt",
                        100,
                        video.get("model_id", "auto/deepseek-v4.1-flash"),
                        100,
                        sha,
                    ),
                )
        con.commit()


def _seed_repo(repo_root: Path) -> None:
    (repo_root / "catalog").mkdir(parents=True, exist_ok=True)
    with (repo_root / "catalog" / "videos_bili_23191782.csv").open("w", encoding="utf-8", newline="") as fh:
        writer = csv.DictWriter(
            fh,
            fieldnames=["video_id", "upload_date", "title", "duration_sec", "source_url"],
            lineterminator="\n",
        )
        writer.writeheader()
        writer.writerow({
            "video_id": "BV1pol",
            "upload_date": "2026-01-05",
            "title": "黑格尔辩证法精讲",
            "duration_sec": "600",
            "source_url": "https://www.bilibili.com/video/BV1pol",
        })
        writer.writerow({
            "video_id": "BV1multi",
            "upload_date": "2026-01-06",
            "title": "哲学导论合集",
            "duration_sec": "1800.5",
            "source_url": "https://www.bilibili.com/video/BV1multi",
        })
    (repo_root / "README.md").write_text(
        f"# test\n{meta_mod.README_TABLE_START}\nold\n{meta_mod.README_TABLE_END}\n",
        encoding="utf-8",
    )


class PolishedTests(unittest.TestCase):
    def test_dotted_outputs_replace_only_transcript_extension(self):
        # The same source files are visible to the historic document reader and today's video reader.
        for group in common.ALLOWED_GROUPS:
            for stem in ("a.b", "2021.01.22 - 标题.第1讲 [BV19h411Y7bv_p1]"):
                with self.subTest(group=group, stem=stem), tempfile.TemporaryDirectory() as td:
                    root = Path(td)
                    expected = {}
                    videos = []
                    for i, extension in enumerate((".TXT", ".srt", ".vtt")):
                        name = stem + extension
                        arc = f"data/polished/{group}/{stem}{'' if i == 0 else extension}.md"
                        expected[arc] = f"body-{i}"
                        videos.append(dict(group=group, file_name=name, video_id=f"BV{i}", date="2021-01-22",
                                           title=stem, markdown=expected[arc]))
                    _seed_polish_workspace(root, videos)
                    with closing(sqlite3.connect(root / ".data/state.db")) as db:
                        db.executescript("""
                            CREATE VIEW documents AS SELECT rowid AS id, source_group, video_id, publish_date,
                              title, input_chars AS char_count, status, output_path, updated_at, NULL AS flow_id,
                              NULL AS job_id, substr(output_path, length(source_group) + 9) AS file_name FROM videos;
                            CREATE TABLE jobs(id,model_id,total_chunks,completed_chunks);
                            CREATE TABLE audits(id,job_id,status,finding_count,high_count,medium_count,low_count);
                            CREATE TABLE revisions(id,job_id,status,applied_count,skipped_count,failed_count);
                        """)
                    rows, files, entries, _ = polished_export.prepare_polished(root, root, [group], root / "out")
                    self.assertEqual(set(files), set(expected))
                    self.assertCountEqual((arc for _, arc in entries[group]), expected)
                    self.assertCountEqual((r["polished_md_path"] for r in rows), expected)
                    for row in rows:
                        arc = row["polished_md_path"]
                        self.assertEqual(files[arc].read_text("utf8").strip().splitlines()[-1], expected[arc])
                        self.assertEqual(row["output_sha256"], common.sha256_file(files[arc]))


    def test_polished_baseline_package_promote_restore_and_delta_roundtrip(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            repo_root = root / "repo"
            polish_root = root / "polish"
            _seed_repo(repo_root)
            single_v1 = "# 黑格尔辩证法精讲\n\n第一版润色正文。\n"
            multi_v1 = "# 哲学导论合集\n\n## P01 导言\n\n第一讲正文。\n\n## P02 概念\n\n第二讲正文。\n"
            _seed_polish_workspace(polish_root, [
                {
                    "group": "bili_23191782",
                    "file_name": "2026-01-05 - 黑格尔辩证法精讲 [BV1pol].md",
                    "video_id": "BV1pol",
                    "date": "2026-01-05",
                    "title": "黑格尔辩证法精讲",
                    "part_count": 1,
                    "markdown": single_v1,
                },
                {
                    "group": "bili_23191782",
                    "file_name": "2026-01-06 - 哲学导论合集 [BV1multi].md",
                    "video_id": "BV1multi",
                    "date": "2026-01-06",
                    "title": "哲学导论合集",
                    "part_count": 2,
                    "markdown": multi_v1,
                },
            ])

            base_tag = "polished-base-2026.01.05-2026.01.06"
            base_out = root / "dist" / base_tag
            manifest, stats = pkg_pol.package_polished(
                tag=base_tag, polish_root=polish_root, out_dir=base_out,
                groups=["bili_23191782"], update_repo_metadata=True, repo_root=repo_root,
            )
            self.assertEqual(manifest["db_schema_version"], 2)
            self.assertEqual(stats["modules"]["polished"]["total_videos"], 2)
            self.assertEqual(stats["modules"]["polished"]["total_parts"], 3)
            self.assertEqual(stats["modules"]["polished"]["total_multi_part_videos"], 1)
            meta_mod.promote_baseline_metadata(base_out, repo_root, "polished", manifest)

            dest = root / "restored"
            res = restore_mod.restore_single_release(
                repo="o/r", tag=base_tag, work_dir=base_out, dest_dir=dest,
                preset="full", groups=None, modules=None, tiers=None,
                online=False, skip_verify=False, list_only=False,
            )
            self.assertEqual(res.status, "applied")
            md_path = dest / "data/polished/bili_23191782/2026-01-05 - 黑格尔辩证法精讲 [BV1pol].md"
            multi_path = dest / "data/polished/bili_23191782/2026-01-06 - 哲学导论合集 [BV1multi].md"
            self.assertEqual(md_path.read_text(encoding="utf-8"), single_v1)
            self.assertEqual(multi_path.read_text(encoding="utf-8"), multi_v1)

            with closing(sqlite3.connect(dest / "data/db/polished.db")) as con:
                cols = [r[1] for r in con.execute("PRAGMA table_info(polished_documents)")]
                self.assertEqual(cols, list(policy.POLISHED_COLUMNS))
                multi_row = con.execute(
                    "SELECT part_count, duration_sec FROM polished_documents WHERE video_id='BV1multi'"
                ).fetchone()
                self.assertEqual(multi_row, (2, 1800.5))

            # Unchanged upstream -> no delta
            self.assertIsNone(pol_delta.detect_polished_delta(polish_root, repo_root, root / "tmp1"))

            # Revise single-part video -> delta detected, packaged, and merged on restore
            single_v2 = "# 黑格尔辩证法精讲\n\n第二版修订正文。\n"
            _seed_polish_workspace(polish_root, [
                {
                    "group": "bili_23191782",
                    "file_name": "2026-01-05 - 黑格尔辩证法精讲 [BV1pol].md",
                    "video_id": "BV1pol",
                    "date": "2026-01-05",
                    "title": "黑格尔辩证法精讲",
                    "part_count": 1,
                    "markdown": single_v2,
                },
                {
                    "group": "bili_23191782",
                    "file_name": "2026-01-06 - 哲学导论合集 [BV1multi].md",
                    "video_id": "BV1multi",
                    "date": "2026-01-06",
                    "title": "哲学导论合集",
                    "part_count": 2,
                    "markdown": multi_v1,
                },
            ])
            delta = pol_delta.detect_polished_delta(polish_root, repo_root, root / "tmp2")
            self.assertIsNotNone(delta)
            self.assertEqual(len(delta["items"]), 1)

            delta_tag = "polished-delta-2026.01.05-2026.01.07"
            delta_out = root / "dist" / delta_tag
            delta_pkg = pol_delta.package_polished_delta(
                delta, tag=delta_tag, base_tag=base_tag, repo="o/r", out_dir=delta_out,
            )
            self.assertEqual(delta_pkg["manifest"]["db_schema_version"], 2)
            res2 = restore_mod.restore_single_release(
                repo="o/r", tag=delta_tag, work_dir=delta_out, dest_dir=dest,
                preset="full", groups=None, modules=None, tiers=None,
                online=False, skip_verify=False, list_only=False,
            )
            self.assertEqual(res2.status, "applied")
            self.assertEqual(md_path.read_text(encoding="utf-8"), single_v2)
            with closing(sqlite3.connect(dest / "data/db/polished.db")) as con:
                row = con.execute(
                    "SELECT output_sha256, part_count FROM polished_documents WHERE video_id='BV1pol'"
                ).fetchone()
            self.assertEqual(row, (common.sha256_file(md_path), 1))

            # Replaying promotion cannot count a release twice. Rebuilding from
            # the verified chain must assign each entity its own last release.
            meta_mod.update_repo_metadata(repo_root, None, delta_pkg)
            def catalog_snapshot():
                return {p.name: common.sha256_file(p) for p in (repo_root / "catalog").iterdir()
                        if p.is_file()}

            expected = catalog_snapshot()
            meta_mod.update_repo_metadata(repo_root, None, delta_pkg)
            self.assertEqual(catalog_snapshot(), expected)
            index = repo_root / "catalog/items_polished.jsonl"
            promoted = entity_index.load_item_index(index)
            index.unlink()
            package_delta.bootstrap_indexes(dest, repo_root, {"polished"})
            rebuilt = entity_index.load_item_index(index)
            self.assertEqual(set(rebuilt), set(promoted))
            for vid, release in (("BV1multi", base_tag), ("BV1pol", delta_tag)):
                key = f"bili_23191782:polished:{vid}"
                self.assertEqual(rebuilt[key]["last_release_tag"], release)
                self.assertEqual(promoted[key]["last_release_tag"], release)
                self.assertFalse(entity_index.record_changed(rebuilt[key], promoted[key]))
            self.assertIsNone(pol_delta.detect_polished_delta(polish_root, repo_root, root / "tmp3"))

            # Replace the on-disk control after the verified bytes have been read.
            for tag in (base_tag, delta_tag):
                changes = repo_root / "manifests" / tag / "CHANGES.jsonl"
                original = changes.read_bytes()
                read = Path.read_bytes
                index.unlink()

                def replace_after_read(path):
                    raw = read(path)
                    if path == changes:
                        changes.write_bytes(b"unverified replacement")
                    return raw

                def digest(path):
                    return hashlib.sha256(replace_after_read(path)).hexdigest()

                try:
                    with patch.object(Path, "read_bytes", replace_after_read), patch.dict(
                            package_delta.bootstrap_indexes.__globals__, sha256_file=digest):
                        package_delta.bootstrap_indexes(dest, repo_root, {"polished"})
                    self.assertNotEqual(changes.read_bytes(), original)
                    self.assertEqual(entity_index.load_item_index(index), rebuilt)
                finally:
                    changes.write_bytes(original)


if __name__ == "__main__":
    unittest.main()
