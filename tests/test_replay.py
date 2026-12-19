"""Offline release-chain properties using an independent keyed-row model."""
from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from test_restore import _make_archive_db, _make_asr_db, _stage_release, restore_mod as restore

GROUP = "bili_23191782"


class ReplayProperties(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.dest = self.root / "restore"
        self.state_path = self.dest / ".weimingzi-restore.json"
        self.tags = ["asr-base-2026.01.01-2026.01.02"]
        self.snapshots = []
        model = {}
        steps = [
            {"a": "original", "b": "unobserved"},
            {"c": "added"},
            {"a": "edited"},
            {"c": "partial"},
            {"a": "replacement", "b": "explicit"},
        ]
        for i, updates in enumerate(steps):
            if i:
                self.tags.append(f"asr-delta-2026.01.03-2026.01.04-r{i}")
            model.update(updates)
            self.snapshots.append(model.copy())
            self.stage(i, updates)

    def stage(self, i, updates):
        tag = self.tags[i]
        db = self.root / f"{i}.db"
        _make_asr_db(db, [(GROUP, key, title) for key, title in updates.items()])
        files = []
        for key, title in updates.items():
            path = self.root / f"{key}.txt"
            path.write_bytes(title.encode())
            files.append((path, f"data/transcripts/{GROUP}/{key}.txt"))
        _stage_release(self.root / tag, module="asr", tag=tag, release_type="delta" if i else "base",
                       db_file=db, db_arcname=f"data/db/deltas/{tag}.db" if i else "data/db/asr_pipeline.db",
                       extra_files=files, base_tag=self.tags[0], parent_tag=self.tags[i-1], sequence=i)

    def apply_release(self, i, preset="full", *, tiers=None, groups=None, skip_verify=False):
        tag = self.tags[i]
        return restore.restore_single_release(
            repo="o/r", tag=tag, work_dir=self.root / tag, dest_dir=self.dest,
            preset=preset, groups=groups, modules=None, tiers=tiers,
            online=False, skip_verify=skip_verify, list_only=False)

    def state(self):
        return restore.load_restore_state(self.state_path)["releases"]

    def competing_cli(self, *args):
        return subprocess.run(
            [sys.executable, restore.__file__, "--dest", str(self.dest), "--src-dir",
             str(self.root / self.tags[0]), "--preset", "full", *args],
            capture_output=True, timeout=30, encoding="utf8")

    def test_single_release_requires_exclusive_writer(self):
        with restore.restore_to_destination(self.dest):
            with self.assertRaisesRegex(RuntimeError, "Another restore"):
                self.apply_release(0)
        self.assertFalse(self.state_path.exists())

    def test_list_never_claims_destination_and_writer_locks_before_state(self):
        self.assertEqual(self.competing_cli("--list").returncode, 0)
        self.assertFalse(self.dest.exists())
        read = restore.load_restore_state

        def probe(path):
            self.assertEqual(self.competing_cli("--list").returncode, 0)
            blocked = self.competing_cli()
            self.assertEqual(blocked.returncode, 1)
            self.assertIn("Another restore", blocked.stderr)
            self.assertFalse(self.state_path.exists())
            return read(path)

        with patch.object(restore, "load_restore_state", side_effect=probe) as load:
            self.apply_release(0)
            self.assertTrue(load.called)
        self.check_rows(0)

    def test_restore_lock_released_on_exception_or_process_exit(self):
        for mode in ("normal", "exception", "exit"):
            with self.subTest(mode=mode):
                worker = """
import os, sys, restore
from pathlib import Path
try:
    with restore.restore_to_destination(Path(sys.argv[1])):
        if sys.argv[2] == 'exit':
            os._exit(23)
        if sys.argv[2] == 'exception':
            raise ValueError('injected')
except ValueError:
    pass
"""
                proc = subprocess.run([sys.executable, "-c", worker, str(self.dest), mode],
                                      cwd=Path(restore.__file__).parent, timeout=30)
                self.assertEqual(proc.returncode, 23 if mode == "exit" else 0)
                self.assertEqual(self.competing_cli().returncode, 0)
                self.assertEqual((self.dest / ".weimingzi-restore.lock").stat().st_size, 0)

    def test_latest_lock_survives_between_versions(self):
        apply = restore._restore_single_release_locked
        targets = [("asr", tag) for tag in self.tags]
        args = ["restore", "--dest", str(self.dest), "--cache-dir", str(self.root), "--preset", "full"]

        def step(**kwargs):
            result = apply(**kwargs)
            before = self.state_path.read_bytes()
            blocked = self.competing_cli()
            self.assertEqual(blocked.returncode, 1)
            self.assertIn("Another restore", blocked.stderr)
            self.assertEqual(self.state_path.read_bytes(), before)
            return result

        with patch.object(sys, "argv", args), patch.object(restore, "download_file", side_effect=AssertionError), \
                patch.object(restore, "resolve_latest_tags_by_module", return_value=targets), \
                patch.object(restore, "_restore_single_release_locked", side_effect=step):
            self.assertEqual(restore.main(), 0)
        self.assertEqual(set(self.state()), set(self.tags))
        self.check_rows(len(self.tags) - 1)

    def check_rows(self, i):
        with closing(sqlite3.connect(self.dest / "data/db/asr_pipeline.db")) as db:
            rows = db.execute("SELECT video_id,title FROM media_items ORDER BY video_id").fetchall()
        self.assertEqual(rows, sorted(self.snapshots[i].items()))
        for key, text in rows:
            self.assertEqual((self.dest / "data/transcripts" / GROUP / (key + ".txt")).read_bytes(), text.encode())

    def test_replay_invalidates_descendant_claims(self):
        for i in range(len(self.tags)):
            self.assertEqual(self.apply_release(i).status, "applied")
            self.check_rows(i)
        for start in (3, 2, 1):
            before = self.state_path.read_bytes()
            with self.assertRaisesRegex(ValueError, "older delta"):
                self.apply_release(start)
            self.assertEqual(before, self.state_path.read_bytes())
            self.check_rows(-1)
        self.apply_release(4)
        self.check_rows(4)
        extra = self.dest / "data/transcripts" / GROUP / "extra.txt"
        extra.write_text("external")
        self.apply_release(0)
        self.check_rows(0)
        self.assertFalse(extra.with_name("c.txt").exists())
        self.assertTrue(extra.exists())

    def test_base_rebuild_preserves_modified_retired_file(self):
        self.apply_release(0)
        self.apply_release(1)
        extra = self.dest / "data/transcripts" / GROUP / "c.txt"
        extra.write_text("local edit")
        self.apply_release(0)
        self.assertEqual(extra.read_text(), "local edit")

    def test_base_group_filter(self):
        self.apply_release(0, "db", groups=["yt_wujixuanshi"])
        with closing(sqlite3.connect(self.dest / "data/db/asr_pipeline.db")) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM media_items").fetchone()[0], 0)

    def test_interrupted_replay_clears_proof_before_first_write(self):
        for i in range(len(self.tags)):
            self.apply_release(i)
        for start in (4, 0):
            original = restore.safe_extract_tar_gz

            def interrupt(path, dest, **options):
                if path.name.endswith("-db.tar.gz"):
                    return original(path, dest, **options)
                raise OSError("interrupted")

            with patch.object(restore, "safe_extract_tar_gz", interrupt), self.assertRaises(OSError):
                self.apply_release(start)
            self.assertEqual(set(self.state()), set(self.tags[:start]), "stale proof after interrupted replay")
            for i in range(start, len(self.tags)):
                self.apply_release(i)
            self.check_rows(-1)

    def test_preflight_preserves_completed_restore_on_bad_last_asset(self):
        self.apply_release(0)
        before = self.state_path.read_bytes()
        bad = next((self.root / self.tags[1]).glob("*-light.tar.gz"))
        bad.write_bytes(b"invalid")
        with self.assertRaises(RuntimeError):
            self.apply_release(1)
        self.assertEqual(before, self.state_path.read_bytes())
        self.check_rows(0)

    def test_unrelated_stream_survives_replay_and_missing_parent(self):
        unrelated = "archive-base-2026.01.01-2026.01.02"
        restore.save_restore_state(self.state_path, {"releases": {unrelated: {"sequence": 0}}})
        self.apply_release(0)
        before = self.state_path.read_bytes()
        with self.assertRaisesRegex(RuntimeError, "requires parent"):
            self.apply_release(2)
        self.assertEqual(before, self.state_path.read_bytes())
        self.check_rows(0)
        self.apply_release(1)
        self.apply_release(0)
        self.assertEqual(set(self.state()), {unrelated, self.tags[0]})

    def test_missing_change_list_cannot_skip_comment_replacement_metadata(self):
        self.apply_release(0)
        (self.root / self.tags[1] / "CHANGES.jsonl").unlink()
        with self.assertRaises(FileNotFoundError):
            self.apply_release(1)
        self.check_rows(0)

    def test_restore_state_rejects_unknown_schema_before_any_write(self):
        self.dest.mkdir()
        for version in (0, 3, True, "2", None):
            with self.subTest(version=version):
                content = json.dumps(dict(schema_version=version, releases={})).encode()
                self.state_path.write_bytes(content)
                with self.assertRaises(ValueError):
                    self.apply_release(0)
                self.assertEqual(self.state_path.read_bytes(), content)
                self.assertFalse((self.dest / "data").exists())
        self.state_path.write_bytes(b'{"schema_version":1,"releases":{}}')
        self.apply_release(0)
        self.check_rows(0)

    def test_replay_cannot_replace_a_pinned_manifest(self):
        for i in (0, 1):
            self.apply_release(i)
        before = self.state_path.read_bytes()
        for i in (0, 1):
            path = self.root / self.tags[i] / "MANIFEST.json"
            path.write_bytes(path.read_bytes() + b" ")
            path.with_name("SHA256SUMS.txt").write_text(restore.sha256_file(path) + "  MANIFEST.json\n")
            for skip in (False, True):
                with self.subTest(i=i, skip=skip):
                    with self.assertRaisesRegex(ValueError, "immutable"):
                        self.apply_release(i, skip_verify=skip)
                    self.assertEqual(self.state_path.read_bytes(), before)
                    self.check_rows(1)

    def test_explicit_tiers_cannot_claim_full_restore(self):
        for tiers in (["light"], ["light", "images"], ["light", "raw"], ["light", "full"]):
            with self.subTest(tiers=tiers):
                self.apply_release(0, "full", tiers=tiers)
                parent = self.state()[self.tags[0]]
                self.assertNotEqual(parent["preset"], "full", "partial tiers recorded as full")
                before = self.state_path.read_bytes()
                with self.assertRaisesRegex(ValueError, "scope"):
                    self.apply_release(1)
                self.assertEqual(self.state_path.read_bytes(), before)
                self.apply_release(1, tiers=tiers)
                self.check_rows(1)

    def test_narrow_replay_cannot_expand_descendant_scope(self):
        for preset, wider in (("light", "full"), ("raw", "media"), ("media", "raw")):
            with self.subTest(preset=preset):
                self.apply_release(0)
                self.apply_release(1)
                self.apply_release(1, preset)
                before = self.state_path.read_bytes()
                with self.assertRaisesRegex(ValueError, "scope"):
                    self.apply_release(2, wider)
                self.assertEqual(self.state_path.read_bytes(), before)
                self.check_rows(1)
                self.apply_release(2, "db")

    def test_linked_main_database_cannot_modify_external_file(self):
        self.apply_release(0)
        db = restore.main_database_path(self.dest, "asr")
        external = self.root / "external.db"
        db.rename(external)
        before = external.read_bytes(), self.state_path.read_bytes()
        for symbolic in (False, True):
            if symbolic:
                try:
                    db.symlink_to(external)
                except (OSError, NotImplementedError):
                    # Windows may require Developer Mode. The hard link case still runs.
                    continue
            else:
                os.link(external, db)
            try:
                with self.assertRaisesRegex(RuntimeError, "Linked"):
                    self.apply_release(1)
                self.assertEqual((external.read_bytes(), self.state_path.read_bytes()), before)
                self.assertFalse((self.dest / "data/db/deltas").exists())
            finally:
                db.unlink()

    def test_foreign_asset_in_last_archive_cannot_advance_database(self):
        self.apply_release(0)
        before = self.state_path.read_bytes()
        tag = self.tags[1]
        source = self.root / "foreign.txt"
        source.write_bytes(b"wrong group")
        foreign = "data/transcripts/yt_wujixuanshi/foreign.txt"
        _stage_release(self.root / tag, module="asr", tag=tag, release_type="delta",
                       db_file=self.root / "1.db", db_arcname=f"data/db/deltas/{tag}.db",
                       extra_files=[(source, foreign)], base_tag=self.tags[0], parent_tag=self.tags[0], sequence=1)
        with self.assertRaisesRegex(ValueError, "does not own"):
            self.apply_release(1)
        self.assertEqual(self.state_path.read_bytes(), before)
        self.assertFalse((self.dest / foreign).exists())
        self.check_rows(0)

    def test_ambiguous_baselines_cannot_authorize_delta(self):
        self.apply_release(0)
        self.apply_release(1)
        records = self.state()
        main = restore.main_database_path(self.dest, "asr")
        for tag in ("asr-base-2021.01.01-2021.01.02", "asr-v2021.01.01"):
            source = self.root / f"{tag}.db"
            _make_asr_db(source, [(GROUP, "other", "replacement")])
            _stage_release(self.root / tag, tag=tag, module="asr", release_type="base",
                           db_file=source, db_arcname="data/db/asr_pipeline.db")
            restore.restore_single_release(repo="o/r", tag=tag, work_dir=self.root / tag, dest_dir=self.dest,
                preset="full", groups=None, modules=None, tiers=None, online=False, skip_verify=False, list_only=False)
            replacement = self.state()[tag]
            for version in (1, 2):
                with self.subTest(tag=tag, version=version):
                    mixed = {**records, tag: replacement}
                    self.state_path.write_text(json.dumps(dict(schema_version=version, releases=mixed)))
                    before = main.read_bytes(), self.state_path.read_bytes()
                    with self.assertRaises(ValueError):
                        self.apply_release(2)
                    self.assertEqual((main.read_bytes(), self.state_path.read_bytes()), before)
                    self.assertFalse((self.dest / "data/db/deltas" / f"{self.tags[2]}.db").exists())
        for i in range(3):
            self.apply_release(i)
        self.assertEqual(set(self.state()), set(self.tags[:3]), "ambiguous baseline retained")
        self.check_rows(2)

    def test_delta_requires_complete_ancestor_chain_and_scope(self):
        for i in range(3):
            self.apply_release(i)
        state = json.loads(self.state_path.read_bytes())
        records = state["releases"]
        for index, change in [(0, {"groups": ["yt_wujixuanshi"]}), (0, {"preset": "db"}),
                              (1, {"parent_tag": self.tags[2]}), (1, {"base_tag": self.tags[1]}),
                              (0, {"sequence": -1}), (1, {"sequence": "1"}), (1, {"sequence": True}),
                              (1, {"sequence": 2}), (1, {"manifest_sha256": "bad"}), (1, None)]:
            with self.subTest(index=index, change=change):
                altered = records.copy()
                tag = self.tags[index]
                if change is None:
                    del altered[tag]
                else:
                    altered[tag] = dict(altered[tag], **change)
                self.state_path.write_text(json.dumps(dict(state, releases=altered)))
                before = self.state_path.read_bytes()
                with self.assertRaises(ValueError):
                    self.apply_release(3)
                self.assertEqual(self.state_path.read_bytes(), before)
                self.check_rows(2)
        self.state_path.write_text(json.dumps(state))
        self.apply_release(3)
        self.check_rows(3)

    def test_missing_ancestor_payload_blocks_only_matching_scope(self):
        for module, folder in (("asr", "transcripts"), ("archive", "archive/bilibili"), ("polished", "polished")):
            for fault in ("missing", "linked"):
                with self.subTest(module=module, fault=fault), tempfile.TemporaryDirectory() as td:
                    root = Path(td)
                    dest = root / "dest"
                    tags = [tag.replace("asr-", module + "-") for tag in self.tags[:3]]
                    main = restore.main_database_path(dest, module)
                    for i, tag in enumerate(tags):
                        db = root / f"{i}.db"
                        rel = f"data/{folder}/{GROUP}/{i}.md"
                        if module == "asr":
                            _make_asr_db(db, [(GROUP, str(i), "old")])
                        elif module == "archive":
                            _make_archive_db(db, [(GROUP, str(i), "old")], [])
                        else:
                            with closing(sqlite3.connect(db)) as con, con:
                                con.execute("CREATE TABLE polished_documents(source_group,video_id,polished_md_path)")
                                con.execute("INSERT INTO polished_documents VALUES (?,?,?)", (GROUP, str(i), rel))
                        text = root / f"{i}.md"
                        text.write_bytes(b"payload")
                        _stage_release(root / tag, tag=tag, module=module, release_type="delta" if i else "base",
                                       db_file=db, db_arcname=f"data/db/deltas/{i}.db" if i else f"data/db/{main.name}",
                                       extra_files=[(text, rel)], base_tag=tags[0], parent_tag=tags[i-1], sequence=i)

                    def apply(i, preset="full"):
                        return restore.restore_single_release(repo="o/r", tag=tags[i], work_dir=root / tags[i],
                            dest_dir=dest, preset=preset, groups=None, modules=None, tiers=None,
                            online=False, skip_verify=False, list_only=False)

                    apply(0)
                    apply(1)
                    ancestor = dest / f"data/{folder}/{GROUP}/0.md"
                    ancestor.unlink()
                    if fault == "linked":
                        os.link(root / "0.md", ancestor)
                    state = dest / ".weimingzi-restore.json"
                    before = main.read_bytes(), state.read_bytes()
                    with self.assertRaises(RuntimeError):
                        apply(2)
                    self.assertEqual((main.read_bytes(), state.read_bytes()), before)
                    self.assertFalse((dest / "data/db/deltas/2.db").exists())
                    self.assertEqual(apply(2, "db").status, "applied")

    def test_ancestor_inventory_respects_group_and_same_path_updates(self):
        self.apply_release(0)
        self.apply_release(1)
        missing = self.dest / "data/transcripts" / GROUP / "b.txt"
        missing.unlink()
        self.assertEqual(self.apply_release(2, groups=["yt_wujixuanshi"]).status, "applied")
        with self.assertRaisesRegex(RuntimeError, "Missing restored file"):
            self.apply_release(2, groups=[GROUP])
        missing.write_bytes(b"unobserved")
        self.apply_release(2)
        self.apply_release(3)
        self.check_rows(3)

    def test_superseded_shared_transcript_leaves_ancestor_inventory_after_last_reference(self):
        self.exercise_shared_transcript()

    def test_shared_transcript_retry_after_unlink(self):
        self.exercise_shared_transcript("unlink")

    def test_shared_transcript_retry_after_commit(self):
        self.exercise_shared_transcript("commit")

    def test_shared_transcript_retry_after_final_save_failure(self):
        self.exercise_shared_transcript("final")

    def test_shared_transcript_cleanup_checks_content_and_scope(self):
        self.exercise_shared_transcript("before_unlink")

    def exercise_shared_transcript(self, interrupt=None):
        old = f"data/transcripts/{GROUP}/shared.txt"
        old_srt = old.replace(".txt", ".srt")
        for i, keys in enumerate((["p1", "p2"], ["p1"], ["p2"], ["p2"])):
            tag = self.tags[i]
            db = self.root / f"shared-{i}.db"
            _make_asr_db(db, [(GROUP, key, "title") for key in keys])
            rel = f"data/transcripts/{GROUP}/{keys[0]}.txt" if i else old
            with closing(sqlite3.connect(db)) as con, con:
                con.execute("ALTER TABLE media_items ADD COLUMN txt_path TEXT")
                con.execute("ALTER TABLE media_items ADD COLUMN srt_path TEXT")
                con.execute("UPDATE media_items SET txt_path=?, srt_path=?", (rel, rel.replace(".txt", ".srt")))
            text = self.root / f"shared-{i}.txt"
            text.write_bytes(str(i).encode())
            _stage_release(self.root / tag, module="asr", tag=tag, release_type="delta" if i else "base",
                           db_file=db, db_arcname=f"data/db/deltas/{tag}.db" if i else "data/db/asr_pipeline.db",
                           extra_files=[(text, rel), (text, rel.replace(".txt", ".srt"))],
                           base_tag=self.tags[0], parent_tag=self.tags[i-1], sequence=i)
            if i == 2 and interrupt:
                save = restore.save_restore_state
                unlink = Path.unlink

                def fail_save(path, state):
                    if tag in state["releases"] and (interrupt == "commit" or not state.get("pending_cleanup")):
                        raise OSError("interrupted after commit")
                    save(path, state)

                def fail_unlink(path, *args, **kwargs):
                    if path == self.dest.resolve() / old and interrupt == "before_unlink":
                        raise OSError("interrupted before unlink")
                    unlink(path, *args, **kwargs)
                    if path == self.dest.resolve() / old_srt and interrupt == "unlink":
                        raise OSError("interrupted after unlink")

                failure = (patch.object(Path, "unlink", fail_unlink) if interrupt.endswith("unlink")
                           else patch.object(restore, "save_restore_state", fail_save))
                with failure, self.assertRaisesRegex(OSError, "interrupted"):
                    self.apply_release(i)
                self.assertEqual((self.dest / old).exists(), interrupt != "final")
                self.assertEqual((self.dest / old_srt).exists(), interrupt == "commit")
                if interrupt == "before_unlink":
                    path = self.dest / old
                    path.write_bytes(b"local change")
                    with self.assertRaisesRegex(RuntimeError, "Modified cleanup target"):
                        self.apply_release(i)
                    self.assertEqual(path.read_bytes(), b"local change")
                    path.write_bytes(b"0")
                    original = self.state_path.read_bytes()
                    for name in ("../shared.txt", "data/db/asr_pipeline.db", f"data/polished/{GROUP}/file.md"):
                        state = json.loads(original)
                        state["pending_cleanup"]["asr"]["files"] = {name: restore.sha256_file(path)}
                        restore.save_restore_state(self.state_path, state)
                        with self.assertRaisesRegex(ValueError, "Invalid pending cleanup"):
                            self.apply_release(i)
                    self.state_path.write_bytes(original)
            self.apply_release(i)
            self.assertNotIn("pending_cleanup", restore.load_restore_state(self.state_path))
            self.assertEqual((self.dest / old).exists(), i < 2)
            self.assertEqual((self.dest / old_srt).exists(), i < 2)
            if i == 1:
                (self.dest / old).unlink()
                with self.assertRaisesRegex(RuntimeError, "Missing restored file"):
                    self.apply_release(i)
                (self.dest / old).write_bytes(b"0")
        self.assertEqual((self.dest / rel).read_bytes(), b"3")

    def test_replay_checks_linked_text_before_applying_sql(self):
        self.apply_release(0)
        self.apply_release(1)
        before = self.state_path.read_bytes()
        external = self.root / "outside.txt"
        external.write_bytes(b"keep")
        path = self.dest / "data/transcripts" / GROUP / "a.txt"
        path.unlink()
        os.link(external, path)
        with self.assertRaisesRegex(RuntimeError, "Linked"):
            self.apply_release(2)
        self.assertEqual(external.read_bytes(), b"keep")
        self.assertEqual(self.state_path.read_bytes(), before)
        with closing(sqlite3.connect(restore.main_database_path(self.dest, "asr"))) as db:
            self.assertEqual(dict(db.execute("SELECT video_id,title FROM media_items")), self.snapshots[1])

    def test_unicode_separators_survive_verified_changes(self):
        for i, sep in enumerate(("\u0085", "\u2028", "\u2029")):
            tag = self.tags[i]
            _stage_release(self.root / tag, tag=tag, module="asr", release_type="delta" if i else "base",
                           db_file=self.root / f"{i}.db", base_tag=self.tags[0], sequence=i,
                           parent_tag=self.tags[i-1], changes=[{"title": "甲" + sep + "乙"}, {"title": "丙"}],
                           db_arcname=f"data/db/deltas/{tag}.db" if i else "data/db/asr_pipeline.db")
            self.apply_release(i, "db")
            with closing(sqlite3.connect(self.dest / "data/db/asr_pipeline.db")) as db:
                self.assertEqual(dict(db.execute("SELECT video_id,title FROM media_items")), self.snapshots[i])

    def test_conflicting_changes_sum_preserves_applied_chain(self):
        self.apply_release(0)
        self.apply_release(1)
        before = self.state_path.read_bytes()
        folder = self.root / self.tags[0]
        sums = folder / "SHA256SUMS.txt"
        digest = restore.sha256_file(folder / "CHANGES.jsonl")
        sums.write_bytes(sums.read_bytes().replace(digest.encode(), b"0" * 64))
        for skip in (False, True):
            with self.subTest(skip_verify=skip):
                with self.assertRaisesRegex(ValueError, "Manifest/checksum mismatch"):
                    self.apply_release(0, skip_verify=skip)
                self.assertEqual(self.state_path.read_bytes(), before)
                self.check_rows(1)

    def test_restore_uses_verified_archive_when_path_changes(self):
        # Model a path replacement portably, even when Windows denies renaming open files.
        original = restore.tarfile.open
        verified, opened = set(), []
        verify = restore.verify_file
        replacement = next((self.root / self.tags[2]).glob("*-bili-light.tar.gz"))

        def remember(path, expected, **kwargs):
            verify(path, expected, **kwargs)
            verified.add(path)

        def open_archive(name=None, mode="r", fileobj=None, **kwargs):
            if fileobj is None and name in verified and name.name.endswith("-bili-light.tar.gz"):
                name = replacement
            if fileobj is not None:
                opened.append(fileobj)
            return original(name, mode, fileobj=fileobj, **kwargs)

        with patch.object(restore, "verify_file", remember), patch.object(restore.tarfile, "open", open_archive):
            for i in (0, 1):
                self.apply_release(i)
                self.assertIn(next((self.root / self.tags[i]).glob("*-bili-light.tar.gz")), verified)
                self.assertEqual((self.dest / "data/transcripts" / GROUP / "a.txt").read_bytes(),
                                 b"original", "reopened archive path after verification")
                self.check_rows(i)
                self.assertEqual(len(opened), 2 * (i + 1))
                self.assertTrue(all(handle.closed for handle in opened))
            bad = next((self.root / self.tags[2]).glob("*-bili-light.tar.gz"))
            bad.write_bytes(b"incomplete")
            with self.assertRaisesRegex(RuntimeError, "SHA-256 mismatch"):
                self.apply_release(2)
            self.assertTrue(all(handle.closed for handle in opened))
            self.check_rows(1)

    def test_restore_parses_the_verified_control_bytes(self):
        verify = restore.verify_file
        expected_digest = restore.sha256_file(self.root / self.tags[0] / "MANIFEST.json")
        for name in ("MANIFEST.json", "CHANGES.jsonl"):
            path = self.root / self.tags[0] / name
            original = path.read_bytes()
            changed = []

            def replace_after_verification(file, expected, **kwargs):
                verify(file, expected, **kwargs)
                if file == path:
                    changed.append(file)
                    path.write_bytes(b"not the verified document")

            try:
                with self.subTest(name=name), patch.object(restore, "verify_file", replace_after_verification):
                    self.apply_release(0)
                    self.assertEqual(changed, [path])
                    self.check_rows(0)
                    self.assertEqual(self.state()[self.tags[0]]["manifest_sha256"],
                                     expected_digest)
            finally:
                path.write_bytes(original)

    def test_wrong_chain_and_narrow_parent_rejected_before_merge(self):
        self.apply_release(0, "db")
        with self.assertRaisesRegex(ValueError, "scope"):
            self.apply_release(1)
        self.apply_release(0)
        self.apply_release(1)
        manifest = self.root / self.tags[2] / "MANIFEST.json"
        original = json.loads(manifest.read_bytes())
        for field, wrong in (("sequence", 4), ("parent_tag", self.tags[0]), ("base_tag", self.tags[1])):
            with self.subTest(field=field):
                manifest.write_text(json.dumps({**original, field: wrong}), encoding="utf-8")
                sums = manifest.with_name("SHA256SUMS.txt")
                sums.write_text(restore.sha256_file(manifest) + "  MANIFEST.json\n", encoding="utf-8")
                with self.assertRaisesRegex(ValueError, "dependency"):
                    self.apply_release(2)
                self.check_rows(1)
