"""Core tests for entity fingerprinting, delta detection/packaging, metadata update, and direct publish."""
from __future__ import annotations

import json
import sqlite3
import sys
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "scripts"))

import archive_common as common
import entity_index as eidx
import package_delta as delta_mod
import publish_state as pub_mod
import release_metadata as meta_mod


class FakePublishBackend(pub_mod.PublishBackend):
    def __init__(self, root: Path, repo: str):
        super().__init__(root, repo)
        self.events: list[tuple[str, str]] = []
        self.releases: dict[str, dict] = {}

    def ensure_clean_main(self) -> None:
        self.events.append(("ensure_clean_main", "main"))

    def get_release(self, tag: str) -> dict | None:
        return self.releases.get(tag)

    def create_release(self, tag: str, title: str, notes_file: Path, files: list[Path], draft: bool) -> None:
        self.releases[tag] = {"isDraft": draft, "assets": [{"name": f.name} for f in files]}
        self.events.append(("create_release", tag))

    def upload_assets(self, tag: str, files: list[Path]) -> None:
        self.releases[tag]["assets"].extend({"name": f.name} for f in files)
        self.events.append(("upload_assets", tag))

    def publish_draft(self, tag: str) -> None:
        self.releases[tag]["isDraft"] = False
        self.events.append(("publish_draft", tag))

    def commit_and_push(self, message: str) -> None:
        self.events.append(("commit_and_push", message))


