"""Reproducible properties for the current ASR and polished release chains."""
# ruff: noqa: E402
from __future__ import annotations

import base64
import csv
import hashlib
import io
import json
import os
import random
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
sys.path.insert(0, str(ROOT / "benchmarks"))

import archive_common
import baseline
import compare
import entity_index
import export_policy
import package_asr
import package_delta
import package_polished
import polished_delta
import polished_export
import publish_state
import release_metadata
import restore
import source_snapshot
from test_delta_packaging import FakePublishBackend


class Properties(unittest.TestCase):
    def test_new_only_skips_existing_transcripts(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            repo = root / "repo"
            compare.seed(root, ["BV1", "BV2"], [], 0)
            compare.initialize(repo, root, ["BV1", "BV2"])
            index = repo / "catalog/items_asr.jsonl"
            records = list(entity_index.load_item_index(index).values())
            entity_index.write_item_index(index, records[:1])
            stat = Path.stat

            def reject_existing(path, *args, **kwargs):
                if "[BV1]" in path.name:
                    raise PermissionError("old transcript unavailable")
                return stat(path, *args, **kwargs)

            with patch.object(entity_index, "file_fingerprint", wraps=entity_index.file_fingerprint) as hashes:
                with patch.object(Path, "stat", reject_existing):
                    delta = package_delta.detect_asr_delta(root / "asr", repo, root, new_only=True)
                self.assertEqual([i["video_id"] for i in delta["items"]], ["BV2"])
                self.assertEqual({c.args[0].name for c in hashes.call_args_list},
                                 {Path(name).name for name in records[1]["files"]})
                entity_index.write_item_index(index, records)
                hashes.reset_mock()
                self.assertIsNone(package_delta.detect_asr_delta(root / "asr", repo, root, new_only=True))
                hashes.assert_not_called()
            (root / "asr" / next(iter(records[0]["files"]))).write_bytes(b"edit")
            delta = package_delta.detect_asr_delta(root / "asr", repo, root)
            self.assertEqual([(i["video_id"], i["operation"]) for i in delta["items"]], [("BV1", "update")])




    def test_asr_inventory_matches_disk_without_rescanning(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            compare.seed(root, ["BV1", "BV2"], [], 1)
            db = root / "asr/data/pipeline.db"
            transcripts = db.parent / "transcripts"
            group = compare.GROUP
            folder = transcripts / group
            (folder / "nested").mkdir()
            (folder / "nested/hidden.TXT").write_bytes(b"extra")
            (folder / "orphan.json").write_bytes(b"{}")
            with closing(sqlite3.connect(db)) as con, con:
                con.execute("UPDATE media_items SET txt_path=(SELECT txt_path FROM media_items WHERE video_id='BV1')")
            inventory = {group: {f: f.stat().st_size for f in folder.rglob("*") if f.is_file()}}
            args = db, transcripts, [group], "asr"
            with patch.object(package_asr, "REPO_ROOT", root):
                expected = package_asr.build_catalog_and_stats(*args)
                with patch.object(Path, "rglob", side_effect=AssertionError("unexpected file scan")):
                    actual = package_asr.build_catalog_and_stats(*args, inventory=inventory)
            for _, stats in (expected, actual):
                stats.pop("updated_at_utc")
            self.assertEqual(actual, expected)
            summary = actual[1]["modules"]["asr"]["groups"][group]
            self.assertEqual(summary["files"], dict(txt=3, srt=2, json=1))
            self.assertEqual(len(summary["shared_output_paths"]), 1)
            self.assertEqual(summary["raw_bytes"]["json"], 2)



    def test_unicode_separators_survive_index_roundtrip(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "items_polished.jsonl"
            rows = {str(i): dict(entity_key=str(i), group=compare.GROUP, polished_row={"title": "甲" + sep + "乙"})
                    for i, sep in enumerate(("\u0085", "\u2028", "\u2029", "\r\n"))}
            entity_index.write_item_index(path, rows)
            raw = path.read_bytes().replace(b"\r\n", b"\n")
            for newline in (b"\n", b"\r\n", b"\r"):
                with self.subTest(newline=newline):
                    path.write_bytes(raw.replace(b"\n", newline))
                    self.assertTrue(entity_index.item_index_initialized(path))
                    self.assertEqual(entity_index.load_item_index(path), rows)

    @staticmethod
    def delta_command(root):
        compare.seed(root, ["BV1", "BV2"], [], 1)
        catalog = root / "catalog"
        catalog.mkdir()
        (catalog / "stats.json").write_text("{}")
        streams = {s: {"base": dict(tag=f"{s}-base-2026.01.01-2026.01.02", manifest_sha256="1" * 64)}
                   for s in compare.FLAGS}
        (catalog / "releases.json").write_text(json.dumps(dict(schema_version=1, streams=streams)))
        flags = [v for stream, flag in compare.FLAGS.items() for v in (flag, root / stream)]
        return [sys.executable, ROOT / "scripts/package_delta.py", "--repo-root", root,
               "--allow-uninitialized-index", *flags]

    def test_parallel_packages_match_serial_and_verify_all_streams(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            cmd = self.delta_command(root)
            before = compare.inventory(root / "catalog")
            results = []
            for mode in ([], ["--parallel"]):
                out = root / str(len(results))
                proc = subprocess.run([*cmd, "--dist-root", out, *mode], capture_output=True, timeout=45,
                                      env={**os.environ, "PYTHONUTF8": "1"})
                self.assertEqual(proc.returncode, 0, proc.stderr.decode("utf8"))
                self.assertEqual(proc.stdout.count(b"Offline restore smoke verification passed"), 2)
                self.assertEqual(before, compare.inventory(root / "catalog"))
                results.append(compare.artifacts(out))
            compare.compare(*results)



    def test_staged_restore_is_local_and_rechecks_each_asset(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            out = root / "dist"
            subprocess.run([*self.delta_command(root), "--dist-root", out], check=True,
                           capture_output=True, timeout=60, env={**os.environ, "PYTHONUTF8": "1"})
            packages = list(out.iterdir())
            self.assertEqual(len(packages), 2)
            stale = {path.name: "0" * 64 for path in packages}
            with patch.dict(restore.MANIFEST_PINS, stale, clear=True), patch.object(subprocess, "run") as run, \
                    patch.object(restore, "download_file") as download, \
                    patch.object(restore, "safe_extract_tar_gz", wraps=restore.safe_extract_tar_gz) as extract:
                for folder in packages:
                    extract.reset_mock()
                    package_delta.smoke_verify_release(folder, root)
                    manifest = json.loads((folder / "MANIFEST.json").read_bytes())
                    self.assertCountEqual([call.args[0].name for call in extract.call_args_list],
                                          [asset["name"] for asset in manifest["assets"]])
                    extract.reset_mock()
                    names = ["MANIFEST.json", "CHANGES.jsonl", *(a["name"] for a in manifest["assets"])]
                    for name in names:
                        with self.subTest(tag=folder.name, name=name):
                            path = folder / name
                            raw = path.read_bytes()
                            path.write_bytes(raw + b" ")
                            try:
                                with self.assertRaisesRegex(RuntimeError, "smoke test FAILED.*SHA-256 mismatch"):
                                    package_delta.smoke_verify_release(folder, root)
                            finally:
                                path.write_bytes(raw)
                    extract.assert_not_called()
                self.assertEqual(restore.MANIFEST_PINS, stale)
                run.assert_not_called()
                download.assert_not_called()

    def test_polished_smoke_requires_exact_change_set(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            out = root / "dist"
            subprocess.run([*self.delta_command(root), "--modules", "polished", "--dist-root", out],
                           check=True, capture_output=True, timeout=60, env={**os.environ, "PYTHONUTF8": "1"})
            folder, = out.iterdir()
            original = json.loads((folder / "MANIFEST.json").read_bytes())
            first, second = list(archive_common.jsonl_records((folder / "CHANGES.jsonl").read_bytes()))
            for name, records in (("empty", []), ("missing", [first]), ("duplicate", [first, first, second])):
                with self.subTest(case=name):
                    manifest = dict(original, changes=release_metadata.write_changes(folder, records))
                    release_metadata.write_controls(folder, manifest)
                    with self.assertRaisesRegex(RuntimeError, "Polished delta merge"):
                        package_delta.smoke_verify_release(folder, root)
            # Reordering the same records must remain valid.
            release_metadata.write_controls(folder, dict(original, changes=release_metadata.write_changes(
                folder, [second, first])))
            package_delta.smoke_verify_release(folder, root)

    def test_staged_merge_uses_verified_control_snapshot(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            out = root / "dist"
            subprocess.run([*self.delta_command(root), "--modules", "polished", "--dist-root", out],
                           check=True, capture_output=True, timeout=60, env={**os.environ, "PYTHONUTF8": "1"})
            folder, = out.iterdir()
            manifest = json.loads((folder / "MANIFEST.json").read_bytes())
            changes = list(archive_common.jsonl_records((folder / "CHANGES.jsonl").read_bytes()))
            invalid = dict(changes[0], polished_row=dict(changes[0]["polished_row"], title="wrong"))
            extract = restore.safe_extract_tar_gz
            for field in ("MANIFEST.json", "CHANGES.jsonl"):
                with self.subTest(field=field):
                    wrong = release_metadata.write_changes(folder, [invalid, changes[1]])
                    release_metadata.write_controls(folder, dict(manifest, changes=wrong))

                    def replace(*args, **kwargs):
                        if field == "MANIFEST.json":
                            archive_common.atomic_write_json(folder / field, dict(manifest, modules=["asr"]))
                        else:
                            release_metadata.write_changes(folder, changes)
                        return extract(*args, **kwargs)

                    with patch.object(restore, "safe_extract_tar_gz", side_effect=replace):
                        with self.assertRaisesRegex(RuntimeError, "Polished delta merge"):
                            package_delta.smoke_verify_release(folder, root)


    def test_parallel_smoke_failure_blocks_promotion(self):
        from threading import Barrier
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            argv = [*map(str, self.delta_command(root)[1:]), "--parallel", "--publish", "--skip-git-pull"]
            before = compare.inventory(root / "catalog")
            barrier = Barrier(2, timeout=15)
            verified = []

            def check(out, repo):
                barrier.wait()
                if out.name.startswith("polished-"):
                    raise RuntimeError("injected smoke failure")
                verified.append(out.name.split("-")[0])

            with patch.object(sys, "argv", argv), patch.object(package_delta, "list_remote_release_tags", return_value=set()), \
                    patch.object(package_delta, "smoke_verify_release", check), patch.object(publish_state, "publish_packages") as publish:
                with self.assertRaisesRegex(RuntimeError, "injected smoke failure"):
                    package_delta.main()
                publish.assert_not_called()
            self.assertEqual(verified, ["asr"])
            self.assertEqual(before, compare.inventory(root / "catalog"))

    def test_detection_failure_in_any_stream_prevents_all_staging(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            cmd = self.delta_command(root) + ["--parallel"]
            catalog = root / "catalog"
            for stream in compare.FLAGS:
                with self.subTest(stream=stream):
                    index = catalog / f"items_{stream}.jsonl"
                    index.write_text('{"_meta":{"initialized":true}}\n{"entity_key":"missing-group"}')
                    before = compare.inventory(catalog)
                    proc = subprocess.run(cmd, capture_output=True, timeout=30, env={**os.environ, "PYTHONUTF8": "1"})
                    self.assertNotEqual(proc.returncode, 0)
                    self.assertIn(f"Unexpected creator in {index.name}", proc.stderr.decode("utf8"))
                    self.assertEqual(before, compare.inventory(catalog))
                    self.assertFalse((root / "release_dist").exists())
                    index.unlink()

    def test_independent_packagers_cannot_replace_uploading_assets(self):
        worker = """
import sys
from pathlib import Path
from package_asr import package_asr
from package_delta import package_asr_delta
from archive_common import ALLOWED_GROUPS
out = Path(sys.argv[1])
for package, args, kwargs in [
    (package_asr, ("base", out.parent, out, ALLOWED_GROUPS), {}),
    (package_asr_delta, ({},), dict(tag="delta", base_tag="base", repo="o/r", out_dir=out,
                                   max_part_raw_mb=1, compresslevel=1)),
]:
    try:
        package(*args, **kwargs)
    except FileExistsError:
        continue
    raise AssertionError("competing packager reused upload directory")
"""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            out, manifest = self.staged_base(root, "asr")
            self.write_sums(out)
            before = compare.inventory(out)
            backend = FakePublishBackend(root, "o/r")
            create = backend.create_release

            def upload(*args, **kwargs):
                subprocess.run([sys.executable, "-c", worker, str(out)], cwd=ROOT / "scripts",
                               timeout=30, check=True)
                self.assertEqual(before, compare.inventory(out))
                create(*args, **kwargs)

            backend.create_release = upload
            publish_state.publish_packages([dict(tag=manifest["tag"], out_dir=out)], root, "o/r",
                                           lambda _: None, backend=backend, keep_dist=True)
            self.assertEqual(backend.events[-1][0], "commit_and_push")
            self.assertEqual(before, compare.inventory(out))

    @staticmethod
    def write_sums(out):
        paths = [out / n for n in ("test.tar.gz", "CHANGES.jsonl", "MANIFEST.json")]
        (out / "SHA256SUMS.txt").write_text(
            "".join(f"{compare.digest(p)}  {p.name}\n" for p in paths), encoding="utf8")

    def test_sql_text_validation_checks_all_columns_across_sizes(self):
        validate = export_policy.validate_text_rows
        columns = ["content", "like_count", "author_name", "fetched_at"]
        for size in (1, 15, 16, 17, 255, 256, 257, 513):
            rows = [["普通内容", i, None, "today"] for i in range(size)]
            for mode in (list, iter):
                with self.subTest(size=size, mode=mode):
                    checked = set()
                    self.assertFalse(validate("comments", columns, mode(rows), checked))
                    self.assertEqual(checked, {"普通内容", "today"})
                    for pos in sorted({0, size - 1, min(255, size - 1)}):
                        for col, name in enumerate(columns):
                            original = rows[pos][col]
                            rows[pos][col] = '  [{"id":1}]'
                            for _ in range(2):
                                self.assertTrue(validate("comments", columns, mode(rows), checked))
                            rows[pos][col] = "SESSDATA=fixture"
                            with self.assertRaisesRegex(ValueError, "comments[.]" + name) as failed:
                                validate("comments", columns, mode(rows), checked)
                            self.assertNotIn("fixture", str(failed.exception))
                            rows[pos][col] = "github_pat_fixture"
                            with self.assertRaisesRegex(RuntimeError, "Sanitization check FAILED"):
                                validate("comments", columns, mode(rows), set(), delta=True)
                            rows[pos][col] = original
                    self.assertFalse(validate("comments", columns, mode(rows), checked))



    def test_delta_summary_includes_every_changed_kind(self):
        from datetime import datetime, timezone

        groups = archive_common.ALLOWED_GROUPS
        cases = []
        for stream in ("asr", "polished"):
            cases.extend([(stream, []), (stream, ["items"])])
        for stream, selected in cases:
            with self.subTest(stream=stream, kinds=selected), patch.object(release_metadata, "release_dependency") as dep:
                entities = {k: [dict(group=groups[i % 2], kind=k)] for i, k in enumerate(selected)}
                dates = [] if not selected or selected == ["comments"] else ["2025-02-01", "2023-02-01", "2024-02-01"]
                before = datetime.now(timezone.utc).date().isoformat()
                delta = release_metadata.detected_delta(ROOT, stream, dates, **entities)
                if not selected:
                    dep.assert_not_called()
                    self.assertIsNone(delta)
                    continue
                dep.assert_called_once_with(ROOT, stream)
                self.assertIs(delta["dependency"], dep.return_value)
                self.assertEqual(delta["groups"], sorted(groups[:len(selected)]))
                self.assertEqual([item["kind"] for item in release_metadata.delta_items(delta)], selected)
                if dates:
                    self.assertEqual((delta["date_start"], delta["date_end"]), ("2023-02-01", "2025-02-01"))
                else:
                    self.assertEqual(delta["date_start"], delta["date_end"])
                    self.assertIn(delta["date_start"], (before, datetime.now(timezone.utc).date().isoformat()))

    def test_asr_delta_recomputes_shared_paths_in_both_directions(self):
        for group in archive_common.ALLOWED_GROUPS:
            for shared in (False, True):
                with self.subTest(group=group, shared=shared), tempfile.TemporaryDirectory() as td:
                    repo = Path(td) / "repo"
                    out, manifest = self.staged_base(Path(td), "asr")
                    base = manifest["tag"]
                    manifest["groups"] = [group]
                    archive_common.atomic_write_json(out / "MANIFEST.json", manifest)
                    archive_common.update_release_index(repo, manifest, out / "MANIFEST.json")
                    tag = base.replace("-base-", "-delta-")
                    manifest.update(tag=tag, release_type="delta", base_tag=base, parent_tag=base, sequence=1)
                    catalog = repo / "catalog"
                    stats = {"shared_output_paths": [] if shared else ["shared.txt"]}
                    archive_common.atomic_write_json(catalog / "stats.json",
                                                     {"modules": {"asr": {"groups": {group: stats}}}})
                    first, second = ("BV19h411Y7bv_p1", "BV19h411Y7bv_p2")
                    old, new = ("other.txt", "shared.txt") if shared else ("shared.txt", "other.txt")
                    sizes = {"shared.txt": 7, "other.txt": 13}

                    def record(video, path):
                        return dict(group=group, entity_key=f"{group}:asr:{video}", file_sizes={path: sizes[path]})

                    entity_index.write_item_index(catalog / "items_asr.jsonl",
                                                  [record(first, "shared.txt"), record(second, old)])
                    csv_path = catalog / f"asr_{group}.csv"
                    csv_path.write_bytes(("video_id,txt_rel_path,asr_status,duration_sec\n"
                                          f"{first},shared.txt,done,45\n{second},{old},done,45\n").encode())
                    changes = [dict(record(second, new), operation="update")]
                    rows = [dict(video_id=second, txt_rel_path=new, asr_status="done", duration_sec=45)]
                    manifest["changes"] = release_metadata.write_changes(out, changes)
                    release_metadata.write_controls(out, manifest)
                    pkg = dict(tag=tag, out_dir=out, manifest=manifest, change_records=changes,
                               csv_rows_by_group={group: rows})
                    release_metadata.update_repo_metadata(repo, pkg, None)
                    result = json.loads((catalog / "stats.json").read_bytes())["modules"]["asr"]["groups"][group]
                    self.assertEqual(result["shared_output_paths"], ["shared.txt"] if shared else [],
                                     "stale shared ASR paths")
                    self.assertEqual(result["files"]["txt"], 1 if shared else 2)
                    self.assertEqual(result["raw_bytes"]["txt"], 7 if shared else 20)

    def test_asr_promotion_preserves_historical_archive_rows(self):
        for group in archive_common.ALLOWED_GROUPS:
            for line_end in ("\n", "\r\n"):
                with self.subTest(group=group, newline=line_end), tempfile.TemporaryDirectory() as td:
                    repo = Path(td) / "repo"
                    out, manifest = self.staged_base(Path(td), "asr")
                    base = manifest["tag"]
                    archive_common.update_release_index(repo, manifest, out / "MANIFEST.json")
                    tag = base.replace("-base-", "-delta-")
                    manifest.update(tag=tag, release_type="delta", base_tag=base, parent_tag=base, sequence=1)
                    catalog = repo / "catalog"
                    # Baselines count untagged files too, so the entity index alone cannot rebuild these stats.
                    archive = {"groups": {group: {"videos": {"count": 1}, "total_files": 2}}}
                    stats = {"modules": {"archive": archive, "asr": {"groups": {compare.GROUP: {}}}}}
                    archive_common.atomic_write_json(catalog / "stats.json", stats)
                    csv_path = catalog / f"videos_{group}.csv"
                    csv_path.write_bytes(line_end.join(["video_id,archived_comments", "BV1,0", ""]).encode())
                    entity_index.write_item_index(catalog / "items_archive.jsonl", [
                        dict(group=group, entity_key=group + ":video:BV1", file_sizes={"[BV1].md": 2})])
                    changes = [dict(group=compare.GROUP, entity_key=compare.GROUP + ":asr:BV2",
                                    file_sizes={"BV2.txt": 7}, operation="add")]
                    rows = [dict(video_id="BV2", txt_rel_path="BV2.txt", asr_status="done", duration_sec=45)]
                    (catalog / f"asr_{compare.GROUP}.csv").write_bytes((",".join(rows[0]) + "\n").encode())
                    manifest["changes"] = release_metadata.write_changes(out, changes)
                    release_metadata.write_controls(out, manifest)
                    pkg = dict(tag=tag, out_dir=out, manifest=manifest, change_records=changes,
                               csv_rows_by_group={compare.GROUP: rows})
                    before = csv_path.read_bytes()
                    for _ in range(2):
                        with patch.object(release_metadata, "load_item_index", wraps=entity_index.load_item_index) as load:
                            release_metadata.update_repo_metadata(repo, pkg, None)
                        current = json.loads((catalog / "stats.json").read_bytes())
                        self.assertEqual(current["modules"]["archive"], archive, "historical archive stats changed")
                        self.assertEqual(csv_path.read_bytes(), before)
                        self.assertEqual(current["delta_tags"]["asr"], [tag])
                        self.assertEqual(current["modules"]["asr"]["total_txt_files"], 1)
                        self.assertTrue(all(c.args[0].name == "items_asr.jsonl" for c in load.call_args_list))

    def test_polished_promotion_keeps_csv_only_videos(self):
        for group in archive_common.ALLOWED_GROUPS:
            with self.subTest(group=group), tempfile.TemporaryDirectory() as td:
                root = Path(td)
                repo, catalog = root / "repo", root / "repo/catalog"
                out, manifest = self.staged_base(root, "polished")
                base = manifest["tag"]
                archive_common.update_release_index(repo, manifest, out / "MANIFEST.json")
                tag = base.replace("-base-", "-delta-")
                manifest.update(tag=tag, groups=[group], release_type="delta", base_tag=base,
                                parent_tag=base, sequence=1, db_schema_version=2)
                archive_common.atomic_write_json(catalog / "stats.json", {"modules": {}})
                rows = [dict(video_id=vid, source_group=group, polished_md_path=vid + ".md", title=title,
                             upload_date=compare.DATE, status="completed", part_count=parts,
                             input_chars=3, output_chars=4, output_bytes=8)
                        for vid, title, parts in (("a", "early", 1), ("a", "last", 3), ("b", "old", 2))]
                path = catalog / f"polished_{group}.csv"
                release_metadata.write_csv(path, release_metadata.CSV_FIELDNAMES,
                                           release_metadata.polished_catalog(rows))
                prefix = group + ":polished:"
                entity_index.write_item_index(catalog / "items_polished.jsonl", [
                    dict(group=group, entity_key=prefix + "a", file_sizes={"a.md": 8})])
                changes = [dict(group=group, entity_key=prefix + "b", operation="update",
                                polished_row=dict(rows[-1], title="new", output_bytes=11))]
                manifest["changes"] = release_metadata.write_changes(out, changes)
                release_metadata.write_controls(out, manifest)
                pkg = dict(tag=tag, out_dir=out, manifest=manifest, change_records=changes)
                for _ in range(2):
                    with patch.object(release_metadata, "load_item_index", wraps=entity_index.load_item_index) as load:
                        release_metadata.update_repo_metadata(repo, None, pkg)
                    self.assertTrue(all(c.args[0].name == "items_polished.jsonl" for c in load.call_args_list))
                    with path.open(encoding="utf8", newline="") as f:
                        self.assertEqual([(r["video_id"], r["title"]) for r in csv.DictReader(f)],
                                         [("a", "last"), ("b", "new")])
                    stats = json.loads((catalog / "stats.json").read_bytes())["modules"]["polished"]
                    self.assertEqual(stats["total_raw_md_bytes"], 19)
                    self.assertEqual(stats["total_parts"], 5)
                    self.assertEqual(stats["delta_tags"], [tag])



    def test_excluded_media_and_credentials_rejected_before_writing_tar(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            archive = root / "a.tar.gz"
            safe = root / "a.txt"
            safe.write_bytes(b"public")
            for name in ("a.MP4", "a.mkv", "a.M4A", "cookies.txt", "config.yaml"):
                excluded = root / name
                excluded.write_bytes(b"placeholder")
                for src, member in ((safe, name), (excluded, safe.name)):
                    with self.subTest(source=src.name, member=member):
                        with self.assertRaisesRegex(RuntimeError, "Refusing to pack"):
                            archive_common.build_tar_gz(archive, [(src, "data/" + member)])
                        self.assertFalse(archive.exists())

    def test_asr_private_diagnostics_are_never_decoded(self):
        diagnostics = ("audio_path", "asr_server_url", "asr_error", "asr_message", "asr_task_id", "audio_error")
        for group in archive_common.ALLOWED_GROUPS:
            with tempfile.TemporaryDirectory() as td:
                root = Path(td)
                src, dest = root / "input.db", root / "out.db"
                with closing(sqlite3.connect(src)) as db:
                    columns = ",".join(name + " TEXT" for name in diagnostics)
                    db.execute(f"CREATE TABLE media_items(id INTEGER PRIMARY KEY,source_group,video_id,title,{columns})")
                    db.execute("INSERT INTO media_items VALUES (1,?,'BV1','ok',NULL,NULL,NULL,NULL,NULL,NULL)", (group,))
                    for name in diagnostics:
                        with self.subTest(group=group, column=name):
                            db.execute(f"UPDATE media_items SET {name}=CAST(x'ff' AS TEXT)")
                            db.commit()
                            export_policy.export_asr_db(src, dest, root, [group])
                            with closing(sqlite3.connect(dest)) as result:
                                row = result.execute(f"SELECT title,{','.join(diagnostics)} FROM media_items").fetchone()
                                self.assertEqual(row, ("ok",) + (None,) * len(diagnostics))
                        db.execute(f"UPDATE media_items SET {name}=NULL")

    def test_asr_delta_reads_only_published_fields_and_preserves_last_valid_export(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            src, dest = root / "input.db", root / "out.db"
            group = archive_common.ALLOWED_GROUPS[0]
            paths = dict(video_rel_path="a.mp4", video_path=f"videos/{group}/a.mp4",
                         txt_path=f"data/transcripts/{group}/a.txt", srt_path=None, json_path=None)
            changes = {1: (dict(group=group, video_id="BV1"), paths)}
            with closing(sqlite3.connect(src)) as db:
                db.execute("CREATE TABLE media_items(id INTEGER PRIMARY KEY,source_group,video_id,title,"
                           "video_rel_path,video_path,txt_path,srt_path,json_path,asr_error)")
                db.execute("INSERT INTO media_items VALUES (1,?,'BV1','ok'," + ",".join(["CAST(x'ff' AS TEXT)"] * 6) + ")", (group,))
                db.commit()
                export_policy.export_asr_db(src, dest, root, [group], changes=changes)
                with closing(sqlite3.connect(dest)) as result:
                    row = result.execute(f"SELECT {','.join(paths)},asr_error FROM media_items").fetchone()
                    self.assertEqual(row, (*paths.values(), None))
                previous = dest.read_bytes()
                db.execute("UPDATE media_items SET title=CAST(x'ff' AS TEXT)")
                db.commit()
                with self.assertRaises(sqlite3.OperationalError):
                    export_policy.export_asr_db(src, dest, root, [group], changes=changes)
                self.assertEqual(dest.read_bytes(), previous)

    def test_asr_selected_rows_preserve_creator_and_id(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            src, dest = root / "source.db", root / "target.db"
            groups = archive_common.ALLOWED_GROUPS
            with closing(sqlite3.connect(src)) as db, db:
                db.execute("CREATE TABLE media_items(id INTEGER PRIMARY KEY, source_group TEXT, video_id TEXT)")
                db.executemany("INSERT INTO media_items VALUES (?,?,?)",
                               [(i, groups[i % 2], str(i // 2)) for i in range(1002)])
            for keys in ([], [0], [1], [0, 1], range(1002)):
                changes = {}
                for i in keys:
                    group = groups[i % 2]
                    item = dict(group=group, video_id=str(i // 2))
                    paths = dict(video_rel_path="a.mp4", video_path=f"videos/{group}/a.mp4",
                                 txt_path=f"data/transcripts/{group}/{i}.txt", srt_path=None, json_path=None)
                    changes[i] = item, paths
                export_policy.export_asr_db(src, dest, root, groups, changes=changes)
                with closing(sqlite3.connect(dest)) as db:
                    actual = list(db.execute("SELECT id,source_group,video_id,txt_path FROM media_items ORDER BY id"))
                    self.assertEqual(actual, [(i, groups[i % 2], str(i // 2), changes[i][1]["txt_path"]) for i in keys])
            with self.assertRaisesRegex(ValueError, "missing or out-of-scope"):
                export_policy.export_asr_db(src, dest, root, groups[:1], changes=changes)
            changes[0][0]["group"] = groups[1]
            with self.assertRaisesRegex(ValueError, "does not match"):
                export_policy.export_asr_db(src, dest, root, groups, changes=changes)

    def test_packagers_refuse_occupied_outputs_before_reading_sources(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            out = root / "staged"
            out.mkdir()
            (out / "previous.tar.gz").write_bytes(b"retain")
            original = compare.inventory(out)
            for stream, package, sources in (
                ("asr", package_asr.package_asr, [root]),
                ("polished", package_polished.package_polished, [root]),
            ):
                with self.subTest(stream=stream):
                    with self.assertRaises(FileExistsError):
                        package("base", *sources, out, [compare.GROUP])
                    delta = getattr(polished_delta if stream == "polished" else package_delta,
                                    f"package_{stream}_delta")
                    with self.assertRaises(FileExistsError):
                        delta({}, tag="new", base_tag="base", repo="o/r", out_dir=out,
                              max_part_raw_mb=1, compresslevel=1)
                    self.assertEqual(compare.inventory(out), original)

    def test_staging_never_nests_inside_another_package(self):
        @archive_common.staged_package
        def build(tag, out_dir):
            (out_dir / "asset").write_bytes(tag.encode())
            if tag == "interrupted":
                raise RuntimeError(tag)

        for tag in ("complete", "interrupted"):
            for suffix in ("child", "child/deep", "empty", "empty/../other"):
                with self.subTest(tag=tag, suffix=suffix), tempfile.TemporaryDirectory() as td:
                    root = Path(td).resolve() / "packages"
                    out = root / "first"
                    if tag == "interrupted":
                        with self.assertRaisesRegex(RuntimeError, tag):
                            build(tag, out)
                    else:
                        build(tag, out)
                    (out / "empty").mkdir()
                    before = sorted(out.rglob("*")), compare.inventory(out)
                    for target in (root, out, out / suffix):
                        with self.assertRaises(FileExistsError):
                            build("second", target)
                    build("second", root / "sibling")
                    self.assertEqual((sorted(out.rglob("*")), compare.inventory(out)), before)
                    self.assertEqual((root / "sibling/asset").read_bytes(), b"second")

    def test_staging_rechecks_parent_reserved_during_creation(self):
        @archive_common.staged_package
        def build(tag, out_dir):
            (out_dir / "asset").write_bytes(tag.encode())

        with tempfile.TemporaryDirectory() as td:
            parent = Path(td).resolve() / "first"
            child = parent / "nested"
            mkdir = Path.mkdir

            def reserve(path, *args, **kwargs):
                if path == child:
                    build("first", parent)
                return mkdir(path, *args, **kwargs)

            with patch.object(Path, "mkdir", reserve), self.assertRaises(FileExistsError):
                build("second", child)
            self.assertEqual((parent / "asset").read_bytes(), b"first")
            self.assertEqual(list(child.iterdir()), [])

    def test_stage_ownership_failure_reentry_and_cleanup(self):
        @archive_common.staged_package
        def build(tag, out_dir, fail=False):
            with self.assertRaises(FileExistsError):
                build(tag, out_dir)
            (out_dir / "sub").mkdir()
            (out_dir / "sub/a").write_bytes(b"owned")
            if fail:
                raise RuntimeError("interrupted")

        for mode in ("complete", "changed", "added", "wrong-tag", "interrupted"):
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as td:
                root = Path(td).resolve() / "out"
                if mode == "interrupted":
                    with self.assertRaisesRegex(RuntimeError, mode):
                        build("tag", root, True)
                else:
                    build("tag", root)
                if mode == "changed":
                    path = root / "sub/a"
                    original = path.stat()
                    path.write_bytes(b"other")
                    os.utime(path, ns=(original.st_atime_ns, original.st_mtime_ns))
                if mode == "added":
                    (root / "sub/keep").touch()
                before = compare.inventory(root)
                archive_common.clean_stage(root, "other" if mode == "wrong-tag" else "tag")
                if mode == "complete":
                    self.assertFalse(root.exists())
                else:
                    self.assertEqual(compare.inventory(root), before)

    def test_publish_preserves_unmanaged_staging(self):
        for stream in compare.FLAGS:
            with self.subTest(stream=stream), tempfile.TemporaryDirectory() as td:
                root = Path(td)
                out, manifest = self.staged_base(root, stream)
                (out / "keep").touch()
                self.write_sums(out)
                before = compare.inventory(out)
                backend = FakePublishBackend(root, "o/r")
                publish_state.publish_packages([dict(tag=manifest["tag"], out_dir=out)], root, "o/r",
                                               lambda _: None, backend=backend)
                self.assertEqual(backend.events[-1][0], "commit_and_push")
                self.assertTrue(out.is_dir(), "deleted unmanaged staging")
                self.assertEqual(before, compare.inventory(out))

    def staged_base(self, root, stream):
        out = root / "out"
        catalog = out / "metadata/catalog"
        catalog.mkdir(parents=True)
        tag = f"{stream}-base-2026.01.01-2026.01.05"
        entity_index.write_item_index(catalog / f"items_{stream}.jsonl", [])
        changes = out / "CHANGES.jsonl"
        changes.touch()
        asset = out / "test.tar.gz"
        asset.write_bytes(b"test")
        manifest = dict(tag=tag, modules=[stream], groups=[compare.GROUP], schema_version=2,
                        db_schema_version=1, release_type="base", sequence=0,
                        changes=dict(name=changes.name, sha256=compare.digest(changes)),
                        assets=[dict(name=asset.name, module=stream, group="_meta", kind="sqlite-db",
                                     sha256=compare.digest(asset), files=1, raw_bytes=4, archive_bytes=4, tier="light")])
        archive_common.atomic_write_json(out / "MANIFEST.json", manifest)
        (out / "SHA256SUMS.txt").touch()
        return out, manifest

    def test_promote_only_current_stream_and_declared_group(self):
        for stream in compare.FLAGS:
            with self.subTest(stream=stream), tempfile.TemporaryDirectory() as td:
                repo = Path(td) / "repo"
                out, manifest = self.staged_base(Path(td), stream)
                csv = f"catalog/{stream}_{compare.GROUP}.csv"
                (out / "metadata" / csv).write_bytes(b"current")
                other = "polished" if stream == "asr" else "asr"
                foreign = ["README.md", f"catalog/items_{other}.jsonl", f"catalog/{stream}_yt_wujixuanshi.csv",
                           "manifests/elsewhere/MANIFEST.json", "scripts/restore.py"]
                for name in foreign:
                    for directory, value in [(repo, b"keep"), (out / "metadata", b"unexpected")]:
                        target = directory / name
                        target.parent.mkdir(parents=True, exist_ok=True)
                        target.write_bytes(value)
                release_metadata.promote_baseline_metadata(out, repo, stream, manifest)
                self.assertEqual((repo / csv).read_bytes(), b"current")
                self.assertTrue(all((repo / name).read_bytes() == b"keep" for name in foreign),
                                "foreign staged file promoted")

    def test_stale_baseline_cannot_replace_newer_stream(self):
        for stream in compare.FLAGS:
            for advance in (False, True):
                with self.subTest(stream=stream, advance=advance), tempfile.TemporaryDirectory() as td:
                    repo = Path(td) / "repo"
                    out, manifest = self.staged_base(Path(td), stream)
                    manifest, _ = baseline.stage_baseline(
                        stream, manifest["tag"], manifest["groups"], manifest["assets"], [], {}, {}, None,
                        repo, out, lambda *_: "", time.time(), False)
                    self.assertTrue((out / "baseline-context.json").is_file())
                    other = "polished" if stream == "asr" else "asr"
                    changed = stream if advance else other
                    newer = dict(manifest, tag=changed + "-base-2026.01.01-2026.02.01", modules=[changed],
                                 assets=[dict(manifest["assets"][0], module=changed)])
                    path = Path(td) / "newer.json"
                    archive_common.atomic_write_json(path, newer)
                    archive_common.update_release_index(repo, newer, path)
                    before = compare.inventory(repo)
                    if advance:
                        with self.assertRaisesRegex(ValueError, "stream changed"):
                            release_metadata.promote_baseline_metadata(out, repo, stream, manifest)
                        self.assertEqual(before, compare.inventory(repo))
                    else:
                        expected = release_metadata.baseline_context(repo, other)
                        for _ in range(2):
                            release_metadata.promote_baseline_metadata(out, repo, stream, manifest)
                            self.assertEqual(expected, release_metadata.baseline_context(repo, other))
                            self.assertNotIn("baseline-context.json", compare.inventory(repo))

    def test_staged_stream_does_not_overwrite_new_other_stream_stats(self):
        for stream in compare.FLAGS:
            with self.subTest(stream=stream), tempfile.TemporaryDirectory() as td:
                repo = Path(td) / "repo"
                out, manifest = self.staged_base(Path(td), stream)
                staged = dict(updated_at_utc="2026-01-05T00:00:00Z", modules={
                    name: dict(latest_tag="obsolete", groups={}) for name in compare.FLAGS})
                staged["modules"][stream]["latest_tag"] = manifest["tag"]
                archive_common.atomic_write_json(out / "metadata/catalog/stats.json", staged)
                others = [name for name in compare.FLAGS if name != stream]
                current = dict(modules={name: dict(latest_tag=name + "-new", total_videos=42) for name in others},
                               latest_tags={name: name + "-new" for name in others},
                               delta_tags={name: [name + "-delta"] for name in others})
                stats = repo / "catalog/stats.json"
                archive_common.atomic_write_json(stats, current)
                archive_common.atomic_write_json(repo / "catalog/releases.json", dict(schema_version=1, streams={}))
                for _ in range(2):
                    release_metadata.promote_baseline_metadata(out, repo, stream, manifest)
                    result = json.loads(stats.read_bytes())
                    self.assertEqual(result["latest_tags"][stream], manifest["tag"])
                    for key in current:
                        self.assertEqual({other: result[key][other] for other in others}, current[key])

    def test_baseline_promotes_the_validated_bytes(self):
        for stream in compare.FLAGS:
            with self.subTest(stream=stream), tempfile.TemporaryDirectory() as td:
                repo = Path(td) / "repo"
                out, manifest = self.staged_base(Path(td), stream)
                items = out / "metadata/catalog" / f"items_{stream}.jsonl"
                staged = {out / name: Path("manifests") / manifest["tag"] / name
                          for name in ("MANIFEST.json", "SHA256SUMS.txt", "CHANGES.jsonl")}
                staged[items] = Path("catalog") / items.name
                expected = {repo / dest: source.read_bytes() for source, dest in staged.items()}

                def replace_after_read(*args, **kwargs):
                    rows = entity_index.load_item_index(*args, **kwargs)
                    for source in staged:
                        source.write_bytes(source.read_bytes() + b" ")
                    return rows

                with patch.object(release_metadata, "load_item_index", side_effect=replace_after_read) as read:
                    release_metadata.promote_baseline_metadata(out, repo, stream, manifest)
                    read.assert_called_once()
                self.assertEqual({path: path.read_bytes() for path in expected}, expected)
                pin = json.loads((repo / "catalog/releases.json").read_bytes())["streams"][stream]["base"]
                self.assertEqual(pin["manifest_sha256"], compare.digest(repo / staged[out / "MANIFEST.json"]))

    def test_baseline_rejects_unpinned_changes(self):
        for stream in compare.FLAGS:
            with self.subTest(stream=stream), tempfile.TemporaryDirectory() as td:
                repo = Path(td) / "repo"
                out, manifest = self.staged_base(Path(td), stream)
                (out / "CHANGES.jsonl").write_bytes(b"{}\n")
                self.write_sums(out)
                with self.assertRaisesRegex(ValueError, "change records"):
                    release_metadata.promote_baseline_metadata(out, repo, stream, manifest)
                self.assertFalse(repo.exists())

    def test_conflicting_baseline_pin_preserves_every_repo_file(self):
        for stream in compare.FLAGS:
            with self.subTest(stream=stream), tempfile.TemporaryDirectory() as td:
                repo = Path(td) / "repo"
                out, manifest = self.staged_base(Path(td), stream)
                archive_common.update_release_index(repo, manifest, out / "MANIFEST.json")
                before = compare.inventory(repo)
                with (out / "MANIFEST.json").open("ab") as handle:
                    handle.write(b" ")
                with self.assertRaisesRegex(ValueError, "immutable"):
                    release_metadata.promote_baseline_metadata(out, repo, stream, manifest)
                self.assertEqual(before, compare.inventory(repo), "repository changed before pin check")

    def test_control_names_disjoint_from_payloads(self):
        with tempfile.TemporaryDirectory() as td:
            _, manifest = self.staged_base(Path(td), "asr")
            for version in (1, 2):
                for item in (manifest["assets"][0], manifest["changes"]):
                    for name in ("MANIFEST.json", "SHA256SUMS.txt", "test.tar.gz", "CHANGES.jsonl"):
                        if item["name"] == name:
                            continue
                        with self.subTest(version=version, name=name, original=item["name"]), \
                                patch.dict(item, name=name), self.assertRaises(ValueError):
                            archive_common.validate_manifest(dict(manifest, schema_version=version))

    def test_checksum_conflicts_are_order_independent(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "SHA256SUMS.txt"
            for name in ("MANIFEST.json", "CHANGES.jsonl", "file with spaces.tar.gz"):
                for first, second in (("a", "b"), ("b", "a"), ("a", "A")):
                    with self.subTest(name=name, first=first, second=second):
                        path.write_bytes(f"{first * 64}  {name}\r\n\n{second * 64} *{name}\n".encode())
                        if first == second.lower():
                            self.assertEqual(restore.parse_checksums(path), {name: first * 64})
                        else:
                            with self.assertRaisesRegex(ValueError, "Conflicting checksums"):
                                restore.parse_checksums(path)

    def test_publish_rejects_conflicting_checksums_before_upload(self):
        with tempfile.TemporaryDirectory() as td:
            out, manifest = self.staged_base(Path(td), "asr")
            self.write_sums(out)
            sums = out / "SHA256SUMS.txt"
            original = sums.read_bytes()
            for name in ("MANIFEST.json", "CHANGES.jsonl", "test.tar.gz"):
                with self.subTest(name=name), self.assertRaisesRegex(ValueError, "Conflicting checksums"):
                    sums.write_bytes(b"0" * 64 + b" *" + name.encode() + b"\n" + original)
                    publish_state._verify_package(dict(tag=manifest["tag"], out_dir=out))

    def test_asset_replacement_cannot_override_manifest_with_new_sums(self):
        for name in ("CHANGES.jsonl", "test.tar.gz"):
            with self.subTest(name=name), tempfile.TemporaryDirectory() as td:
                out, manifest = self.staged_base(Path(td), "asr")
                pkg = dict(tag=manifest["tag"], out_dir=out)
                self.write_sums(out)
                publish_state._verify_package(pkg)
                (out / name).write_bytes(b"replacement")
                self.write_sums(out)
                with self.assertRaisesRegex(ValueError, "Checksum mismatch"):
                    publish_state._verify_package(pkg)

    def test_three_baseline_commands_keep_staging_and_publish_separate(self):
        for stream, module in (("asr", package_asr), ("polished", package_polished)):
            with self.subTest(stream=stream), tempfile.TemporaryDirectory() as td:
                out = Path(td)
                tag = stream + "-base-2026.01.01-2026.01.05-r2"
                common = ["--tag", tag, "--out-dir", td, "--groups", compare.GROUP]
                manifest = {"tag": tag}
                with patch.object(module, "package_" + stream, return_value=(manifest, {})) as package, \
                        patch.object(publish_state, "publish_packages") as publish:
                    args = ["script", "package", *common, "--level", "1", "--max-part-raw-mb", "0"]
                    args.append("--no-db")
                    if stream == "asr":
                        args.append("--no-json")
                    with patch.object(sys, "argv", args):
                        self.assertEqual(module.main(), 0)
                    opts = package.call_args.kwargs
                    self.assertEqual(opts["compresslevel"], 1)
                    self.assertEqual(opts["max_part_raw_mb"], 0)
                    self.assertEqual(opts["groups"], [compare.GROUP])
                    self.assertFalse(opts.get("include_db"))
                    self.assertFalse(opts.get("include_json"))
                    publish.assert_not_called()
                    package.reset_mock()
                    (out / "MANIFEST.json").write_text(json.dumps(manifest), encoding="utf8")
                    args = ["script", "publish", *common, "--skip-package", "--repo", "o/r", "--draft", "--clean"]
                    with patch.object(sys, "argv", args):
                        self.assertEqual(module.main(), 0)
                    package.assert_not_called()
                    pkg = publish.call_args.args[0][0]
                    self.assertEqual(pkg["manifest"], manifest)
                    self.assertIn("2026-01-01 ~ 2026-01-05", pkg["title"])
                    self.assertEqual(publish.call_args.args[2], "o/r")
                    self.assertEqual(publish.call_args.kwargs, {"keep_dist": False, "draft": True})

    def test_polished_metadata_only_and_path_only_edits(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            repo = root / "repo"
            (repo / "catalog").mkdir(parents=True)
            source = root / "polish"
            initial = dict(group=compare.GROUP, file_name="标题.1.txt", video_id="BV1a",
                           date=compare.DATE, title="标题", markdown="相同正文。\n")
            compare._seed_polish_workspace(source, [initial])
            index = repo / "catalog/items_polished.jsonl"
            with patch("release_metadata.release_dependency", return_value={}):
                first = polished_delta.detect_polished_delta(source, repo, root / "first")
                old = first["items"][0]["entity_record"]
                entity_index.write_item_index(index, [old])
                self.assertIsNone(polished_delta.detect_polished_delta(source, repo, root / "noop"))
                self.assertFalse(list((root / "noop/rendered").rglob("*.md")))
                self.assertFalse((root / "noop/polished.db").exists())
                for i, change in enumerate([{"file_name": "标题.2.txt"}, {"model_id": "new-model"},
                                            {"markdown": "修订正文。\n"}]):
                    with self.subTest(change=change):
                        compare._seed_polish_workspace(source, [{**initial, **change}])
                        updated = polished_delta.detect_polished_delta(source, repo, root / str(i))
                        item, = updated["items"]
                        self.assertEqual(item["operation"], "update")
                        path = item["row"]["polished_md_path"]
                        self.assertEqual(compare.digest(updated["files"][path]), item["row"]["output_sha256"])
                        if "file_name" in change:
                            self.assertTrue(path.endswith("标题.2.md"))

    def test_sparse_polished_detection_matches_full_disk_export(self):
        with tempfile.TemporaryDirectory() as td, patch("release_metadata.release_dependency", return_value={}):
            root = Path(td)
            source = root / "polish"
            videos = [dict(group=g, file_name=f"标题.{i}.txt", video_id=f"BV{3-i}", date=compare.DATE,
                           title=f"第{i}集", part_count=i + 1, markdown="正文。")
                      for g in archive_common.ALLOWED_GROUPS for i in range(4)]
            compare._seed_polish_workspace(source, videos)
            first = polished_delta.detect_polished_delta(source, root, root / "first")
            entity_index.write_item_index(root / "catalog/items_polished.jsonl",
                                          [item["entity_record"] for item in first["items"]])
            for case, changed in enumerate(({0}, {3, 5}, {1, 4, 7}, set(range(len(videos))))):
                with self.subTest(changed=changed):
                    stage = root / str(case)
                    inputs = [dict(v, markdown="修订。", model_id="123") if i in changed else v
                              for i, v in enumerate(videos)]
                    compare._seed_polish_workspace(source, inputs)
                    rows, files, _, _ = polished_delta.prepare_polished(
                        source, root, list(archive_common.ALLOWED_GROUPS), stage / "full")
                    db = stage / "full.db"
                    export_policy.export_polished_db(rows, db, archive_common.ALLOWED_GROUPS)
                    full = entity_index.build_baseline_records("polished", db, files, "")
                    delta = polished_delta.detect_polished_delta(source, root, stage / "delta")
                    self.assertFalse((stage / "delta/polished.db").exists())
                    self.assertEqual(len(delta["files"]), len(changed))
                    self.assertEqual([item["entity_record"] for item in delta["items"]],
                                     [r for r in full if r["polished_row"]["model_id"] == "123"])

    def test_unchanged_polished_documents_still_validate_every_sql_row(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / ".data").mkdir()
            (root / ".data/state.db").touch()
            for group in archive_common.ALLOWED_GROUPS:
                row = dict(source_group=group, video_id="BV1", title="title", part_count=1,
                           polished_md_path=f"data/polished/{group}/BV1.md", status="completed",
                           input_chars=1, output_chars=1, output_bytes=1, output_sha256=compare.digest(root / ".data/state.db"))
                for edit, error in (({}, sqlite3.IntegrityError), ({"video_id": "BV2", "part_count": 0}, ValueError),
                                    ({"video_id": "BV2", "model_id": "/opt/private"}, ValueError),
                                    ({"video_id": "BV2", "source_group": "other"}, ValueError),
                                    ({"video_id": "BV2", "input_chars": None}, sqlite3.IntegrityError)):
                    rows = [row, dict(row, **edit)]
                    with self.subTest(group=group, edit=edit):
                        with self.assertRaises(error):
                            export_policy.export_polished_db(rows, root / "control.db", [group])
                        with patch.object(polished_delta, "prepare_polished", return_value=(rows, {}, {}, {})):
                            with self.assertRaises(error):
                                polished_delta.detect_polished_delta(root, root, root / "scratch")
                        self.assertFalse((root / "control.db").exists())
                        self.assertFalse((root / "scratch/polished.db").exists())

    def test_legacy_polished_source_path_corrected_without_moving_markdown(self):
        # v1 tracked source_txt_path separately from the rendered file.
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / ".data").mkdir()
            (root / ".data/state.db").touch()
            for group in archive_common.ALLOWED_GROUPS:
                row = dict(source_group=group, source_txt_path="asr/a.txt", polished_md_path="polished/a.md")
                record = dict(group=group, entity_key=f"{group}:polished:a", polished_row=row,
                              files={"polished/a.md": "unchanged"}, content_sha256=entity_index.content_digest(row))
                entity_index.write_item_index(root / "catalog/items_polished.jsonl", [record])
                for path in ("asr/a.txt", "asr/corrected/a.txt", "asr/a.1.txt"):
                    with self.subTest(group=group, path=path):
                        updated = dict(row, source_txt_path=path)
                        self.assertEqual(entity_index.content_digest(updated), record["content_sha256"])
                        with patch.object(polished_delta, "prepare_polished", return_value=([updated], record["files"], None, {})), \
                             patch.object(polished_delta, "export_polished_db"), patch.object(polished_delta, "polished_database"), \
                             patch.object(polished_delta, "build_baseline_records", return_value=[dict(record, polished_row=updated)]), \
                             patch("release_metadata.release_dependency", return_value={}):
                            result = polished_delta.detect_polished_delta(root, root, root / "tmp")
                        if path == row["source_txt_path"]:
                            self.assertIsNone(result)
                        else:
                            self.assertIsNotNone(result, "missed path-only change")
                            self.assertEqual(result["items"][0]["row"], updated)


    def test_file_size_and_digest_describe_one_read(self):
        from contextlib import contextmanager
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            path = root / "目录" / "a.b.txt"
            path.parent.mkdir()
            read = open

            @contextmanager
            def change_after_close(file, mode):
                with read(file, mode) as handle:
                    yield handle
                path.write_bytes(b"replacement")

            for size in (0, 1, 65535, 65536, 65537, 131073):
                payload = b"x" * size
                path.write_bytes(payload)
                with self.subTest(size=size), patch("builtins.open", change_after_close):
                    record = entity_index.entity_record(compare.GROUP, "asr", "test", {}, [path], root)
                    self.assertEqual(path.read_bytes(), b"replacement")
                    self.assertEqual(record["files"], {"目录/a.b.txt": hashlib.sha256(payload).hexdigest()})
                    self.assertEqual(record["file_sizes"], {"目录/a.b.txt": size}, "mixed fingerprint observations")

    def test_entity_path_keys_match_pathlib_on_disk_and_in_buffer(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "files"
            paths = [root / name for name in ("plain.txt", "目录/a.b.md", "nested/part/[BV1].json")]
            for path in paths:
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(path.name.encode("utf8"))
            expected = {"data/" + path.relative_to(root).as_posix(): compare.digest(path) for path in paths}
            roots = [root, Path(str(root).swapcase())] if os.name == "nt" else [root]
            for base in roots:
                for buffer in (None, {p: p.read_bytes() for p in paths}):
                    record = entity_index.entity_record(compare.GROUP, "video", "test", {}, paths, base,
                                                        file_prefix="data/", buffer=buffer)
                    self.assertEqual(record["files"], expected)
            for base in (root.parent / "file", Path(".")):
                with self.assertRaises(ValueError):
                    entity_index.entity_record(compare.GROUP, "video", "test", {}, paths, base)

    def test_sql_scan_rejects_sensitive_values_after_repeated_strings(self):
        with closing(sqlite3.connect(":memory:")) as db:
            db.execute("CREATE TABLE public(title TEXT, amount INTEGER, raw_json TEXT)")
            db.executemany("INSERT INTO public VALUES (?, ?, NULL)", ((str(i), i) for i in range(2100)))
            db.executemany("INSERT INTO public VALUES ('repeated', 3, NULL)", [()] * 100)
            export_policy.sanitize_database(db)
            for col in ("title", "amount", "raw_json"):
                for prefix in ("", "x" * 256 + " "):
                    value = prefix + "/opt/private"
                    if col == "raw_json":
                        value = json.dumps({"nested": [value]})
                    db.execute(f"INSERT INTO public({col}) VALUES (?)", (value,))
                    with self.subTest(col=col, prefix=len(prefix)), self.assertRaises(ValueError):
                        export_policy.sanitize_database(db)
                    db.execute("DELETE FROM public WHERE rowid=last_insert_rowid()")





    def test_private_opt_paths_rejected_in_public_values(self):
        for value in ("/opt/work/file", "log /opt/app", {"comment": ["text", "/opt/archive"]}):
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, "Sensitive string"):
                export_policy.assert_public(value)
        export_policy.assert_public("https://example.com/opt/archive")








    def test_failed_database_export_preserves_previous_snapshot(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            group = compare.GROUP
            row = dict(source_group=group, video_id="BV1", title="title", part_count=1,
                       polished_md_path=f"data/polished/{group}/BV1.md", status="done", input_chars=1,
                       output_chars=1, output_bytes=1, output_sha256=hashlib.sha256(b"x").hexdigest())
            for dest in (root / "fresh.db", root / "existing.db"):
                if dest.name == "existing.db":
                    export_policy.export_polished_db([row], dest, [group])
                for mutation in ({"part_count": 0}, {"source_group": "other"}, {"title": "/opt/private"}):
                    before = compare.inventory(root)
                    with self.subTest(mutation=mutation, name=dest.name), self.assertRaises(ValueError):
                        export_policy.export_polished_db([row, dict(row, video_id="BV2", **mutation)], dest, [group])
                    self.assertEqual(compare.inventory(root), before, "failed export replaced destination")
                export_policy.export_polished_db([dict(row, title="retry")], dest, [group])
                with closing(sqlite3.connect(dest)) as db:
                    self.assertEqual(db.execute("SELECT title FROM polished_documents").fetchall(), [("retry",)])

    def test_asr_delta_matches_real_published_v1_column_shape(self):
        # Independent schema recorded in f7ef95d^ against the July 2026 public base.
        legacy = """id source_group video_id title video_rel_path video_path
            audio_path duration_sec txt_path srt_path json_path asr_status
            asr_started_at asr_finished_at asr_server_url created_at updated_at
            audio_status audio_finished_at asr_attempts asr_error asr_message
            asr_mode asr_progress asr_task_id asr_updated_at audio_error
            audio_format audio_preset audio_size_bytes audio_started_at
            video_mtime video_size_bytes""".split()
        for group in archive_common.ALLOWED_GROUPS:
            with self.subTest(group=group), tempfile.TemporaryDirectory() as td:
                root = Path(td)
                source = root / "upstream.db"
                base = root / "data/db/asr_pipeline.db"
                base.parent.mkdir(parents=True)
                dest = base.parent / "deltas/asr_compat.db"
                with closing(sqlite3.connect(base)) as db, db:
                    db.execute("CREATE TABLE media_items(id INTEGER PRIMARY KEY," +
                               ",".join(name + " TEXT" for name in legacy[1:]) + ")")
                    db.execute("INSERT INTO media_items(source_group,video_id,title) VALUES (?,'BV1','old')", (group,))
                with closing(sqlite3.connect(source)) as db, db:
                    db.execute("CREATE TABLE media_items(source_group,video_id,title,asr_error,asr_message,"
                               "asr_task_id,audio_error,private_new_column)")
                    db.execute("INSERT INTO media_items VALUES (?, 'BV1', 'new', ?, ?, ?, ?, ?)",
                               (group,) + ("/opt/private",) * 5)
                report = export_policy.export_asr_db(source, dest, root, [group])
                self.assertIn("private_new_column", report["excluded_columns"])
                with closing(sqlite3.connect(dest)) as db:
                    self.assertEqual({r[1] for r in db.execute("PRAGMA table_info(media_items)")}, set(legacy))
                for _ in range(2):
                    restore.merge_delta_sqlite_db(dest.relative_to(root).as_posix(), root, "asr")
                    with closing(sqlite3.connect(base)) as db:
                        actual = db.execute("SELECT source_group,video_id,title,asr_error,asr_message,"
                                            "asr_task_id,audio_error FROM media_items").fetchall()
                        self.assertEqual(actual, [(group, "BV1", "new", None, None, None, None)])

    def test_parallel_snapshots_match_serial_across_hash_block_boundaries(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            db = root / "source.db"
            with closing(sqlite3.connect(db)) as con:
                con.execute("CREATE TABLE t(i)")
            paths = {}
            for i in range(67):
                path = root / f"{i}.txt"
                path.write_bytes(bytes([65+i%26]) * (0, 1, 65535, 65536, 65537)[i%5])
                paths[f"data/polished_raw/{compare.GROUP}/{path.name}"] = path
            for name in ("sample", "polished_state"):
                expected = None
                for overlap in (None, name):
                    target = root / f"{name}-{overlap}"
                    buffer = {}
                    snapshot = source_snapshot.create_snapshot({name: db}, paths, target, buffer=buffer,
                                                               overlap_db=overlap)
                    self.assertEqual(list(snapshot.files), list(paths))
                    self.assertEqual(list(buffer), list(snapshot.files.values()))
                    actual = snapshot.public_metadata(), list(buffer.values())
                    if expected is not None:
                        self.assertEqual(actual, expected)
                    expected = actual

    def test_polished_paths_unique_after_extension_and_case_normalization(self):
        from test_polished import _seed_polish_workspace

        groups = list(archive_common.ALLOWED_GROUPS)
        for suffix in ("txt", "md"):
            for strict, parallel in ((True, False), (False, False), (False, True)):
                with tempfile.TemporaryDirectory() as td:
                    root = Path(td)
                    videos = [dict(group=groups[0], video_id=f"BV{i}", date="2020-01-01", title=name,
                                   markdown=f"正文 {i}", file_name=f"{i}/{name}")
                              for i, name in enumerate(("Part.1.txt", f"part.1.{suffix}"))]
                    _seed_polish_workspace(root, videos)
                    with self.assertRaisesRegex(ValueError, "Duplicate rendered markdown path"):
                        if strict:
                            polished_export.prepare_polished(root, root, groups, root / "base")
                        else:
                            with patch("release_metadata.release_dependency", return_value={}):
                                polished_delta.detect_polished_delta(root, root, root / "delta", parallel=parallel)

                    # Names are scoped to a creator. Both bodies must survive in separate directories.
                    videos[1]["group"] = groups[1]
                    _seed_polish_workspace(root, videos)
                    rows, files, _, _ = polished_export.prepare_polished(root, root, groups, root / "distinct",
                                                                        strict=strict, parallel=parallel)
                    self.assertEqual(len(rows), 2)
                    for i, group in enumerate(groups):
                        path = files[f"data/polished/{group}/{'Part' if i == 0 else 'part'}.1.md"]
                        self.assertIn(f"正文 {i}", path.read_text("utf8"))

    def test_polished_parallel_recheck_matches_serial_and_blocks_unstable_inputs(self):
        from threading import Barrier, Lock, get_ident

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            compare.seed(root, [f"BV{i}" for i in range(17)], [], 1)
            folder = (root / "polished").resolve()
            digest = source_snapshot.sha256_file
            first = next(folder.rglob("*.md"))

            def detect(name, parallel):
                with patch("release_metadata.release_dependency", return_value={}):
                    return polished_delta.detect_polished_delta(folder, root, root / name, parallel=parallel)

            serial = detect("serial", False)
            for fault in (False, True):
                ready = Barrier(4, timeout=10)
                lock, threads, checked = Lock(), set(), []

                def verify(path):
                    if path.suffix == ".md":
                        with lock:
                            wait = get_ident() not in threads
                            threads.add(get_ident())
                            checked.append(path)
                        if wait:
                            ready.wait()
                        if fault and path == first:
                            info = path.stat()
                            path.write_bytes(path.read_bytes().replace("初稿".encode(), "后稿".encode()))
                            os.utime(path, ns=(info.st_atime_ns, info.st_mtime_ns))
                    return digest(path)

                with patch.object(source_snapshot, "sha256_file", verify):
                    if fault:
                        with self.assertRaisesRegex(RuntimeError, "File changed"):
                            detect("interrupted", True)
                        self.assertFalse((root / "interrupted/rendered").exists())
                    else:
                        result = detect("parallel", True)
                        self.assertCountEqual(checked, folder.rglob("*.md"))
                        for key in ("items", "source_snapshot", "groups", "date_start", "date_end"):
                            self.assertEqual(result[key], serial[key])
                        self.assertEqual({k: digest(v) for k, v in serial["files"].items()},
                                         {k: digest(v) for k, v in result["files"].items()})
                self.assertEqual(len(threads), 4)

    def test_parallel_recheck_hashes_every_batch_and_joins_on_failure(self):
        from threading import Barrier, Lock, get_ident

        digest = source_snapshot.sha256_file
        for fault in ("none", "replace", "read"):
            with self.subTest(fault=fault), tempfile.TemporaryDirectory() as td:
                root = Path(td)
                db = root / "archive.db"
                with closing(sqlite3.connect(db)) as con:
                    con.execute("CREATE TABLE items(id INTEGER)")
                paths = {f"archive/downloads/bilibili/{compare.GROUP}/{i}.txt": root / f"{i}.txt"
                         for i in range(17)}
                for p in paths.values():
                    p.write_bytes(b"aa")
                ready, lock = Barrier(4, timeout=10), Lock()
                reads, finished, threads = [], [], set()
                buffer = {}

                def check(path):
                    if path not in paths.values():
                        return digest(path)
                    with lock:
                        first = get_ident() not in threads
                        threads.add(get_ident())
                        reads.append(path)
                    try:
                        if first:
                            ready.wait()
                        if path.name == "3.txt" and fault == "read":
                            raise OSError("recheck read failed")
                        if path.name == "16.txt" and fault == "replace":
                            before = path.stat()
                            path.write_bytes(b"bb")
                            os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))
                        return digest(path)
                    finally:
                        with lock:
                            finished.append(path)

                def run():
                    return source_snapshot.create_snapshot({"sample": db}, paths, root / "inputs",
                                                           buffer=buffer, overlap_db="sample")

                with patch.object(source_snapshot, "sha256_file", check):
                    if fault == "none":
                        snap = run()
                        self.assertCountEqual(reads, paths.values())
                        self.assertEqual(set(buffer), set(snap.files.values()))
                    else:
                        error = OSError if fault == "read" else RuntimeError
                        with self.assertRaisesRegex(error, "recheck read failed|File changed"):
                            run()
                        self.assertFalse(buffer)
                self.assertEqual(len(threads), 4)
                self.assertCountEqual(reads, finished)

    def test_parallel_snapshot_joins_both_inputs_before_recheck(self):
        from threading import Barrier, Event

        connect = sqlite3.connect
        sanitize = source_snapshot.sanitized_bytes
        for fault in ("none", "replace", "backup", "file", "link"):
            with self.subTest(fault=fault), tempfile.TemporaryDirectory() as td:
                root = Path(td)
                source, db = root / "sample.txt", root / "source.db"
                key = "data/raw/bili/bili_23191782/sample.txt"
                source.write_bytes(b"aaaa")
                original = source.stat()
                with closing(connect(db)) as con:
                    con.execute("CREATE TABLE items(id INTEGER)")
                copied, backed_up, released = Barrier(2, timeout=10), Event(), Event()

                class Database(sqlite3.Connection):
                    def backup(self, destination):
                        copied.wait()
                        try:
                            if fault == "backup":
                                raise RuntimeError("backup error")
                            super().backup(destination)
                            if fault == "replace":
                                replacement = root / "other.txt"
                                replacement.write_bytes(b"bbbb")
                                os.utime(replacement, ns=(original.st_atime_ns, original.st_mtime_ns))
                                replacement.replace(source)
                        finally:
                            backed_up.set()

                def worker(path, raw):
                    try:
                        data = sanitize(path, raw)
                        copied.wait()
                        self.assertTrue(backed_up.wait(10))
                        if fault == "file":
                            raise ValueError("file error")
                        return data
                    finally:
                        released.set()

                def discover():
                    if backed_up.is_set():
                        self.assertTrue(released.is_set())
                    return {key: source}

                def snapshot():
                    return source_snapshot.create_snapshot({"sample": db}, discover, root / "inputs",
                                                           buffer=buffer, overlap_db="sample")

                buffer = {}
                symlink = Path.is_symlink
                with patch.object(sqlite3, "connect", lambda *a, **kw: connect(*a, factory=Database, **kw)), \
                        patch.object(source_snapshot, "sanitized_bytes", worker), \
                        patch.object(Path, "is_symlink", lambda p: (fault == "link" and p == source and
                                                                  backed_up.is_set()) or symlink(p)):
                    if fault == "none":
                        result = snapshot()
                        self.assertEqual(buffer[result.files[key]], b"aaaa")
                        self.assertEqual(result.metadata["databases"]["sample"]["sha256"],
                                         compare.digest(result.databases["sample"]))
                    else:
                        expected = fault + " error" if fault in ("backup", "file") else "File changed"
                        with self.assertRaisesRegex((RuntimeError, ValueError), expected):
                            snapshot()
                        self.assertEqual(buffer, {})
                    self.assertTrue(released.is_set())

    def test_snapshot_rejects_same_size_and_mtime_mutations(self):
        for suffix, initial, replacement in (("md", b"aaaa", b"bbbb"), ("png", b"\0a", b"\0b"),
                                              ("json", b'{"cookie":1}', b'{"cookie":2}')):
            with self.subTest(suffix=suffix), tempfile.TemporaryDirectory() as td:
                root = Path(td)
                src = root / ("data." + suffix)
                src.write_bytes(initial)
                info = src.stat()
                original = Path.write_bytes

                def mutate(path, data):
                    size = original(path, data)
                    original(src, replacement)
                    os.utime(src, ns=(info.st_atime_ns, info.st_mtime_ns))
                    return size

                with patch.object(Path, "write_bytes", mutate), self.assertRaisesRegex(RuntimeError, "File changed"):
                    source_snapshot.create_snapshot({}, {src.name: src}, root / "inputs")
                self.assertEqual(src.stat().st_mtime_ns, info.st_mtime_ns)

    def test_snapshot_rejects_database_commits(self):
        for mode in ("WAL", "DELETE"):
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as td:
                root = Path(td)
                path = root / "source.db"
                src = root / "sample.txt"
                src.write_text("public", encoding="utf8")
                with closing(sqlite3.connect(path)) as writer:
                    self.assertEqual(writer.execute("PRAGMA journal_mode=" + mode).fetchone()[0].upper(), mode)
                    writer.execute("CREATE TABLE items(id INTEGER PRIMARY KEY)")
                    original = Path.write_bytes

                    def commit(target, data):
                        size = original(target, data)
                        with writer:
                            writer.execute("INSERT INTO items DEFAULT VALUES")
                        return size

                    with patch.object(Path, "write_bytes", commit), self.assertRaisesRegex(RuntimeError, "Database changed"):
                        source_snapshot.create_snapshot({"main": path}, {src.name: src}, root / "inputs")
                    retry = source_snapshot.create_snapshot({"main": path}, {src.name: src}, root / "inputs")
                    with closing(sqlite3.connect(retry.databases["main"])) as db:
                        self.assertEqual(db.execute("SELECT id FROM items").fetchall(), [(1,)])

    def test_buffered_inputs_rechecked_before_return(self):
        import polished_export

        for stream in ("polished",):
            with self.subTest(stream=stream), tempfile.TemporaryDirectory() as td:
                root = Path(td)
                compare.seed(root, ["BV1", "BV2"], [], 1)
                folder = root / stream
                src = next(folder.rglob("*.md"))
                old = src.stat()
                sanitize = export_policy.sanitized_bytes
                changed = []

                def replace(path, raw):
                    data = sanitize(path, raw)
                    if path.samefile(src):
                        changed.append(src)
                        src.write_bytes(raw.replace("初稿".encode(), "后稿".encode()))
                        self.assertNotEqual(src.read_bytes(), raw)
                        os.utime(src, ns=(old.st_atime_ns, old.st_mtime_ns))
                    return data

                with patch.object(source_snapshot, "sanitized_bytes", replace), self.assertRaisesRegex(
                        RuntimeError, "File changed"):
                    polished_export.prepare_polished(folder, root, [compare.GROUP], root / "polish")
                self.assertEqual(changed, [src])
                self.assertEqual(src.stat().st_size, old.st_size)
                self.assertEqual(src.stat().st_mtime_ns, old.st_mtime_ns)

    def test_snapshot_lock_covers_backup_file_copy_and_recheck(self):
        from contextlib import contextmanager
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            db, src = root / "state.db", root / "a.txt"
            with closing(sqlite3.connect(db)) as writer:
                writer.execute("CREATE TABLE items(id INTEGER PRIMARY KEY)")
            src.write_bytes(b"public")
            events = []
            original_open = io.open

            @contextmanager
            def lock():
                events.append("lock")
                try:
                    yield
                finally:
                    events.append("unlock")

            def observe(path, *args, **kwargs):
                handle = original_open(path, *args, **kwargs)
                if path == src:
                    read = handle.read

                    def checked_read(*args):
                        data = read(*args)
                        if data:
                            self.assertTrue((root / "inputs/db/state.db").is_file())
                            self.assertEqual(data, b"public")
                            events.append("read")
                        return data

                    handle.read = checked_read
                return handle

            def discover():
                events.append("discover")
                return {"a.txt": src}

            with patch.object(Path, "open", observe), patch("builtins.open", observe):
                result = source_snapshot.create_snapshot({"state": db}, discover, root / "inputs", lock())
            self.assertEqual(events, ["lock", "discover", "read", "discover", "read", "unlock"])
            self.assertNotIn("consistency", result.public_metadata())

    def test_snapshot_observes_file_set_under_lock(self):
        from contextlib import contextmanager
        for operation in ("add", "delete", "replace", "stable"):
            with self.subTest(operation=operation), tempfile.TemporaryDirectory() as td:
                root = Path(td)
                a, b = root / "a.txt", root / "b.txt"
                for path in (a, b):
                    path.write_bytes(b"same")
                calls = []
                locked = []

                @contextmanager
                def lock():
                    locked.append(True)
                    try:
                        yield
                    finally:
                        locked.pop()

                def discover():
                    self.assertTrue(locked)
                    calls.append(1)
                    if len(calls) == 1:
                        return {"a.txt": a}
                    return {"add": {"a.txt": a, "b.txt": b}, "delete": {},
                            "replace": {"a.txt": b}, "stable": {"a.txt": a}}[operation]

                if operation == "stable":
                    result = source_snapshot.create_snapshot({}, discover, root / "inputs", lock())
                    self.assertEqual(len(calls), 2, "missing second discovery")
                    self.assertEqual(result.metadata["consistency"], "shared-lock")
                else:
                    with self.assertRaisesRegex(RuntimeError, "file set changed"):
                        source_snapshot.create_snapshot({}, discover, root / "inputs", lock())
                self.assertFalse(locked)

    def test_interrupted_input_staging_retries_preserving_evidence(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            dest = root / "inputs"
            dest.mkdir()
            (dest / "interrupted.txt").write_bytes(b"evidence")
            source_snapshot.create_snapshot({}, {}, dest)
            self.assertEqual([p.read_bytes() for p in root.glob("inputs.previous-*/interrupted.txt")],
                             [b"evidence"], "lost interrupted evidence")
            with self.assertRaises(FileExistsError):
                source_snapshot.create_snapshot({}, {}, root)

    def test_snapshot_copies_and_sanitizes_fixed_inputs(self):
        for bad in ("movie.mp4", "unknown.exe", "../file.txt", "C:/file.txt", "cookies.txt", ".env.json"):
            with self.subTest(path=bad), self.assertRaises(ValueError):
                export_policy.validate_file_path(bad)
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            source = root / "metadata.json"
            source.write_text('{"cookie":"removed","text":"public"}', encoding="utf8")
            files = {"data/public.json": source}
            for suffix in archive_common.IMAGE_EXTENSIONS:
                image = root / ("image" + suffix)
                image.write_bytes(bytes(range(256)))
                files["data/" + image.name] = image
            snapshot = source_snapshot.create_snapshot({}, files, root / "snapshot")
            self.assertEqual(snapshot.metadata["consistency"], "verified-observation")
            for path in files.values():
                path.write_bytes(b"changed")
            self.assertNotIn(str(root), json.dumps(snapshot.metadata))
            self.assertEqual(set(snapshot.files), set(files))
            for key, path in snapshot.files.items():
                data = path.read_bytes()
                if key.endswith(".json"):
                    self.assertEqual(json.loads(data), {"text": "public"})
                else:
                    self.assertEqual(data, bytes(range(256)))
                self.assertEqual(snapshot.metadata["files"][key],
                                 dict(bytes=len(data), sha256=hashlib.sha256(data).hexdigest()))

    def test_prose_backslashes_distinct_from_network_paths(self):
        for prefix in ("艺术", "chapter", "1"):
            for word in ("宇宙", "notes"):
                export_policy.assert_public(prefix + "\\\\" + word + "\\后续")
        for host in ("nas", "files-1", "db.example"):
            with self.assertRaisesRegex(ValueError, "Sensitive string"):
                export_policy.assert_public(f"文档 \\\\{host}\\share\\text.txt")

    def test_url_placeholders_distinct_from_internal_hosts(self):
        for scheme in ("http", "https"):
            for host in ("caddy监听的域名", "示例"):
                for port in ("", ":监听端口"):
                    export_policy.assert_public(f"{scheme}://{host}{port}/路径")
            for host in ("intranet", "intranet:8080", "api.internal"):
                with self.assertRaisesRegex(ValueError, "Private URL"):
                    export_policy.assert_public(f"{scheme}://{host}/api")

    def test_sql_json_escapes_do_not_create_network_paths(self):
        with closing(sqlite3.connect(":memory:")) as db:
            db.execute("CREATE TABLE videos(raw_json TEXT)")
            for host in ("a", "server-1"):
                for sep in ("\n", "\t", "\r"):
                    text = "\\" + host + sep + "notes"
                    payload = {"items": [{"title": text, "cookie": "remove"}]}
                    db.execute("DELETE FROM videos")
                    db.execute("INSERT INTO videos VALUES (?)", (json.dumps(payload),))
                    export_policy.sanitize_database(db)
                    actual = json.loads(db.execute("SELECT raw_json FROM videos").fetchone()[0])
                    self.assertEqual(actual, {"items": [{"title": text}]})

    def test_private_url_spelling_does_not_change_export_decision(self):
        for scheme in ("http", "HTTPS", "HtTp"):
            for host in ("LocalHost", "localhost.", "api.localhost", "api.internal.", "127.0.0.1", "[::1]"):
                for port in ("", ":8000", ":invalid"):
                    with self.subTest(scheme=scheme, host=host, port=port), self.assertRaisesRegex(ValueError, "Private URL"):
                        export_policy.assert_public({"items": [f"{scheme}://{host}{port}/file"]})
            for host in ("example.org", "localhost.example.org", "example.org."):
                export_policy.assert_public(f"{scheme}://{host}/localhost")

    def test_sanitize_database_handles_escaped_backslashes_in_json(self):
        with closing(sqlite3.connect(":memory:")) as db:
            db.execute("CREATE TABLE videos(title TEXT, raw_json TEXT)")
            for text in (r"草根\学院\遗老派", "https://www.bilibili.com/video/BVsample",
                         "http://caddy监听的域名:caddy监听的端口;", "chosenecho/weimingzi_archive", "人生的维度和艺术\\\\宇宙这两个维度\n后续"):
                db.execute("DELETE FROM videos")
                db.execute("INSERT INTO videos VALUES (?,?)", (text, json.dumps(dict(title=text, cookie="secret"))))
                export_policy.sanitize_database(db)
                title, payload = db.execute("SELECT * FROM videos").fetchone()
                self.assertEqual((title, json.loads(payload)), (text, {"title": text}))
            for sensitive in (r"\\fileserver\share\secret.txt", "http://intranet:8080/api", r"C:\private\data"):
                for column in ("title", "raw_json"):
                    db.execute("DELETE FROM videos")
                    value = sensitive if column == "title" else json.dumps({"nested": [sensitive]})
                    db.execute(f"INSERT INTO videos({column}) VALUES (?)", (value,))
                    with self.subTest(column=column, sensitive=sensitive), self.assertRaises(ValueError):
                        export_policy.sanitize_database(db)

    def test_invalid_sql_values_do_not_replace_last_good_export(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            source, dest = root / "source.db", root / "export.db"
            groups = [compare.GROUP]
            with closing(sqlite3.connect(source)) as db:
                db.execute("CREATE TABLE media_items(source_group,video_id,title)")
                for title in ("ok", "/opt/private", "https://private.modal.run", "retry"):
                    with db:
                        db.execute("DELETE FROM media_items")
                        db.execute("INSERT INTO media_items VALUES (?, 'BV1', ?)", (compare.GROUP, title))
                    if title in ("ok", "retry"):
                        export_policy.export_asr_db(source, dest, root, groups)
                        with closing(sqlite3.connect(dest)) as check:
                            self.assertEqual(check.execute("SELECT title FROM media_items").fetchall(), [(title,)])
                    else:
                        before = compare.inventory(root)
                        with self.assertRaises(ValueError):
                            export_policy.export_asr_db(source, dest, root, groups)
                        self.assertEqual(compare.inventory(root), before, "failed export replaced destination")





    def test_shared_path_cleanup_after_last_reference(self):
        for stream, table, column, db_name in (
            ("asr", "media_items", "txt_path", "asr_pipeline.db"),
            ("polished", "polished_documents", "polished_md_path", "polished.db"),
        ):
            with self.subTest(stream=stream), tempfile.TemporaryDirectory() as td:
                root = Path(td)
                folder = root / "data/db"
                folder.mkdir(parents=True)
                old = "data/标题.1.txt"
                (root / old).touch()

                def create(path, mapping):
                    with closing(sqlite3.connect(path)) as conn:
                        conn.execute(f"CREATE TABLE {table}(id INTEGER PRIMARY KEY, source_group, "
                                     f"video_id, video_path, {column})")
                        conn.executemany(f"INSERT INTO {table} VALUES (NULL, ?, ?, '', ?)",
                                         [(compare.GROUP, k, v) for k, v in mapping.items()])
                        conn.commit()

                model = {f"BV19h411Y7bv_p{i}": old for i in (1, 2, 3)}
                create(folder / db_name, model)
                for vid in ("BV19h411Y7bv_p2", "BV19h411Y7bv_p1", "BV19h411Y7bv_p3"):
                    new = f"data/标题.1.2 [{vid}].txt"
                    (root / new).touch()
                    model[vid] = new
                    create(folder / (vid + ".db"), {vid: new})
                    for _ in range(2):
                        restore.merge_delta_sqlite_db(f"data/db/{vid}.db", root, stream)
                        self.assertEqual((root / old).exists(), old in model.values())
                        self.assertTrue(all((root / path).is_file() for path in model.values()))
                        with closing(sqlite3.connect(folder / db_name)) as db:
                            self.assertEqual(sorted(db.execute(f"SELECT video_id,{column} FROM {table}")),
                                             sorted(model.items()))

    def test_cleanup_cannot_remove_database_or_foreign_stream(self):
        for stream, table, column, base, foreign in (
            ("asr", "media_items", "txt_path", "asr_pipeline.db", "polished"),
            ("polished", "polished_documents", "polished_md_path", "polished.db", "transcripts"),
        ):
            with self.subTest(stream=stream), tempfile.TemporaryDirectory() as td:
                root = Path(td)
                refs = ["data/db/keep.db", f"data/archive/bilibili/{compare.GROUP}/keep.txt",
                        f"data/{foreign}/{compare.GROUP}/keep.txt"]
                for ref in refs:
                    (root / ref).parent.mkdir(parents=True, exist_ok=True)
                    (root / ref).write_bytes(b"keep")
                for name in (base, "delta.db"):
                    with closing(sqlite3.connect(root / "data/db" / name)) as db, db:
                        db.execute(f"CREATE TABLE {table}(source_group,video_id,video_path,{column})")
                        db.executemany(f"INSERT INTO {table} VALUES (?,?,'',?)",
                                       ((compare.GROUP, str(i), ref if name == base else "data/new.txt")
                                        for i, ref in enumerate(refs)))
                restore.merge_delta_sqlite_db("data/db/delta.db", root, stream)
                for ref in refs:
                    self.assertTrue((root / ref).is_file(), "removed unrelated restore file")

    def test_cleanup_preserves_equivalent_shared_paths(self):
        for alias in ("data/./shared.txt", "data//shared.txt", r"data\.\shared.txt"):
            with self.subTest(alias=alias), tempfile.TemporaryDirectory() as td:
                root = Path(td)
                folder = root / "data/db"
                folder.mkdir(parents=True)
                shared = root / "data/shared.txt"
                shared.write_bytes(b"still used")
                for name, mapping in (("asr_pipeline.db", [("1", "data/shared.txt"), ("2", alias)]),
                                      ("first.db", [("1", "data/first.txt")]), ("last.db", [("2", "data/last.txt")])):
                    with closing(sqlite3.connect(folder / name)) as db, db:
                        db.execute("CREATE TABLE media_items(source_group,video_id,video_path,txt_path)")
                        db.executemany("INSERT INTO media_items VALUES (?,?,'',?)",
                                       ((compare.GROUP, key, path) for key, path in mapping))
                restore.merge_delta_sqlite_db("data/db/first.db", root, "asr")
                self.assertTrue(shared.is_file(), "deleted aliased shared path")
                restore.merge_delta_sqlite_db("data/db/last.db", root, "asr")
                self.assertFalse(shared.exists())








    def test_remote_index_pins_backfills_and_resets_between_selections(self):
        streams = {}
        for stream in ("polished", "asr"):
            base = f"{stream}-base-2026.01.01-2026.01.05"
            delta = f"{stream}-delta-2020.01.01-2020.01.02"
            streams[stream] = dict(base=dict(tag=base, manifest_sha256="a" * 64),
                                   deltas=[dict(tag=delta, base_tag=base, parent_tag=base,
                                                sequence=1, manifest_sha256="b" * 64)])
        index = dict(schema_version=1, streams=streams)
        payload = dict(encoding="base64", content=base64.b64encode(json.dumps(index).encode()).decode())
        with patch.dict(restore.MANIFEST_PINS), patch.dict(restore.RELEASE_ENTRIES), \
                patch.object(restore, "fetch_json_with_retry", return_value=payload) as fetch:
            for selection in (list(streams), ["asr"], ["polished"]):
                for include in (True, False):
                    entries = [(stream, entry) for stream in selection
                               for entry in [streams[stream]["base"]] + (streams[stream]["deltas"] if include else [])]
                    actual = restore.resolve_latest_tags_by_module("o/r", selection, include)
                    fetch.assert_called_with("https://api.github.com/repos/o/r/contents/catalog/releases.json")
                    self.assertEqual(actual, [(s, e["tag"]) for s, e in entries])
                    self.assertEqual(restore.MANIFEST_PINS, {e["tag"]: e["manifest_sha256"] for _, e in entries})
                    self.assertEqual(restore.RELEASE_ENTRIES, {e["tag"]: e for _, e in entries})

    @staticmethod
    def historical_chains():
        return [
            ["asr-base-2017.12.14-2026.07.17", "asr-delta-2026.08.02-2026.11.26",
             "asr-delta-2021.01.22-2024.09.30"],
            ["polished-base-2017.12.14-2026.11.26", "polished-delta-2021.01.22-2024.09.30"],
        ]

    def test_initial_index_preserves_declared_chain(self):
        for base, delta, *_ in self.historical_chains():
            stream = base.split("-")[0]
            with tempfile.TemporaryDirectory() as td:
                root = Path(td)
                archive_common.atomic_write_json(root / "catalog/stats.json", dict(
                    latest_tags={stream: base}, delta_tags={stream: [delta]}))
                for tag in (base, delta):
                    path = Path("manifests") / tag / "MANIFEST.json"
                    archive_common.atomic_write_json(root / path, json.loads((ROOT / path).read_bytes()))
                original = json.loads((root / path).read_bytes())
                declared = dict(original, parent_tag=base, sequence=1)
                for valid in (original, declared):
                    archive_common.atomic_write_json(root / path, valid)
                    entry = archive_common._initial_index(root)["streams"][stream]["deltas"][0]
                    self.assertEqual(entry, dict(tag=delta, base_tag=base, parent_tag=base, sequence=1,
                                                 manifest_sha256=compare.digest(root / path)))
                for field, value in (("tag", delta + "-r2"), ("parent_tag", base + "-r2"), ("sequence", 2)):
                    with self.subTest(stream=stream, field=field):
                        archive_common.atomic_write_json(root / path, dict(declared, **{field: value}))
                        with self.assertRaises(ValueError):
                            archive_common._initial_index(root)

    def test_index_file_roundtrip_and_idempotent_history(self):
        chains = self.historical_chains()
        for order in (chains, chains[::-1]):
            with tempfile.TemporaryDirectory() as td:
                root = Path(td)
                index = root / "catalog/releases.json"
                expected = {"schema_version": 1, "streams": {}}
                for chain in order:
                    stream = chain[0].split("-")[0]
                    entries = expected["streams"][stream] = {"deltas": []}
                    for n, tag in enumerate(chain):
                        path = ROOT / "manifests" / tag / "MANIFEST.json"
                        entry = dict(tag=tag, manifest_sha256=hashlib.sha256(path.read_bytes()).hexdigest())
                        if n:
                            entries["deltas"].append(dict(entry, sequence=n, base_tag=chain[0], parent_tag=chain[n-1]))
                        else:
                            entries["base"] = entry
                        archive_common.update_release_index(root, json.loads(path.read_bytes()), path)
                        self.assertEqual(archive_common.load_release_index(index), expected)
                    before = index.read_bytes()
                    for tag in reversed(chain):
                        path = ROOT / "manifests" / tag / "MANIFEST.json"
                        self.assertEqual(archive_common.update_release_index(root, json.loads(path.read_bytes()), path),
                                         expected)
                        self.assertEqual(index.read_bytes(), before)
                    changed = dict(json.loads((ROOT / "manifests" / chain[-1] / "MANIFEST.json").read_bytes()),
                                   sequence=len(chain))
                    path = root / "MANIFEST.json"
                    archive_common.atomic_write_json(path, changed)
                    with self.assertRaises(ValueError):
                        archive_common.update_release_index(root, changed, path)
                    self.assertEqual(index.read_bytes(), before)

    def test_manifest_rejects_bad_asset_contracts_and_names(self):
        path = ROOT / "manifests/asr-delta-2021.01.22-2024.09.30/MANIFEST.json"
        manifest = json.loads(path.read_bytes())
        archive_common.validate_manifest(manifest)
        for field, invalid in (("name", "C:asset.tar.gz"), ("name", "bad\x00.tar.gz"), ("module", "archive"),
                               ("tier", "other"), ("kind", "other"), ("archive_bytes", 2 * 1024 ** 3),
                               ("group", "other")):
            with self.subTest(field=field), patch.dict(manifest["assets"][0], {field: invalid}), \
                    self.assertRaises(ValueError):
                archive_common.validate_manifest(manifest)

        for field, invalid in (("total_archive_bytes", 999), ("changes", None), ("changes", []), ("changes", ""),
                               ("schema_version", 3), ("parent_tag", None), ("sequence", 0)):
            with self.subTest(field=field, invalid=invalid), self.assertRaises(ValueError):
                archive_common.validate_manifest({**manifest, field: invalid})

    def test_fallback_restores_historical_asr_backfill_after_v1(self):
        tags = ["asr-base-2017.12.14-2026.07.17", "asr-delta-2026.08.02-2026.11.26",
                "asr-delta-2021.01.22-2024.09.30"]
        manifests = {tag: archive_common.validate_manifest(json.loads(
            (ROOT / "manifests" / tag / "MANIFEST.json").read_bytes())) for tag in tags}
        for order in (tags, tags[::-1], tags[1:] + tags[:1]):
            listing = [{"tag_name": t} for t in order]
            with self.subTest(order=order), patch.dict(restore.MANIFEST_PINS), patch.dict(restore.RELEASE_ENTRIES), \
                    patch.object(restore, "fetch_remote_index", return_value=None), \
                    patch.object(restore, "fetch_json_with_retry", return_value=listing), \
                    patch.object(restore, "fetch_release_manifest", side_effect=lambda _, t: manifests[t]):
                actual = restore.resolve_latest_tags_by_module("o/r", ["asr"])
                self.assertEqual(actual, [("asr", t) for t in tags])
                for position, tag in enumerate(tags[1:], 1):
                    self.assertEqual(restore.RELEASE_ENTRIES[tag]["sequence"], position)
                    self.assertEqual(restore.RELEASE_ENTRIES[tag]["parent_tag"], tags[position - 1])
                for mutation in ({"parent_tag": tags[0]}, {"sequence": 3}, {"sequence": 1}):
                    with patch.dict(manifests[tags[2]], mutation), self.assertRaises(RuntimeError):
                        restore.resolve_latest_tags_by_module("o/r", ["asr"])
                with patch.dict(manifests[tags[2]], {**manifests[tags[1]], "tag": tags[2]}, clear=True), \
                        self.assertRaises(RuntimeError):
                    restore.resolve_latest_tags_by_module("o/r", ["asr"])

    def test_fallback_rejects_wrong_manifest_tag(self):
        for stream in ("polished", "asr"):
            base = f"{stream}-base-2026.01.01-2026.01.02"
            tag = f"{stream}-delta-2026.01.03-2026.01.04"
            listing = [{"tag_name": base}, {"tag_name": tag}]
            entry = dict(tag=tag, base_tag=base, release_type="delta", assets=[], modules=[stream])
            with self.subTest(stream=stream), patch.dict(restore.MANIFEST_PINS), patch.dict(restore.RELEASE_ENTRIES), \
                    patch.object(restore, "fetch_remote_index", return_value=None), \
                    patch.object(restore, "fetch_json_with_retry", return_value=listing), \
                    patch.object(restore, "fetch_release_manifest", return_value=entry):
                self.assertEqual(restore.resolve_latest_tags_by_module("o/r", [stream]), [(stream, base), (stream, tag)])
                entry["tag"] = tag + "-r2"
                with self.assertRaisesRegex(RuntimeError, "Manifest tag mismatch"):
                    restore.resolve_latest_tags_by_module("o/r", [stream])

    def test_release_fallback_paginates_and_orders_dependencies(self):
        for stream in ("polished", "asr"):
            base = f"{stream}-base-2026.01.01-2026.01.02"
            for count in (0, 1, 49, 50, 51, 100):
                tags = [base] + [f"{stream}-delta-2026.01.03-2026.01.04-r{i}" for i in range(1, count + 1)]
                controls = {tag: dict(tag=tag, sequence=i, base_tag=base, parent_tag=tags[i - 1])
                            for i, tag in enumerate(tags) if i}
                listing = [dict(tag_name=base + "-r2", draft=True),
                           dict(tag_name=base + "-r3", prerelease=True)]
                listing.extend(dict(tag_name=tag) for tag in reversed(tags))

                def page(url):
                    offset = (int(url.split("=")[-1]) - 1) * 50
                    return listing[offset:offset + 50]

                with self.subTest(stream=stream, count=count), patch.dict(restore.MANIFEST_PINS), \
                        patch.dict(restore.RELEASE_ENTRIES), patch.object(restore, "fetch_remote_index", return_value=None), \
                        patch.object(restore, "fetch_json_with_retry", side_effect=page), \
                        patch.object(restore, "fetch_release_manifest", side_effect=lambda _, tag: controls[tag]):
                    resolve = restore.resolve_latest_tags_by_module
                    self.assertEqual(resolve("o/r", [stream], False), [(stream, base)])
                    self.assertEqual(resolve("o/r", [stream]), [(stream, t) for t in tags])
                    if count:
                        for field in ("base_tag", "parent_tag", "sequence"):
                            with patch.dict(controls[tags[-1]], {field: 0 if field == "sequence" else None}):
                                with self.assertRaises(RuntimeError):
                                    resolve("o/r", [stream])

    def test_nested_sanitization_and_json_fingerprints(self):
        for depth in range(6):
            for wrapper in (" ", "\n", "\t", ""):
                value = {"valid": "测试", "cookie": "redacted", "app_token": "redacted"}
                expected = {"valid": "测试"}
                unsafe = {"body": "https://localhost/private"}
                for _ in range(depth):
                    value, expected, unsafe = ([{"nested": v}] for v in (value, expected, unsafe))
                self.assertEqual(export_policy.sanitize_value(value), expected)
                with self.assertRaisesRegex(ValueError, "Private URL"):
                    export_policy.sanitize_value(unsafe)
                encoded = wrapper + json.dumps(expected, ensure_ascii=False)
                self.assertEqual(entity_index.content_digest(encoded), entity_index.content_digest(expected))
        for text in ("", "12", "null", "true", '"string"', "[broken", "{", "正文", " \t["):
            self.assertEqual(entity_index.stable_content(text), text)
        with self.assertRaises(ValueError):
            export_policy.sanitize_value([{"https://localhost/private": 1}])

    def test_tar_bytes_ignore_clock_and_input_order(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            paths = [root / name for name in ("稿.1.md", "稿.2.md", "1.txt")]
            for path in paths:
                path.write_bytes(path.name.encode())
            entries = [(path, "data/" + path.name) for path in paths]
            target = root / "out.tar.gz"
            archive_common.build_tar_gz(target, entries)
            original = target.read_bytes()
            for seed in range(10):
                random.Random(seed).shuffle(entries)
                for path in paths:
                    os.utime(path, (100000 + seed, 200000 + seed))
                archive_common.build_tar_gz(target, entries)
                self.assertEqual(target.read_bytes(), original, seed)
            for name in ("../out", "/root", "a//b", "a/./b", "a\\b", entries[0][1]):
                with self.assertRaises(ValueError):
                    archive_common.build_tar_gz(target, entries + [(paths[0], name)])
                self.assertEqual(target.read_bytes(), original)

    def test_updating_baseline_twice_preserves_other_streams_and_pins(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            index_path = root / "catalog/releases.json"
            reference = json.loads((ROOT / "catalog/releases.json").read_bytes())
            for stream in reference["streams"]:
                if stream not in archive_common.KNOWN_MODULES:
                    continue
                with self.subTest(stream=stream):
                    others = {k: v for k, v in reference["streams"].items() if k != stream}
                    archive_common.atomic_write_json(index_path, dict(schema_version=1, streams=others))
                    tag = reference["streams"][stream]["base"]["tag"]
                    path = root / "MANIFEST.json"
                    path.write_bytes((ROOT / "manifests" / tag / path.name).read_bytes())
                    manifest = json.loads(path.read_bytes())
                    for _ in range(2):
                        archive_common.update_release_index(root, manifest, path)
                        current = json.loads(index_path.read_bytes())["streams"]
                        self.assertEqual(current.pop(stream)["base"]["manifest_sha256"], compare.digest(path))
                        self.assertEqual(current, others)
                    before = index_path.read_bytes()
                    path.write_bytes(path.read_bytes() + b" ")
                    with self.assertRaises(ValueError):
                        archive_common.update_release_index(root, manifest, path)
                    self.assertEqual(index_path.read_bytes(), before)

    def test_chain_mutations_fail_closed(self):
        for stream in ("asr", "polished"):
            tag = f"{stream}-base-2026.01.01-2026.01.02"
            base = dict(tag=tag, manifest_sha256="1" * 64)
            deltas = []
            index = {"schema_version": 1, "streams": {stream: {"base": base, "deltas": deltas}}}
            for invalid in (-1, 1, False, "0", None):
                with self.subTest(stream=stream, base_sequence=invalid), self.assertRaises(ValueError):
                    archive_common.load_release_index({"schema_version": 1, "streams": {
                        stream: {"base": dict(base, sequence=invalid)}}})
            for sequence in range(1, 6):
                entry = dict(tag=f"{stream}-delta-2026.01.03-2026.01.04-r{sequence}",
                             manifest_sha256="2" * 64, base_tag=tag, sequence=sequence,
                             parent_tag=deltas[-1]["tag"] if deltas else tag)
                deltas.append(entry)
                self.assertEqual(archive_common.load_release_index(index), index)
                with self.assertRaises(ValueError):
                    archive_common.load_release_index({"schema_version": 1, "streams": {
                        stream: {"base": base, "deltas": deltas + [entry]}}})
                for field, value in (("sequence", True), ("sequence", sequence+1),
                                     ("parent_tag", "missing"), ("base_tag", "other"),
                                     ("manifest_sha256", "x" * 64), ("tag", tag)):
                    with self.subTest(stream=stream, sequence=sequence, field=field):
                        with patch.dict(entry, {field: value}), self.assertRaises(ValueError):
                            archive_common.load_release_index(index)

    def test_bootstrap_keeps_every_published_asr_row(self):
        from compare import apply

        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            source, dest, out = root / "asr", root / "restore", root / "base"
            ids = ["BVfull", "BVpending", "BVempty", "BVmissing", "BVnull"]
            compare.seed(root, ids, [], 1)
            folder = source / "data/transcripts" / compare.GROUP
            next(folder.glob("*BVempty*.srt")).write_bytes(b"")
            next(folder.glob("*BVmissing*.txt")).unlink()
            with closing(sqlite3.connect(source / "data/pipeline.db")) as db, db:
                db.execute("UPDATE media_items SET asr_status='pending' WHERE video_id='BVpending'")
                db.execute("UPDATE media_items SET duration_sec=NULL, title=NULL WHERE video_id='BVnull'")
            with patch.object(package_asr, "REPO_ROOT", root), self.assertRaisesRegex(ValueError, "INCOMPLETE"):
                package_asr.package_asr("asr-base-2026.01.01-2026.01.05", source, root / "invalid",
                                        list(archive_common.ALLOWED_GROUPS))
            # Recreate the pre-validation historical package for the legacy bootstrap test.
            with patch.object(package_asr, "REPO_ROOT", root), patch("export_policy.completed_transcripts"):
                package_asr.package_asr("asr-base-2026.01.01-2026.01.05", source, out,
                                        list(archive_common.ALLOWED_GROUPS))
            apply(out, dest)
            repo = out / "metadata"
            path = repo / "catalog/items_asr.jsonl"
            expected = entity_index.load_item_index(path)
            self.assertCountEqual([r["item_id"] for r in expected.values()], ids)
            path.unlink()
            before = compare.inventory(dest)
            package_delta.bootstrap_indexes(dest, repo, {"asr"})
            self.assertEqual(entity_index.load_item_index(path), expected, "lost published ASR rows")
            self.assertEqual(compare.inventory(dest), before)

            # A fresh SQL reference must not disappear just because it was absent from CHANGES.
            db_path = restore.main_database_path(dest, "asr")
            path.unlink()
            for arc, message in (("data/transcripts/yt_wujixuanshi/new.txt", "outside their group"),
                                 (f"data/transcripts/{compare.GROUP}/new.txt", "content differs")):
                extra = dest / arc
                extra.parent.mkdir(exist_ok=True)
                extra.write_text("extra", encoding="utf8")
                with closing(sqlite3.connect(db_path)) as db, db:
                    db.execute("UPDATE media_items SET txt_path=? WHERE video_id='BVmissing'", (arc,))
                with self.assertRaisesRegex(ValueError, message):
                    package_delta.bootstrap_indexes(dest, repo, {"asr"})
                self.assertFalse(path.exists())


    def test_bootstrap_preserves_indexes_on_invalid_completion_or_database(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            state_path = root / ".weimingzi-restore.json"
            for stream, table, columns in (
                ("asr", "media_items", "source_group,video_id,video_path"),
                ("polished", "polished_documents", "source_group,video_id,polished_md_path"),
            ):
                tag = stream + "-base-2026.01.01-2026.01.02"
                pin = dict(tag=tag, manifest_sha256="1" * 64)
                archive_common.atomic_write_json(root / "catalog/releases.json", dict(
                    schema_version=1, streams={stream: dict(base=pin, deltas=[])}))
                target = root / "catalog" / f"items_{stream}.jsonl"
                target.write_bytes(b"original index bytes")
                db = restore.main_database_path(root, stream)
                db.parent.mkdir(parents=True, exist_ok=True)
                for version in (1, 2):
                    for fault, reason in (("creator", "Unexpected creator"), ("schema", "Unsupported database schema"),
                                          ("extra", "outside the current indexed chain"), ("scope", "full preset")):
                        with self.subTest(stream=stream, version=version, fault=fault):
                            db.write_bytes(b"")
                            if fault != "schema":
                                with closing(sqlite3.connect(db)) as con, con:
                                    con.execute(f"CREATE TABLE {table}({columns})")
                                    creator = "other_creator" if fault == "creator" else compare.GROUP
                                    con.execute(f"INSERT INTO {table} VALUES (?, 'one', 'path')", (creator,))
                            groups = ["yt_wujixuanshi"] if fault == "scope" else list(archive_common.ALLOWED_GROUPS)
                            releases = {tag: dict(manifest_sha256=pin["manifest_sha256"], preset="full", groups=groups)}
                            if fault == "extra":
                                releases[stream + "-delta-unindexed"] = {}
                            state_path.write_bytes(json.dumps(dict(schema_version=version, releases=releases)).encode())
                            before = compare.inventory(root)
                            with self.assertRaisesRegex(ValueError, reason):
                                package_delta.bootstrap_indexes(root, root, {stream})
                            self.assertEqual(compare.inventory(root), before)

    def test_bootstrap_rejects_partial_or_unpinned_state(self):
        index = json.loads((ROOT / "catalog/releases.json").read_bytes())
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            archive_common.atomic_write_json(root / "catalog/releases.json", index)
            for stream, chain in index["streams"].items():
                if stream not in archive_common.KNOWN_MODULES:
                    continue
                base = chain["base"]
                valid = dict(manifest_sha256=base["manifest_sha256"], preset="full",
                             groups=list(archive_common.ALLOWED_GROUPS))
                for change in (dict(preset="light"), dict(groups=[compare.GROUP]), dict(manifest_sha256="0"*64)):
                    state = {"releases": {base["tag"]: {**valid, **change}}}
                    restore.save_restore_state(root / ".weimingzi-restore.json", state)
                    with self.assertRaisesRegex(ValueError, "Bootstrap"):
                        package_delta.bootstrap_indexes(root, root, {stream})
                    self.assertFalse((root / f"catalog/items_{stream}.jsonl").exists())

    @staticmethod
    def creator_variants():
        for group in archive_common.ALLOWED_GROUPS:
            yield "NOCASE", group.upper()
            yield "RTRIM", group + " "

    def test_restore_requires_exact_creator_regardless_of_collation(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "asr.db"
            with closing(sqlite3.connect(path)) as db:
                db.execute("CREATE TABLE media_items(source_group, video_id, video_path)")
                for col in ("target_id", "source_group", "TARGET_ID"):
                    for collation, bad in self.creator_variants():
                        with self.subTest(col=col, collation=collation, bad=bad):
                            db.execute(f'CREATE TABLE "extra""rows"({col} TEXT COLLATE {collation})')
                            db.execute('INSERT INTO "extra""rows" VALUES (?)', (bad,))
                            db.commit()
                            with self.assertRaisesRegex(ValueError, "Unexpected creator"):
                                restore.validate_sqlite(path, "asr")
                        db.execute('DROP TABLE "extra""rows"')

    def test_public_sql_rejects_creator_aliases(self):
        for col in ("target_id", "source_group", "SOURCE_GROUP"):
            for collation, bad in self.creator_variants():
                with self.subTest(col=col, collation=collation, bad=bad), closing(sqlite3.connect(":memory:")) as db:
                    db.execute(f"CREATE TABLE entries({col} TEXT COLLATE {collation})")
                    db.execute("INSERT INTO entries VALUES (?)", (bad,))
                    with self.assertRaisesRegex(ValueError, "Unexpected creator"):
                        export_policy.sanitize_database(db)

    @unittest.skipIf(sqlite3.sqlite_version_info < (3, 31), "generated columns require SQLite 3.31")
    def test_generated_creator_columns_are_checked(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "asr.db"
            with closing(sqlite3.connect(path)) as db:
                db.execute("CREATE TABLE media_items(source_group, video_id, video_path)")
                for mode in ("STORED", "VIRTUAL"):
                    with self.subTest(mode=mode):
                        db.execute(f"CREATE TABLE extra(name TEXT, target_id TEXT AS (upper(name)) {mode})")
                        db.execute("INSERT INTO extra VALUES (?)", (compare.GROUP,))
                        db.commit()
                        with self.assertRaisesRegex(ValueError, "Unexpected creator"):
                            restore.validate_sqlite(path, "asr")
                        with self.assertRaisesRegex(ValueError, "Unexpected creator"):
                            export_policy.sanitize_database(db)
                    db.execute("DROP TABLE extra")

    def test_delta_sql_checks_markers_before_replacing_public_database(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "archive.db"
            path.write_bytes(b"previous")
            for column in ("body", "amount", "raw_json"):
                for marker in export_policy.FORBIDDEN_TOKENS:
                    with self.subTest(column=column, marker=marker):
                        value = marker + "private-example"
                        if column == "raw_json":
                            value = json.dumps({"nested": [value]})
                        with self.assertRaises((ValueError, RuntimeError)) as exc:
                            with export_policy.public_database(path, [compare.GROUP], delta=True) as db:
                                db.execute("CREATE TABLE entries(target_id TEXT, body TEXT, amount INTEGER, raw_json TEXT)")
                                db.execute(f"INSERT INTO entries(target_id,{column}) VALUES (?,?)", (compare.GROUP, value))
                        self.assertNotIn("private-example", str(exc.exception))
                        self.assertEqual(path.read_bytes(), b"previous")
            with self.assertRaisesRegex(ValueError, "Unexpected creator"):
                with export_policy.public_database(path, [compare.GROUP]) as db:
                    db.execute("CREATE TABLE entries(target_id TEXT)")
                    db.execute("INSERT INTO entries VALUES ('yt_wujixuanshi')")
            self.assertEqual(path.read_bytes(), b"previous")

    def test_legacy_nullable_run_creator(self):
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / "asr.db"
            with closing(sqlite3.connect(db)) as con:
                con.executescript("CREATE TABLE media_items(source_group, video_id, video_path);"
                                  "CREATE TABLE pipeline_runs(source_group);")
                for table in ("pipeline_runs", "media_items"):
                    for group in (None, *archive_common.ALLOWED_GROUPS, "unknown"):
                        con.execute(f"INSERT INTO {table}(source_group) VALUES (?)", (group,))
                        con.commit()
                        if group in archive_common.ALLOWED_GROUPS or (group is None and table == "pipeline_runs"):
                            restore.validate_sqlite(db, "asr")
                        else:
                            with self.assertRaisesRegex(ValueError, "Unexpected creator"):
                                restore.validate_sqlite(db, "asr")
                        con.execute(f"DELETE FROM {table}")
                        con.commit()

    def test_delta_tags_respect_drafts_beyond_first_two_pages(self):
        with tempfile.TemporaryDirectory() as td, patch("shutil.which", return_value="gh"):
            root = Path(td)
            for stream in archive_common.KNOWN_MODULES:
                for count in (200, 201, 350):
                    with self.subTest(stream=stream, count=count):
                        tag = f"{stream}-delta-2026.01.01-2026.01.02"
                        tags = [f"other-{i}" for i in range(count)] + [tag, tag + "-r2"]

                        def run(args, **kwargs):
                            if "--limit" in args:
                                limit = int(args[args.index("--limit")+1])
                                data = [{"tagName": name} for name in tags[:limit]]
                            else:
                                self.assertIn("--paginate", args)
                                self.assertIn("--slurp", args)
                                data = [[dict(tag_name=t, draft=t == tag) for t in tags[i:i+100]]
                                        for i in range(0, len(tags), 100)]
                            return subprocess.CompletedProcess(args, 0, json.dumps(data), "")

                        with patch.object(subprocess, "run", run):
                            remote = package_delta.list_remote_release_tags("owner/repo")
                        chosen = package_delta.pick_unique_delta_tag(stream, "2026-01-01", "2026-01-02", root, remote)
                        self.assertEqual(chosen, tag + "-r3", "missed older remote tag")

    def test_delta_tag_lookup_distinguishes_empty_from_failed(self):
        with patch("shutil.which", return_value="gh"):
            for status, stdout in ((1, ""), (0, "{"), (0, "{}"), (0, "[]"), (0, "[[]]")):
                result = subprocess.CompletedProcess([], status, stdout, "lookup failed")
                with self.subTest(status=status, stdout=stdout), patch.object(subprocess, "run", return_value=result):
                    if stdout == "[[]]":
                        self.assertEqual(package_delta.list_remote_release_tags("owner/repo"), set())
                    else:
                        with self.assertRaises((RuntimeError, ValueError)):
                            package_delta.list_remote_release_tags("owner/repo")

    def test_draft_lookup_across_pages(self):
        with tempfile.TemporaryDirectory() as td:
            backend = publish_state.PublishBackend(Path(td), "owner/repo")
            for count in (0, 1, 3):
                for published in (False, True):
                    pages = [[dict(tag_name="other", draft=False, id=9)] for _ in range(count)]
                    pages.append([dict(tag_name="target", draft=True, id=1)])
                    if published:
                        pages.append([dict(tag_name="target", draft=False, id=2)])
                    assets = [[{"name": "a"}], [{"name": "b"}]]
                    with patch.object(backend, "run", side_effect=[None, json.dumps(pages), json.dumps(assets)]) as run:
                        release = backend.get_release("target")
                        self.assertIsNotNone(release, "missing draft fallback")
                        self.assertEqual(release["isDraft"], not published)
                        self.assertEqual(release["assets"], assets[0] + assets[1])
                        self.assertIn(f"/{2 if published else 1}/assets?", run.call_args.args[0][2])
                        for call in run.call_args_list[1:]:
                            self.assertIn("--paginate", call.args[0])
                            self.assertIn("--slurp", call.args[0])

    def test_remote_confirmation_uses_verified_digests(self):
        from itertools import product

        for draft, reported in product((False, True), ("original", "replaced", "absent")):
            for name in ("test.tar.gz", "CHANGES.jsonl", "MANIFEST.json", "SHA256SUMS.txt"):
                with self.subTest(draft=draft, name=name, reported=reported), tempfile.TemporaryDirectory() as td:
                    root = Path(td)
                    out, manifest = self.staged_base(root, "asr")
                    release_metadata.write_controls(out, manifest)
                    tag = manifest["tag"]
                    pkg = dict(tag=tag, out_dir=out, manifest=manifest)
                    backend = FakePublishBackend(root, "o/r")
                    promoted = []

                    def replace(tag, title, notes, files, draft):
                        original = {f: compare.digest(f) for f in files}
                        path = out / name
                        path.write_bytes(path.read_bytes() + b" ")
                        assets = []
                        for f in files:
                            digest = original[f] if reported == "original" else compare.digest(f)
                            assets.append(dict(name=f.name, digest=None if reported == "absent" else "sha256:" + digest))
                        backend.releases[tag] = dict(isDraft=draft, assets=assets)

                    with patch.object(backend, "create_release", replace):
                        with self.assertRaisesRegex(RuntimeError, "digest mismatch"):
                            publish_state.publish_packages([pkg], root, "o/r", promoted.append,
                                                           backend=backend, draft=draft, keep_dist=True)
                    self.assertEqual(promoted, [])

    def test_unconfirmed_upload_never_promotes_metadata(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            tag = "asr-base-2026.01.01-2026.01.02"
            files = [root / "a", root / "b"]
            for file in files:
                file.write_bytes(b"payload")
            for issue in ("absent", "pending", "wrong-digest", "still-draft"):
                backend = FakePublishBackend(root, "owner/repo")
                assets = [{"name": "a"}]
                if issue != "absent":
                    assets.append(dict(name="b", state="new" if issue == "pending" else "uploaded"))
                if issue == "wrong-digest":
                    assets[-1]["digest"] = "sha256:" + "0" * 64
                backend.releases[tag] = dict(isDraft=True, assets=assets)
                promoted = []
                verified = (tag, tag, root, {f: compare.digest(f) for f in files})
                with self.subTest(issue=issue), patch.object(backend, "upload_assets"), \
                        patch.object(backend, "publish_draft"), \
                        patch.object(publish_state, "_verify_package", return_value=verified):
                    with self.assertRaises(RuntimeError):
                        publish_state.publish_packages([{"tag": tag}], root, "owner/repo", promoted.append,
                                                       keep_dist=True, backend=backend)
                    self.assertEqual(promoted, [])
                    self.assertFalse(any(event == "commit_and_push" for event, _ in backend.events))

    def test_repeated_draft_keeps_stage_until_non_draft_publish(self):
        for stream in ("asr", "polished"):
            with self.subTest(stream=stream), tempfile.TemporaryDirectory() as td:
                root = Path(td).resolve()
                backend = FakePublishBackend(root, "o/r")
                tag = f"{stream}-base-2026.01.01-2026.01.02"
                out = root / tag
                out.mkdir()
                asset = out / "sample"
                asset.write_bytes(b"draft")
                promoted = []
                with patch.object(publish_state, "_verify_package", return_value=(tag, tag, out, {asset: compare.digest(asset)})):
                    for draft in (True, True, False):
                        publish_state.publish_packages([{"tag": tag}], root, "o/r", promoted.append,
                                                       backend=backend, draft=draft, keep_dist=not draft)
                        self.assertEqual(backend.releases[tag]["isDraft"], draft)
                        self.assertEqual(promoted, [] if draft else [root])
                        self.assertEqual(asset.read_bytes(), b"draft")
                        self.assertEqual(backend.events.count(("create_release", tag)), 1)

    def test_drafts_resume_without_duplicate_release_or_premature_promotion(self):
        for fail in (True, False):
            with tempfile.TemporaryDirectory() as td:
                root = Path(td)
                backend = FakePublishBackend(root, "o/r")
                tag = "asr-base-2026.01.01-2026.01.02"
                files = [root / name for name in ("a", "b", "c")]
                backend.releases[tag] = {"isDraft": True, "assets": [{"name": "a"}]}
                promoted = []
                for file in files:
                    file.write_bytes(b"payload")
                verified = (tag, tag, root, {f: compare.digest(f) for f in files})
                with patch.object(publish_state, "_verify_package", return_value=verified):
                    def publish():
                        publish_state.publish_packages([{"tag": tag}], root, "o/r", promoted.append,
                                                       keep_dist=True, backend=backend)
                    if fail:
                        with patch.object(backend, "upload_assets", side_effect=OSError), self.assertRaises(OSError):
                            publish()
                        self.assertEqual(promoted, [])
                        self.assertTrue(backend.releases[tag]["isDraft"])
                    publish()
                self.assertEqual(promoted, [root.resolve()])
                self.assertFalse(backend.releases[tag]["isDraft"])
                self.assertEqual([a["name"] for a in backend.releases[tag]["assets"]], ["a", "b", "c"])
                self.assertNotIn(("create_release", tag), backend.events)


    def test_historical_presets(self):
        for path in (ROOT / "manifests").glob("*/MANIFEST.json"):
            if path.parent.name.startswith("archive-"):
                continue
            manifest = archive_common.validate_manifest(json.loads(path.read_bytes()))
            with self.subTest(tag=path.parent.name):
                selected = {preset: {a["name"] for a in restore.select_assets(manifest, preset, None, None)}
                            for preset in ("db", "light", "raw", "media", "full")}
                self.assertTrue(selected["db"])
                self.assertLessEqual(selected["db"], selected["light"])
                self.assertEqual(selected["light"], selected["media"] & selected["raw"])
                self.assertEqual(selected["full"], selected["media"] | selected["raw"])
                self.assertEqual(selected["full"], {a["name"] for a in manifest["assets"]})



    def test_part_names_and_manifest_counts(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            entries = []
            for i in range(3):
                path = root / f"{i}.txt"
                path.write_bytes(b"abc")
                entries.append((path, path.name))
            for limit, expected in [(0, [3]), (6, [2, 1]), (2, [1, 1, 1])]:
                results = archive_common.package_assets(root, "sample", entries, "asr", compare.GROUP,
                                                        "light", "text+srt", 6, limit, verbose=False)
                self.assertEqual([asset["files"] for asset in results], expected)
                for i, asset in enumerate(results, 1):
                    suffix = "" if len(expected) == 1 else f"-part{i:02d}"
                    self.assertEqual(asset["name"], f"sample{suffix}.tar.gz")
                    self.assertEqual(asset["raw_bytes"], 3 * expected[i-1])
                    self.assertEqual(asset["sha256"], compare.digest(root / asset["name"]))

    @staticmethod
    def download_response(data, status, length=None, span=None):
        response = io.BytesIO(data)
        response.status = status
        response.headers = {}
        if length is not None:
            response.headers["Content-Length"] = str(length)
        if span is not None:
            response.headers["Content-Range"] = span
        return response

    def test_short_first_response_resumes_before_replacement(self):
        payload = b"0123456789"
        for cut in range(1, len(payload)):
            with self.subTest(cut=cut), tempfile.TemporaryDirectory() as td:
                dest = Path(td) / "asset"
                dest.write_bytes(b"old")
                offsets = []

                def respond(request, timeout):
                    self.assertEqual(dest.read_bytes(), b"old")
                    offsets.append(request.get_header("Range"))
                    if len(offsets) == 1:
                        return self.download_response(payload[:cut], 200, len(payload))
                    self.assertEqual(offsets, [None, f"bytes={cut}-"])
                    return self.download_response(payload[cut:], 206, len(payload)-cut, f"bytes {cut}-9/10")

                with patch.object(restore.urllib.request, "urlopen", respond), patch.object(restore.time, "sleep"):
                    restore.download_file("https://example.invalid/a", dest)
                self.assertEqual(dest.read_bytes(), payload, "short response was installed")
                self.assertEqual(len(offsets), 2)

    def test_invalid_partial_response_never_replaces_destination(self):
        for start in (1, 3, 7):
            size = start + 4
            for span, length in ((f"bytes {start-1}-{size-2}/{size}", 4),
                                 (f"bytes {start+1}-{size-1}/{size}", 4),
                                 (f"bytes {start}-{size}/{size}", 4),
                                 (f"bytes {start}-{size-1}/{size}", 3),
                                 (f"bytes {start}-{start+1}/{size}", None),
                                 ("bad-range", 4), (None, 4)):
                with self.subTest(start=start, span=span, length=length), tempfile.TemporaryDirectory() as td:
                    dest = Path(td) / "file"
                    dest.write_bytes(b"previous")
                    part = dest.with_suffix(".part")
                    part.write_bytes(b"x" * start)
                    response = self.download_response(b"abcd", 206, length, span)
                    with patch.object(restore.urllib.request, "urlopen", return_value=response), \
                            patch.object(restore.time, "sleep"), self.assertRaises(OSError):
                        restore.download_file("https://example.invalid/a", dest, retries=1)
                    self.assertEqual(dest.read_bytes(), b"previous")
                    self.assertEqual(part.read_bytes(), b"x" * start)

    def test_416_replay_is_not_new_progress(self):
        url = "https://example.invalid/a"
        for retry in (2, 3, 5):
            with self.subTest(retry=retry), tempfile.TemporaryDirectory() as td:
                dest = Path(td) / "file"
                calls = []
                def repeat(req, timeout):
                    if len(calls) >= retry + 1:
                        self.fail("repeated prefix exhausted retry budget")
                    calls.append(req.get_header("Range"))
                    if calls[-1]:
                        raise restore.urllib.error.HTTPError(url, 416, "range", {}, None)
                    return self.download_response(b"ab", 200, 6)
                with patch.object(restore.urllib.request, "urlopen", repeat), patch.object(restore.time, "sleep"):
                    with self.assertRaises(OSError):
                        restore.download_file(url, dest, retries=retry)
                self.assertEqual(len(calls), retry + 1)
                self.assertFalse(dest.exists())

    def test_last_416_preserves_http_error(self):
        url = "https://example.invalid/a"
        with tempfile.TemporaryDirectory() as td:
            dest = Path(td) / "file"
            dest.with_suffix(".part").write_bytes(b"stale")
            error = restore.urllib.error.HTTPError(url, 416, "range", {}, None)
            with patch.object(restore.urllib.request, "urlopen", side_effect=error), \
                    self.assertRaises(restore.urllib.error.HTTPError) as raised:
                restore.download_file(url, dest, retries=1)
            self.assertIs(raised.exception, error)

    def test_recover_stale_prefix_and_capped_ranges(self):
        url = "https://example.invalid/a"
        for width in (1, 3, 7):
            payload = bytes(range(32))
            with self.subTest(width=width), tempfile.TemporaryDirectory() as td:
                dest = Path(td) / "file"
                dest.with_suffix(".part").write_bytes(b"x" * 100)
                def respond(req, timeout):
                    offset = int(req.get_header("Range", "bytes=0-")[6:-1])
                    if offset == 100:
                        raise restore.urllib.error.HTTPError(url, 416, "range", {}, None)
                    stop = min(offset + width, len(payload))
                    if not offset:
                        return self.download_response(payload[:stop], 200, len(payload))
                    return self.download_response(payload[offset:stop], 206, stop-offset,
                                                  f"bytes {offset}-{stop-1}/{len(payload)}")
                with patch.object(restore.urllib.request, "urlopen", respond), patch.object(restore.time, "sleep"):
                    restore.download_file(url, dest, retries=2)
                self.assertEqual(dest.read_bytes(), payload)

    def test_retry_policy_for_json_and_downloads(self):
        url = "https://example.invalid/a"
        for api in (True, False):
            for code, delay, expected in ((429, "0", 1), (503, "99", 60), (429, "7", 7),
                                          (502, "bad", 2), (404, "", None), (403, "", None)):
                with self.subTest(api=api, code=code, delay=delay), tempfile.TemporaryDirectory() as td:
                    dest = Path(td) / "file"
                    error = restore.urllib.error.HTTPError(url, code, "rate limit", {"Retry-After": delay}, None)
                    fetch = restore.fetch_json_with_retry if api else lambda url: restore.download_file(url, dest)
                    with self.download_response(b"[]", 200, 2) as response, \
                            patch.object(restore.urllib.request, "urlopen", side_effect=[error, response]), \
                            patch.object(restore.time, "sleep") as sleep:
                        if expected is None:
                            with self.assertRaises(RuntimeError if api and code == 403 else type(error)):
                                fetch(url)
                            sleep.assert_not_called()
                        else:
                            result = fetch(url)
                            self.assertEqual(result if api else dest.read_bytes(), [] if api else b"[]")
                            sleep.assert_called_once_with(expected)

    def test_resume_progress_and_ignored_ranges(self):
        for seed in range(10):
            rng = random.Random(seed)
            payload = rng.randbytes(151 if seed == 0 else 41)
            offsets = []
            with self.subTest(seed=seed), tempfile.TemporaryDirectory() as td:
                dest = Path(td) / "a.b.tar.gz"

                def respond(req, timeout):
                    start = int(req.get_header("Range", "bytes=0-")[6:-1])
                    offsets.append(start)
                    ignore = seed % 2 and len(offsets) == 4
                    stop = min(len(payload), start + rng.randrange(1, 6))
                    response = io.BytesIO(payload if ignore else payload[start:stop])
                    response.status = 200 if ignore or not start else 206
                    response.headers = {"Content-Length": str(len(payload) if ignore else len(payload)-start),
                                        "Content-Range": f"bytes {start}-{len(payload)-1}/{len(payload)}"}
                    return response

                with patch.object(restore.urllib.request, "urlopen", respond), patch.object(restore.time, "sleep"):
                    restore.download_file("https://example.invalid/a", dest, retries=2)
                self.assertEqual(dest.read_bytes(), payload)
                self.assertGreater(len(offsets), 2)
                if seed == 0:
                    self.assertGreater(len(offsets), 25)
                self.assertEqual(offsets, sorted(set(offsets)))
                self.assertFalse(dest.with_suffix(".gz.part").exists())

    def test_api_credentials_only_sent_to_github_api(self):
        for host in ("api.github.com", "api.github.com.example.org", "example.org"):
            for name in ("GH_TOKEN", "GITHUB_TOKEN"):
                with self.subTest(host=host, name=name), patch.object(os, "environ", {name: "sample"}):
                    with patch("urllib.request.urlopen", return_value=io.BytesIO(b"[]")) as opened:
                        self.assertEqual(restore.fetch_json_with_retry(f"https://{host}/repos/"), [])
                        header = opened.call_args.args[0].get_header("Authorization")
                        self.assertEqual(header, "Bearer sample" if host == "api.github.com" else None)

    def test_token_environment_precedence(self):
        for first in ("", "one"):
            for second in ("", "two"):
                with patch.object(os, "environ", {"GH_TOKEN": first, "GITHUB_TOKEN": second}):
                    self.assertEqual(restore._github_token(), first or second or None)

    def test_parts_preserve_order_and_bytes(self):
        with tempfile.TemporaryDirectory() as td:
            entries = []
            for i, size in enumerate([0, 1, 3, 2, 9, 4, 0]):
                path = Path(td) / f"导论.1.{i}.txt"
                path.write_bytes(bytes(size))
                entries.append((path, path.name))
            for limit in range(12):
                parts = archive_common.split_entries_by_raw_size(entries, limit)
                self.assertEqual([entry for part in parts for entry in part], entries)
                for part in parts:
                    self.assertTrue(part)
                    if limit and len(part) > 1:
                        self.assertLessEqual(sum(p.stat().st_size for p, _ in part), limit)

    def test_sanitization_errors_do_not_echo_rejected_text(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "sample.txt"
            for token in export_policy.FORBIDDEN_TOKENS:
                raw = ("left-marker " + token + "right-marker").encode("utf-8")
                path.write_bytes(raw)
                with self.subTest(token=token):
                    with self.assertRaises(RuntimeError) as error:
                        export_policy.verify_text_file_sanitized(path)
                    self.assertFalse(any(marker in str(error.exception) for marker in ("left-marker", "right-marker")),
                                     "rejected content exposed in diagnostic")
                    with self.assertRaises(RuntimeError) as buffered:
                        export_policy.verify_text_file_sanitized(path, raw)
                    self.assertEqual(str(error.exception), str(buffered.exception))

    def test_asr_file_only_baseline_matches_frozen_inventory(self):
        import tarfile
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            groups = list(archive_common.ALLOWED_GROUPS)
            for group in groups:
                folder = root / "data/transcripts" / group
                (folder / "nested").mkdir(parents=True)
                for name in ("nested/a.b.txt", "nested/a.b.srt", "nested/a.b.JSON", "other.txt", "skip.log"):
                    (folder / name).write_bytes(b"{}")
            for include_json in (True, False):
                out = root / str(include_json)
                with self.subTest(include_json=include_json), patch.object(package_asr, "REPO_ROOT", root):
                    manifest, stats = package_asr.package_asr(
                        "asr-base-2026.01.01-2026.01.05", root, out, groups, include_json=include_json)
                    self.assertIsNone(stats)
                    names = []
                    for asset in manifest["assets"]:
                        with tarfile.open(out / asset["name"]) as tar:
                            names.extend(tar.getnames())
                    expected = {f"data/transcripts/{group}/{name}" for group in groups
                                for name in ("nested/a.b.txt", "nested/a.b.srt", "nested/a.b.JSON", "other.txt")
                                if include_json or not name.lower().endswith(".json")}
                    self.assertEqual(set(manifest["source_snapshot"]["files"]), expected)
                    self.assertCountEqual(names, expected)

    def test_asr_rejects_source_change_during_freeze(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            compare.seed(root, ["BV1"], [], 1)
            original_copy = package_delta.shutil.copy2
            (root / "catalog").mkdir()
            (root / "catalog/releases.json").write_bytes((ROOT / "catalog/releases.json").read_bytes())
            for ext in (".txt", ".srt"):
                def change_before_copy(src, dst):
                    if src.suffix == ext:
                        stamp = src.stat()
                        src.write_bytes(b"x" * stamp.st_size)
                        os.utime(src, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
                    return original_copy(src, dst)

                with self.subTest(ext=ext), patch.object(package_delta.shutil, "copy2", change_before_copy):
                    with self.assertRaisesRegex(RuntimeError, "Transcript changed"):
                        package_delta.detect_asr_delta(root / "asr", root, root / ("snap" + ext))

    def test_dotted_names_and_same_size_edit(self):
        group = "bili_23191782"
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            for title in ("1.2.3", "黑格尔...导论", "a. b", "📖.一"):
                paths = []
                for part in (1, 2):
                    vid = f"BV19h411Y7bv_p{part}"
                    file = root / f"{title} [{vid}].txt"
                    file.write_bytes(b"old")
                    before = entity_index.entity_record(group, "asr", vid, {}, [file], root)
                    stamp = file.stat().st_mtime_ns
                    file.write_bytes(b"new")
                    os.utime(file, ns=(stamp, stamp))
                    after = entity_index.entity_record(group, "asr", vid, {}, [file], root)
                    self.assertTrue(entity_index.record_changed(after, before))
                    paths.extend(after["files"])
                self.assertEqual(len(set(paths)), 2)
