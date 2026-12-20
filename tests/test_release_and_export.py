"""Core tests for release contracts, manifest validation, tar packaging, and export sanitization."""
# ruff: noqa: E402
from __future__ import annotations

import json
import sqlite3
import sys
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "scripts"))

import archive_common as common
import export_policy as policy
import restore as restore_mod


class ReleaseAndExportTests(unittest.TestCase):
    def test_repo_manifests_and_release_index_are_valid(self):
        index_path = REPO / "catalog" / "releases.json"
        index = common.load_release_index(index_path)
        self.assertEqual(set(index["streams"]), {"asr", "archive", "polished"})
        for module, stream in index["streams"].items():
            for entry in [stream["base"], *stream.get("deltas", [])]:
                mpath = REPO / "manifests" / entry["tag"] / "MANIFEST.json"
                self.assertTrue(mpath.is_file(), f"Missing manifest for {entry['tag']}")
                self.assertEqual(common.sha256_file(mpath), entry["manifest_sha256"])
                if module in common.KNOWN_MODULES:
                    manifest = common.validate_manifest(json.loads(mpath.read_text(encoding="utf-8")))
                    self.assertEqual(manifest["tag"], entry["tag"])
        self.assertTrue((REPO / "catalog" / "archive-v2-releases.json").is_file())

    def test_validate_manifest_rejects_bad_schema_and_asset_contract(self):
        good_sha = "a" * 64
        base = {
            "schema_version": 2,
            "db_schema_version": 1,
            "release_type": "base",
            "tag": "asr-base-2026.01.01-2026.01.02",
            "modules": ["asr"],
            "changes": {"name": "CHANGES.jsonl", "sha256": good_sha},
            "assets": [{
                "name": "asr.tar.gz", "module": "asr", "group": "bili_23191782",
                "tier": "light", "kind": "text+srt", "files": 1,
                "archive_bytes": 100, "raw_bytes": 200, "sha256": good_sha,
            }],
        }
        common.validate_manifest(base)
        common.validate_manifest({**base, "db_schema_version": 2})
        with self.assertRaises(ValueError):
            common.validate_manifest({**base, "db_schema_version": 99})
        with self.assertRaises(ValueError):
            common.validate_manifest({**base, "schema_version": 99})
        with self.assertRaises(ValueError):
            common.validate_manifest({**base, "assets": [{**base["assets"][0], "group": "foreign_creator"}]})
        with self.assertRaises(ValueError):
            common.validate_manifest({**base, "assets": [{**base["assets"][0], "name": "../escape.tar.gz"}]})

    def test_release_index_resolution_and_paginated_fallback(self):
        pin_base = "1" * 64
        pin_delta = "2" * 64
        index = {
            "schema_version": 1,
            "streams": {
                "asr": {
                    "base": {"tag": "asr-base-2020.01.01-2026.01.01", "manifest_sha256": pin_base},
                    "deltas": [{
                        "tag": "asr-delta-2019.05.01-2019.05.02",
                        "manifest_sha256": pin_delta,
                        "base_tag": "asr-base-2020.01.01-2026.01.01",
                        "parent_tag": "asr-base-2020.01.01-2026.01.01",
                        "sequence": 1,
                    }],
                }
            },
        }
        with mock.patch.object(restore_mod, "fetch_remote_index", return_value=index):
            resolved = restore_mod.resolve_latest_tags_by_module("owner/repo", ["asr"], include_deltas=True)
        self.assertEqual(resolved, [
            ("asr", "asr-base-2020.01.01-2026.01.01"),
            ("asr", "asr-delta-2019.05.01-2019.05.02"),
        ])
        self.assertEqual(restore_mod.MANIFEST_PINS["asr-delta-2019.05.01-2019.05.02"], pin_delta)

        # Fallback when catalog/releases.json is absent
        releases = [
            {"tag_name": "asr-base-2020.01.01-2026.01.01", "published_at": "2026-01-01T00:00:00Z"},
            {"tag_name": "asr-delta-2026.01.02-2026.01.03", "published_at": "2026-01-03T00:00:00Z"},
        ]
        delta_manifest = {
            "schema_version": 2, "db_schema_version": 1, "release_type": "delta",
            "tag": "asr-delta-2026.01.02-2026.01.03", "modules": ["asr"],
            "base_tag": "asr-base-2020.01.01-2026.01.01",
            "parent_tag": "asr-base-2020.01.01-2026.01.01", "sequence": 1,
            "changes": {"name": "CHANGES.jsonl", "sha256": "a" * 64}, "assets": [],
        }
        with mock.patch.object(restore_mod, "fetch_remote_index", return_value=None), \
             mock.patch.object(restore_mod, "fetch_json_with_retry", return_value=releases), \
             mock.patch.object(restore_mod, "fetch_release_manifest", return_value=delta_manifest):
            resolved_fb = restore_mod.resolve_latest_tags_by_module("owner/repo", ["asr"], include_deltas=True)
        self.assertEqual(resolved_fb, [
            ("asr", "asr-base-2020.01.01-2026.01.01"),
            ("asr", "asr-delta-2026.01.02-2026.01.03"),
        ])

    def test_deterministic_tar_gz_and_duplicate_rejection(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            f1 = root / "a.txt"
            f2 = root / "b.txt"
            f1.write_text("hello", encoding="utf-8")
            f2.write_text("world", encoding="utf-8")
            arc1 = root / "one.tar.gz"
            arc2 = root / "two.tar.gz"
            common.build_tar_gz(arc1, [(f2, "data/b.txt"), (f1, "data/a.txt")])
            common.build_tar_gz(arc2, [(f1, "data/a.txt"), (f2, "data/b.txt")])
            self.assertEqual(common.sha256_file(arc1), common.sha256_file(arc2))
            with self.assertRaises(ValueError):
                common.build_tar_gz(root / "dup.tar.gz", [(f1, "data/a.txt"), (f2, "data/a.txt")])

    def test_export_sanitization_strips_secrets_blocks_paths_and_filters_creators(self):
        cleaned = policy.sanitize_value({
            "title": "未明子讲黑格尔",
            "cookie": "SESSDATA=secret",
            "nested": {"api_key": "sk-123", "public": "ok"},
        })
        self.assertEqual(cleaned, {"title": "未明子讲黑格尔", "nested": {"public": "ok"}})
        with self.assertRaises(ValueError):
            policy.assert_public({"note": r"C:\Users\alice\secret.txt"})
        with self.assertRaises(ValueError):
            policy.assert_public({"url": "https://my-app.modal.run/v1"})
        # Public HTTPS URLs are allowed
        policy.assert_public({"url": "https://www.bilibili.com/video/BV1abc"})
        # File path allowlist rejects raw media and traversal
        self.assertEqual(policy.validate_file_path("data/transcripts/bili_23191782/a.txt"), "data/transcripts/bili_23191782/a.txt")
        with self.assertRaises(ValueError):
            policy.validate_file_path("data/video.mp4")
        with self.assertRaises(ValueError):
            policy.validate_file_path("../escape.txt")

    def test_export_asr_db_filters_unknown_tables_foreign_creators_and_private_fields(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            src = root / "src.db"
            dst = root / "dst.db"
            with closing(sqlite3.connect(src)) as con:
                con.execute("""
                    CREATE TABLE media_items (
                        id INTEGER PRIMARY KEY, source_group TEXT, video_id TEXT,
                        video_path TEXT, title TEXT, asr_server_url TEXT,
                        asr_status TEXT, txt_path TEXT, srt_path TEXT, json_path TEXT
                    )
                """)
                con.execute("CREATE TABLE secret_table (token TEXT)")
                con.execute("INSERT INTO secret_table VALUES ('sk-secret')")
                con.execute(
                    "INSERT INTO media_items VALUES (1, 'bili_23191782', 'BV1ok', 'C:\\\\raw\\\\v.mp4', '测试', 'https://x.modal.run', 'done', 'C:\\\\asr\\\\a.txt', '', '')"
                )
                con.execute(
                    "INSERT INTO media_items VALUES (2, 'other_creator', 'BV2bad', 'C:\\\\raw\\\\v2.mp4', '外来', '', 'done', '', '', '')"
                )
                con.commit()

            policy.export_asr_db(src, dst, root / "transcripts", ["bili_23191782"])
            with closing(sqlite3.connect(dst)) as con:
                tables = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
                self.assertNotIn("secret_table", tables)
                rows = con.execute("SELECT source_group, video_id, asr_server_url, txt_path FROM media_items").fetchall()
                self.assertEqual(len(rows), 1)
                self.assertEqual(rows[0][0], "bili_23191782")
                self.assertEqual(rows[0][1], "BV1ok")
                self.assertIn(rows[0][2], (None, ""))
                self.assertFalse(str(rows[0][3] or "").startswith("C:"))


if __name__ == "__main__":
    unittest.main()