class DeltaAndPublishTests(unittest.TestCase):
    def test_content_digest_ignores_noise_and_detects_real_edits(self):
        base = {
            "id": 900,
            "title": "未明子讲逻辑学",
            "view_count": 100,
            "updated_at": "2026-01-01",
            "cookie": "SESSDATA=secret",
            "subtitle_relpath": "a.srt",
            "nested": '{"id": 1, "content": "正文", "like_count": 5}',
        }
        same_content = {
            **base,
            "id": 2,
            "view_count": 99999,
            "updated_at": "2026-12-01",
            "subtitle_relpath": "b.srt",
            "nested": '{"content": "正文", "id": 1, "like_count": 888}',
        }
        self.assertEqual(eidx.content_digest(base), eidx.content_digest(same_content))
        edited = {**base, "title": "未明子讲精神现象学"}
        self.assertNotEqual(eidx.content_digest(base), eidx.content_digest(edited))

    def test_asr_delta_detect_package_and_publish_flow(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            repo_root = root / "repo"
            (repo_root / "catalog").mkdir(parents=True)
            (repo_root / "manifests" / "asr-base-2026.01.01-2026.01.02").mkdir(parents=True)

            # Seed base manifest & release index & empty initialized item index
            base_tag = "asr-base-2026.01.01-2026.01.02"
            base_manifest = {
                "schema_version": 2, "db_schema_version": 1, "release_type": "base",
                "tag": base_tag, "modules": ["asr"], "groups": ["bili_23191782"],
                "assets": [], "total_archive_bytes": 0, "total_raw_bytes": 0,
                "changes": {"name": "CHANGES.jsonl", "sha256": "0" * 64},
            }
            base_mpath = repo_root / "manifests" / base_tag / "MANIFEST.json"
            base_mpath.write_text(json.dumps(base_manifest) + "\n", encoding="utf-8")
            common.atomic_write_json(repo_root / "catalog" / "releases.json", {
                "schema_version": 1,
                "streams": {"asr": {"base": {"tag": base_tag, "manifest_sha256": common.sha256_file(base_mpath)}, "deltas": []}},
            })
            common.atomic_write_json(repo_root / "catalog" / "stats.json", {
                "latest_tags": {"asr": base_tag},
                "delta_tags": {"asr": []},
                "modules": {
                    "asr": {
                        "latest_tag": base_tag,
                        "delta_tags": [],
                        "groups": {
                            "bili_23191782": {
                                "items": 0, "duration_sec": 0.0, "duration_hours": 0.0,
                                "txt_files": 0, "srt_files": 0, "json_files": 0,
                                "txt_bytes": 0, "srt_bytes": 0, "json_bytes": 0,
                            }
                        },
                    }
                },
            })
            (repo_root / "README.md").write_text(
                f"# test\n{meta_mod.README_TABLE_START}\nold\n{meta_mod.README_TABLE_END}\n",
                encoding="utf-8",
            )
            (repo_root / "catalog" / "asr_bili_23191782.csv").write_text(
                "video_id,upload_date,title,duration_sec,source_url,txt_rel_path,srt_rel_path,json_rel_path\n",
                encoding="utf-8",
            )
            eidx.write_item_index(repo_root / "catalog" / "items_asr.jsonl", [])

            # Build upstream ASR workspace with 1 completed transcript
            asr_root = root / "asr"
            tdir = asr_root / "data" / "transcripts" / "bili_23191782"
            tdir.mkdir(parents=True)
            txt = tdir / "2026-01-05 - 黑格尔导论 [BV1new].txt"
            srt = tdir / "2026-01-05 - 黑格尔导论 [BV1new].srt"
            txt.write_text("这是新的语音转录正文。\n", encoding="utf-8")
            srt.write_text("1\n00:00:00,000 --> 00:00:02,000\n这是新的语音转录正文。\n", encoding="utf-8")
            with closing(sqlite3.connect(asr_root / "data" / "pipeline.db")) as con:
                import export_policy as policy
                col_defs = ", ".join(f'"{c}" {t}' for c, t in policy.ASR_COLUMNS.items())
                con.execute(f"CREATE TABLE media_items ({col_defs})")
                con.execute(
                    """INSERT INTO media_items
                       (source_group, video_id, video_rel_path, video_path, title, duration_sec, asr_status, txt_path, srt_path, json_path)
                       VALUES (?,?,?,?,?,?,?,?,?,?)""",
                    ("bili_23191782", "BV1new", "2026-01-05 - 黑格尔导论 [BV1new].mp4", "data/videos/v.mp4",
                     "黑格尔导论", 120.5, "done", str(txt), str(srt), ""),
                )
                con.commit()

            # Detect + package delta
            snap = root / "snap"
            detected = delta_mod.detect_asr_delta(asr_root, repo_root, snap)
            self.assertIsNotNone(detected)
            self.assertEqual(len(detected["items"]), 1)

            delta_tag = "asr-delta-2026.01.05-2026.01.05"
            out_dir = root / "dist" / delta_tag
            pkg = delta_mod.package_asr_delta(
                detected, tag=delta_tag, base_tag=base_tag,
                repo="o/r", out_dir=out_dir, max_part_raw_mb=450, compresslevel=6,
            )
            self.assertTrue((out_dir / "MANIFEST.json").is_file())
            self.assertTrue((out_dir / "CHANGES.jsonl").is_file())
            self.assertTrue((out_dir / "SHA256SUMS.txt").is_file())

            # Publish via FakePublishBackend: uploads assets before updating repo metadata & pushing
            backend = FakePublishBackend(repo_root, "o/r")
            pub_mod.publish_packages(
                [pkg], repo_root, "o/r",
                lambda r: meta_mod.update_repo_metadata(r, pkg, None, None),
                keep_dist=False, backend=backend,
            )
            self.assertEqual(
                [e[0] for e in backend.events],
                ["ensure_clean_main", "create_release", "commit_and_push"],
            )
            self.assertFalse(out_dir.exists())
            idx_after = common.load_release_index(repo_root / "catalog" / "releases.json")
            self.assertEqual([d["tag"] for d in idx_after["streams"]["asr"]["deltas"]], [delta_tag])

            # Re-running detection against updated index is now a no-op
            self.assertIsNone(delta_mod.detect_asr_delta(asr_root, repo_root, root / "snap2"))

    def test_partial_upstream_preserves_unseen_historical_comments(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            repo_root = root / "repo"
            (repo_root / "catalog").mkdir(parents=True)
            (repo_root / "manifests" / "archive-base-2026.01.01-2026.01.02").mkdir(parents=True)
            base_tag = "archive-base-2026.01.01-2026.01.02"
            base_mpath = repo_root / "manifests" / base_tag / "MANIFEST.json"
            base_mpath.write_text(json.dumps({
                "schema_version": 2, "db_schema_version": 1, "release_type": "base",
                "tag": base_tag, "modules": ["archive"], "groups": ["bili_23191782"],
                "assets": [], "total_archive_bytes": 0, "total_raw_bytes": 0,
                "changes": {"name": "CHANGES.jsonl", "sha256": "0" * 64},
            }) + "\n", encoding="utf-8")
            common.atomic_write_json(repo_root / "catalog" / "releases.json", {
                "schema_version": 1,
                "streams": {"archive": {"base": {"tag": base_tag, "manifest_sha256": common.sha256_file(base_mpath)}, "deltas": []}},
            })
            # Previously published comment carrier on an older video BV1old
            eidx.write_item_index(repo_root / "catalog" / "items_archive.jsonl", [{
                "entity_key": "bili_23191782:comments:video:BV1old",
                "entity_type": "comments", "group": "bili_23191782",
                "carrier_kind": "video", "oid": "BV1old",
                "fingerprint_version": 1, "content_sha256": "1" * 64,
                "files": [], "file_sizes": {}, "comment_count": 3, "last_release_tag": base_tag,
            }])
            # Partial upstream DB does NOT contain BV1old at all
            biliyt_root = root / "biliyt"
            (biliyt_root / "state").mkdir(parents=True)
            with closing(sqlite3.connect(biliyt_root / "state" / "biliyt.db")) as con:
                for stmt in delta_mod.BILIYT_DDL:
                    con.execute(stmt)
                con.commit()

            # Unseen historical comment carrier must NOT be falsely emitted as an empty deletion
            self.assertIsNone(delta_mod.detect_archive_delta(biliyt_root, repo_root, root / "snap"))

    def test_archive_delta_date_range_uses_only_changed_entities_and_new_only_skips_existing(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            repo_root = root / "repo"
            base_tag = "archive-base-2017.12.14-2026.11.27"
            (repo_root / "catalog").mkdir(parents=True)
            (repo_root / "manifests" / base_tag).mkdir(parents=True)
            base_mpath = repo_root / "manifests" / base_tag / "MANIFEST.json"
            base_mpath.write_text(json.dumps({
                "schema_version": 2, "db_schema_version": 1, "release_type": "base",
                "tag": base_tag, "modules": ["archive"], "groups": ["bili_23191782"],
                "assets": [], "total_archive_bytes": 0, "total_raw_bytes": 0,
                "changes": {"name": "CHANGES.jsonl", "sha256": "0" * 64},
            }) + "\n", encoding="utf-8")
            common.atomic_write_json(repo_root / "catalog" / "releases.json", {
                "schema_version": 1,
                "streams": {"archive": {"base": {"tag": base_tag, "manifest_sha256": common.sha256_file(base_mpath)}, "deltas": []}},
            })

            biliyt_root = root / "biliyt"
            (biliyt_root / "state").mkdir(parents=True)
            art_dir = biliyt_root / "downloads" / "bilibili" / "bili_23191782" / "articles" / "2021-09-16 - old [cv13213160]"
            dyn_dir = biliyt_root / "downloads" / "bilibili" / "bili_23191782" / "dynamics" / "2026-11-30 - 9001"
            art_dir.mkdir(parents=True)
            dyn_dir.mkdir(parents=True)
            (art_dir / "article.md").write_text("old article\n", encoding="utf-8")
            (dyn_dir / "dynamic.md").write_text("new dynamic\n", encoding="utf-8")

            with closing(sqlite3.connect(biliyt_root / "state" / "biliyt.db")) as con:
                for stmt in delta_mod.BILIYT_DDL:
                    con.execute(stmt)
                con.execute(
                    "INSERT INTO articles(target_id, cv_id, title, published_at, folder_relpath, text_content, archived_at) VALUES (?,?,?,?,?,?,?)",
                    ("bili_23191782", "13213160", "old", "2021-09-16 10:00:00", "articles/2021-09-16 - old [cv13213160]", "old article", "2026-11-24T00:00:00+00:00"),
                )
                con.execute(
                    "INSERT INTO dynamics(target_id, dynamic_id, comment_oid, published_at, folder_relpath, text_content, archived_at) VALUES (?,?,?,?,?,?,?)",
                    ("bili_23191782", "9001", "9001", "2026-11-30 18:30:00", "dynamics/2026-11-30 - 9001", "new dynamic", "2026-11-30T11:00:00+00:00"),
                )
                con.execute(
                    "INSERT INTO comments(target_id, carrier_kind, oid, rtype, rpid, content, published_at, fetched_at) VALUES (?,?,?,?,?,?,?,?)",
                    ("bili_23191782", "dynamic", "9001", 17, "c1", "hi", "2026-11-30 19:00:00", "2026-11-30T11:00:00+00:00"),
                )
                con.commit()

            # Baseline index already contains the 2021-09-16 article (with a different cross-host fingerprint)
            eidx.write_item_index(repo_root / "catalog" / "items_archive.jsonl", [
                {
                    "entity_key": "bili_23191782:article:13213160",
                    "entity_type": "article", "group": "bili_23191782", "item_id": "13213160",
                    "comment_oid": "13213160", "fingerprint_version": 1,
                    "content_sha256": "a" * 64, "files": {}, "file_sizes": {}, "last_release_tag": base_tag,
                },
                {
                    "entity_key": "bili_23191782:comments:article:13213160",
                    "entity_type": "comments", "group": "bili_23191782", "item_id": "article:13213160",
                    "carrier_kind": "article", "oid": "13213160", "fingerprint_version": 1,
                    "content_sha256": "b" * 64, "files": {}, "file_sizes": {},
                    "comment_stats": {"comments": 0, "carriers": 0, "pinned": 0, "up_comments": 0, "date_max": ""},
                    "last_release_tag": base_tag,
                },
            ])

            # With new_only=True, existing cross-host article is skipped and date range reflects ONLY the new dynamic.
            res_new = delta_mod.detect_archive_delta(biliyt_root, repo_root, root / "snap_new", new_only=True)
            self.assertIsNotNone(res_new)
            self.assertEqual(res_new["articles"], [])
            self.assertEqual([d["row"]["dynamic_id"] for d in res_new["dynamics"]], ["9001"])
            self.assertEqual([c["oid"] for c in res_new["comments"]], ["9001"])
            self.assertEqual(res_new["date_start"], "2026-11-30")
            self.assertEqual(res_new["date_end"], "2026-11-30")

            # Even with new_only=False, if the old article matches the published fingerprint,
            # its 2021-09-16 date must NOT pollute the delta date range.
            full = delta_mod.detect_archive_delta(biliyt_root, repo_root, root / "snap_full", new_only=False)
            self.assertEqual(full["date_start"], "2021-09-16")
            matched_records = [
                dict(full["articles"][0]["entity_record"], last_release_tag=base_tag),
                dict([c for c in full["comments"] if c["oid"] == "13213160"][0]["entity_record"], last_release_tag=base_tag),
            ]
            eidx.write_item_index(repo_root / "catalog" / "items_archive.jsonl", matched_records)
            res_clean = delta_mod.detect_archive_delta(biliyt_root, repo_root, root / "snap_clean", new_only=False)
            self.assertEqual(res_clean["articles"], [])
            self.assertEqual(res_clean["date_start"], "2026-11-30")
            self.assertEqual(res_clean["date_end"], "2026-11-30")


if __name__ == "__main__":
    unittest.main()
