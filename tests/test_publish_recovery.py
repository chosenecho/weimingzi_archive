"""Exercise interruption recovery without invoking GitHub or the real checkout."""
from __future__ import annotations

import copy
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import publish_state as ps


class FakeBackend:
    def __init__(self, root):
        self.root = root
        self.local = self.remote = "parent"
        self.releases = {}
        self.events = []
        self.fault = None
        self.created_commits = 0
        self.expected_id = None

    def trip(self, stage):
        self.events.append(stage)
        if self.fault == stage:
            self.fault = None
            raise RuntimeError("injected interruption: " + stage)

    def ensure_clean(self):
        if self.status_paths():
            raise RuntimeError("dirty")

    def head(self):
        return self.local

    def remote_head(self):
        return self.remote

    def fetch_remote(self, expected):
        if expected not in ("parent", "publication-commit"):
            raise RuntimeError("Remote main changed outside this transaction")

    def contains(self, ancestor, descendant):
        return ancestor == descendant or (ancestor == "parent" and descendant == "publication-commit")

    def transaction_commit(self, txid, parent):
        if self.local == parent:
            return None
        if self.expected_id != txid:
            raise RuntimeError("HEAD changed")
        return self.local

    def status_paths(self):
        # Check explicit simulated user changes; metadata writes are separately
        # byte-checked by the state module itself.
        return getattr(self, "dirty", [])

    def release(self, tag):
        return copy.deepcopy(self.releases.get(tag))

    def create_draft(self, package, parent):
        self.releases[package["tag"]] = {"draft": True, "assets": []}
        self.trip("create")

    def asset_matches(self, package, local, remote):
        return local["sha256"] == remote["digest"] and local["size"] == remote["size"]

    def upload(self, package, asset, replace):
        entries = self.releases[package["tag"]]["assets"]
        entries[:] = [x for x in entries if x["name"] != asset["name"]]
        entries.append({"name": asset["name"], "size": asset["size"], "digest": asset["sha256"]})
        self.trip("upload")

    def make_public(self, package):
        # The live catalog must not advance before assets are public.
        assert (self.root / "catalog" / "value.json").read_text() == "old"
        self.releases[package["tag"]]["draft"] = False
        self.trip("public")

    def commit(self, txid, paths):
        assert all(not r["draft"] for r in self.releases.values())
        self.created_commits += 1
        self.expected_id = txid
        self.local = "publication-commit"
        self.trip("commit")
        return self.local

    def push(self):
        self.trip("before_push")
        self.remote = self.local
        self.trip("after_push")


class PublishRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        (self.root / "catalog").mkdir()
        (self.root / "catalog" / "value.json").write_text("old")
        self.out = self.root / "release_dist" / "asr-delta-2020.01.01-2020.01.01"
        self.out.mkdir(parents=True)
        arc = self.out / "asr-text.tar.gz"
        arc.write_bytes(b"fixture asset")
        sha = ps.sha256_file(arc)
        self.manifest = {
            "schema_version": 1, "release_type": "delta",
            "base_tag": "asr-base-2017.12.14-2026.07.17",
            "tag": self.out.name, "repo": "fixture/archive",
            "modules": ["asr"], "groups": ["bili_23191782"],
            "date_range": {"start": "2020-01-01", "end": "2020-01-01"},
            "assets": [{"name": arc.name, "module": "asr", "group": "bili_23191782", "tier": "light", "kind": "text+srt", "archive_bytes": arc.stat().st_size, "raw_bytes": 13, "files": 1, "sha256": sha}],
            "total_archive_bytes": arc.stat().st_size, "total_raw_bytes": 13,
        }
        mp = self.out / "MANIFEST.json"
        mp.write_text(json.dumps(self.manifest))
        (self.out / "SHA256SUMS.txt").write_text(f"{ps.sha256_file(mp)}  MANIFEST.json\n{sha}  {arc.name}\n")
        self.pkg = {"tag": self.out.name, "out_dir": self.out, "manifest": self.manifest, "title": "Fixture"}
        self.backend = FakeBackend(self.root)

    def callback(self, shadow):
        (shadow / "catalog" / "value.json").write_text("new")

    def publish(self, **kwargs):
        ps.publish_packages([self.pkg], self.root, "fixture/archive", self.callback, keep_dist=True, backend=self.backend, **kwargs)

    def resume(self, **kwargs):
        return ps.recover_pending(self.root, "fixture/archive", backend=self.backend, **kwargs)

    def state(self):
        p = next((self.root / ".state" / "publish").glob("*.json"))
        return json.loads(p.read_text())

    def test_publication_order_and_no_duplicate_resume(self):
        self.publish()
        self.assertEqual(self.state()["phase"], "complete")
        self.assertEqual((self.root / "catalog" / "value.json").read_text(), "new")
        self.assertEqual(self.backend.remote, self.backend.local)
        self.assertFalse(self.resume())
        self.assertEqual(self.backend.created_commits, 1)

    def test_each_remote_interruption_resumes_without_duplicate_commit(self):
        for stage in ("create", "upload", "public", "commit", "before_push", "after_push"):
            with self.subTest(stage=stage):
                # Each subcase owns a fresh transaction and repository.
                case = PublishRecoveryTests("test_publication_order_and_no_duplicate_resume")
                case.setUp()
                try:
                    case.backend.fault = stage
                    with case.assertRaises(RuntimeError):
                        case.publish()
                    case.assertTrue(case.resume())
                    case.assertEqual(case.state()["phase"], "complete")
                    case.assertEqual(case.backend.created_commits, 1)
                    case.assertEqual(len(case.backend.releases), 1)
                finally:
                    case.doCleanups()

    def test_unrelated_user_edit_is_preserved(self):
        self.backend.fault = "public"
        with self.assertRaises(RuntimeError):
            self.publish()
        (self.root / "catalog" / "value.json").write_text("user edit")
        with self.assertRaisesRegex(RuntimeError, "Independent edit"):
            self.resume()
        self.assertEqual((self.root / "catalog" / "value.json").read_text(), "user edit")

    def test_changed_asset_is_detected_before_resume(self):
        self.backend.fault = "create"
        with self.assertRaises(RuntimeError):
            self.publish()
        (self.out / "asr-text.tar.gz").write_bytes(b"changed")
        with self.assertRaisesRegex(ValueError, "asset changed"):
            self.resume()

    def test_published_asset_never_clobbered(self):
        self.backend.releases[self.pkg["tag"]] = {"draft": False, "assets": []}
        with self.assertRaisesRegex(RuntimeError, "immutable"):
            self.publish()
        self.assertEqual((self.root / "catalog" / "value.json").read_text(), "old")
        self.assertNotIn("upload", self.backend.events)

    def test_remote_main_advancement_requires_reconciliation(self):
        self.backend.fault = "create"
        with self.assertRaises(RuntimeError):
            self.publish()
        self.backend.remote = "someone-else"
        with self.assertRaisesRegex(RuntimeError, "Remote main changed"):
            self.resume()
        self.assertEqual((self.root / "catalog" / "value.json").read_text(), "old")

    def test_draft_requires_explicit_resume(self):
        self.publish(draft=True)
        self.assertEqual(self.state()["phase"], "uploaded")
        self.assertEqual((self.root / "catalog" / "value.json").read_text(), "old")
        self.assertFalse(self.resume())
        self.assertTrue(self.resume(tag=self.pkg["tag"]))
        self.assertEqual(self.state()["phase"], "complete")

    def test_pending_intentional_draft_blocks_new_transactions(self):
        self.publish(draft=True)
        with self.assertRaisesRegex(RuntimeError, "Pending draft"):
            self.publish()
        self.assertEqual(len(list((self.root / ".state/publish").glob("*.json"))), 1)
        self.assertTrue(self.resume(tag=self.pkg["tag"]))

    def test_package_only_cannot_replace_pending_draft_assets(self):
        from export_policy import capture_baseline_context
        self.publish(draft=True)
        before = ps.sha256_file(self.out / "asr-text.tar.gz")
        for stream in ("asr", "archive"):
            with self.subTest(stream=stream), self.assertRaisesRegex(RuntimeError, "unfinished publication"):
                capture_baseline_context(self.out, self.root, stream)
        for target in (self.out / "nested", self.out.parent):
            with self.assertRaisesRegex(RuntimeError, "unfinished publication"):
                ps.assert_staging_available(self.root, target)
        ps.assert_staging_available(self.root, self.root / "unrelated-staging")
        self.assertEqual(ps.sha256_file(self.out / "asr-text.tar.gz"), before)
        self.assertFalse((self.out / "PACKAGE_CONTEXT.json").exists())
        self.assertTrue(self.resume(tag=self.pkg["tag"]))
        capture_baseline_context(self.out, self.root, "asr")
        self.assertTrue((self.out / "PACKAGE_CONTEXT.json").exists())

    def test_committed_metadata_revert_is_preserved(self):
        self.backend.fault = "before_push"
        with self.assertRaises(RuntimeError):
            self.publish()
        (self.root / "catalog/value.json").write_text("old")
        with self.assertRaisesRegex(RuntimeError, "Independent edit"):
            self.resume()
        self.assertEqual((self.root / "catalog/value.json").read_text(), "old")
        self.assertEqual(self.backend.remote, "parent")

    def test_publication_lock_prevents_concurrent_entrypoints(self):
        with ps._publication_lock(self.root):
            with self.assertRaisesRegex(RuntimeError, "Another publication"):
                self.resume()
        self.publish()

    def test_callback_does_not_mutate_live_metadata(self):
        def bad_callback(shadow):
            (shadow / "catalog" / "value.json").write_text("partial")
            raise ValueError("injected metadata generation failure")
        with self.assertRaises(ValueError):
            ps.publish_packages([self.pkg], self.root, "fixture/archive", bad_callback, backend=self.backend)
        self.assertEqual((self.root / "catalog" / "value.json").read_text(), "old")
        self.assertEqual(self.backend.events, [])

    def test_path_traversal_is_rejected(self):
        for path in ("../outside", "C:/outside", "/absolute", "catalog/../../outside", "catalog\\outside"):
            with self.subTest(path=path), self.assertRaises(ValueError):
                ps._metadata_target(self.root, path)

    def test_backend_release_finds_draft_via_list_fallback(self):
        backend = ps.PublishBackend(self.root, "fixture/archive")
        calls = []

        def fake_run(args, *, missing_ok=False):
            calls.append(args)
            if args[:2] == ["gh", "api"] and "/releases/tags/" in args[2]:
                return None
            if args[:2] == ["gh", "api"] and "/releases?per_page=100" in args[2]:
                return json.dumps([[{"id": 42, "tag_name": "polished-base-2017.12.14-2026.11.26", "draft": True}]])
            if args[:2] == ["gh", "api"] and "/releases/42/assets" in args[2]:
                return json.dumps([[{"name": "MANIFEST.json", "size": 10}]])
            raise AssertionError(f"Unexpected call: {args}")

        backend.run = fake_run  # type: ignore[method-assign]
        rel = backend.release("polished-base-2017.12.14-2026.11.26")
        self.assertIsNotNone(rel)
        self.assertEqual(rel["id"], 42)
        self.assertTrue(rel["draft"])
        self.assertEqual(rel["assets"], [{"name": "MANIFEST.json", "size": 10}])
        self.assertEqual(len(calls), 3)


if __name__ == "__main__":
    unittest.main()
