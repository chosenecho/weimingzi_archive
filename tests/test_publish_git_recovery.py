"""Publication recovery against real temporary Git repositories; no network."""
from __future__ import annotations

import shutil
import subprocess
import tempfile
import unittest
from unittest import mock
from pathlib import Path

import test_publish_recovery as fixtures

ps = fixtures.ps


class LocalGitBackend(ps.PublishBackend):
    def __init__(self, root):
        super().__init__(root, "fixture/archive")
        self.assets = fixtures.FakeBackend(root)
        self.fault = None

    def ensure_clean(self):
        if self.status_paths():
            raise RuntimeError("dirty")

    def trip(self, stage):
        if self.fault == stage:
            self.fault = None
            raise RuntimeError("injected interruption: " + stage)

    def release(self, tag):
        return self.assets.release(tag)

    def create_draft(self, package, parent):
        self.assets.create_draft(package, parent)
        self.trip("create")

    def asset_matches(self, package, local, remote):
        return self.assets.asset_matches(package, local, remote)

    def upload(self, package, asset, replace):
        self.assets.upload(package, asset, replace)

    def make_public(self, package):
        self.assets.make_public(package)
        if getattr(self, "on_public", None):
            self.on_public()
        self.trip("public")

    def merge_remote(self, remote, committed):
        self.trip("before_merge")
        super().merge_remote(remote, committed)
        self.trip("after_merge")

    def commit(self, txid, paths):
        result = super().commit(txid, paths)
        self.trip("commit")
        return result

    def push(self):
        self.trip("before_push")
        super().push()
        self.trip("after_push")


@unittest.skipUnless(shutil.which("git"), "Git required")
class RealGitRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.fixture = fixtures.PublishRecoveryTests("test_publication_order_and_no_duplicate_resume")
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.root = self.fixture.root
        self.extra = tempfile.TemporaryDirectory()
        self.addCleanup(self.extra.cleanup)
        self.origin = Path(self.extra.name) / "origin.git"
        self.other = Path(self.extra.name) / "other"
        self.git(self.root, "init", "-b", "main")
        self.git(self.root, "config", "user.name", "Fixture")
        self.git(self.root, "config", "user.email", "fixture@example.invalid")
        (self.root / ".gitignore").write_text(".state/\nrelease_dist/\n")
        (self.root / "catalog/releases.json").write_text('{"streams": {"asr": []}}\n')
        self.git(self.root, "add", ".")
        self.git(self.root, "commit", "-m", "fixture")
        self.git(self.root, "init", "--bare", str(self.origin))
        self.git(self.root, "remote", "add", "origin", str(self.origin))
        self.git(self.root, "push", "origin", "main")
        self.git(self.root, "clone", "-b", "main", str(self.origin), str(self.other))
        self.git(self.other, "config", "user.name", "Other")
        self.git(self.other, "config", "user.email", "other@example.invalid")
        self.backend = LocalGitBackend(self.root)
        self.fixture.backend = self.backend

    def git(self, root, *args):
        result = subprocess.run(["git", *args], cwd=root, capture_output=True, text=True)
        if result.returncode:
            self.fail(f"Git fixture failed: {args}: {result.stderr}")
        return result.stdout.strip()

    def advance(self, name="unrelated.txt", content="someone else's work\n"):
        (self.other / name).write_text(content)
        self.git(self.other, "add", "--", name)
        self.git(self.other, "commit", "-m", "independent update")
        self.git(self.other, "push", "origin", "main")
        return self.git(self.other, "rev-parse", "HEAD")

    def interrupt(self, stage):
        self.backend.fault = stage
        with self.assertRaisesRegex(RuntimeError, "injected interruption"):
            self.fixture.publish()

    def test_unrelated_remote_advance_resumes_before_metadata(self):
        self.interrupt("public")
        self.advance()
        self.assertTrue(self.fixture.resume())
        self.assertEqual(self.fixture.state()["phase"], "complete")
        self.assertEqual((self.root / "unrelated.txt").read_text(), "someone else's work\n")
        self.assertEqual((self.root / "catalog/value.json").read_text(), "new")

    def test_unrelated_remote_advance_resumes_after_commit(self):
        self.interrupt("before_push")
        self.advance()
        self.assertTrue(self.fixture.resume())
        self.assertEqual(self.fixture.state()["phase"], "complete")
        self.assertEqual((self.root / "unrelated.txt").read_text(), "someone else's work\n")
        messages = self.git(self.root, "log", "--format=%s")
        self.assertEqual(messages.count("publish transaction"), 1)

    def test_remote_chain_conflict_preserves_journal_and_metadata(self):
        self.interrupt("public")
        before = self.fixture.state()
        self.advance("catalog/releases.json", '{"streams": {"asr": ["new-chain"]}}\n')
        with self.assertRaisesRegex(RuntimeError, "conflict|changed"):
            self.fixture.resume()
        self.assertEqual(self.fixture.state(), before)
        self.assertEqual((self.root / "catalog/value.json").read_text(), "old")

    def test_remote_metadata_rename_is_a_conflict(self):
        self.interrupt("public")
        before = self.fixture.state()
        self.git(self.other, "mv", "catalog/value.json", "catalog/renamed.json")
        self.git(self.other, "commit", "-m", "rename metadata")
        self.git(self.other, "push", "origin", "main")
        with self.assertRaisesRegex(RuntimeError, "conflict"):
            self.fixture.resume()
        self.assertEqual(self.fixture.state(), before)
        self.assertEqual((self.root / "catalog/value.json").read_text(), "old")

    def test_remote_metadata_conflict_preserves_journal(self):
        self.interrupt("public")
        before = self.fixture.state()
        self.advance("catalog/value.json", "other publication")
        with self.assertRaisesRegex(RuntimeError, "conflict|changed"):
            self.fixture.resume()
        self.assertEqual(self.fixture.state(), before)
        self.assertEqual((self.root / "catalog/value.json").read_text(), "old")

    def test_remote_descendant_after_lost_push_response_is_complete(self):
        self.interrupt("after_push")
        self.git(self.other, "pull", "--ff-only", "origin", "main")
        remote = self.advance()
        self.assertTrue(self.fixture.resume())
        self.assertEqual(self.fixture.state()["phase"], "complete")
        self.assertEqual(self.backend.remote_head(), remote)

    def test_dirty_edit_is_preserved_before_remote_integration(self):
        self.interrupt("public")
        self.advance()
        (self.root / "user.txt").write_text("keep me")
        with self.assertRaisesRegex(RuntimeError, "Unrelated"):
            self.fixture.resume()
        self.assertEqual((self.root / "user.txt").read_text(), "keep me")
        self.assertFalse((self.root / "unrelated.txt").exists())

    def test_already_fast_forwarded_checkout_can_resume(self):
        self.interrupt("public")
        remote = self.advance()
        self.git(self.root, "pull", "--ff-only", "origin", "main")
        self.assertEqual(self.backend.head(), remote)
        self.assertTrue(self.fixture.resume())
        self.assertEqual(self.fixture.state()["phase"], "complete")

    def test_remote_advance_during_publication_resumes(self):
        self.backend.on_public = self.advance
        with self.assertRaisesRegex(RuntimeError, "Git history changed"):
            self.fixture.publish()
        self.backend.on_public = None
        self.assertEqual((self.root / "catalog/value.json").read_text(), "old")
        self.assertTrue(self.fixture.resume())
        self.assertEqual(self.fixture.state()["phase"], "complete")

    def test_partly_applied_metadata_survives_remote_fast_forward(self):
        save = ps._save

        def interrupt_save(path, state, phase):
            save(path, state, phase)
            if phase == "metadata_applied":
                raise RuntimeError("injected metadata apply interruption")

        with mock.patch.object(ps, "_save", side_effect=interrupt_save):
            with self.assertRaisesRegex(RuntimeError, "metadata apply interruption"):
                self.fixture.publish()
        self.advance()
        self.assertTrue(self.fixture.resume())
        self.assertEqual((self.root / "catalog/value.json").read_text(), "new")
        self.assertEqual(self.fixture.state()["phase"], "complete")

    def test_remote_descendant_still_protects_dirty_metadata(self):
        self.interrupt("after_push")
        self.git(self.other, "pull", "--ff-only", "origin", "main")
        self.advance()
        (self.root / "catalog/value.json").write_text("independent edit")
        before = self.fixture.state()
        with self.assertRaisesRegex(RuntimeError, "Independent edit"):
            self.fixture.resume()
        self.assertEqual(self.fixture.state(), before)
        self.assertEqual((self.root / "catalog/value.json").read_text(), "independent edit")

    def test_merge_intent_recovers_before_and_after_git_response(self):
        for initial in ("public", "before_push"):
            for crash in ("before_merge", "after_merge"):
                with self.subTest(initial=initial, crash=crash):
                    case = RealGitRecoveryTests("test_unrelated_remote_advance_resumes_after_commit")
                    case.setUp()
                    try:
                        case.interrupt(initial)
                        case.advance()
                        case.backend.fault = crash
                        with case.assertRaisesRegex(RuntimeError, "injected interruption"):
                            case.fixture.resume()
                        case.assertIn("integration", case.fixture.state())
                        case.assertTrue(case.fixture.resume())
                        case.assertNotIn("integration", case.fixture.state())
                        case.assertEqual(case.fixture.state()["phase"], "complete")
                        case.assertEqual(case.git(case.root, "log", "--format=%s").count("publish transaction"), 1)
                    finally:
                        case.doCleanups()

    def test_lost_commit_response_then_manual_push_is_recognized(self):
        self.interrupt("commit")
        self.git(self.root, "push", "origin", "main")
        self.assertTrue(self.fixture.resume())
        self.assertEqual(self.fixture.state()["phase"], "complete")
        self.assertEqual(self.git(self.root, "log", "--format=%s").count("publish transaction"), 1)

    def test_commit_response_crash_then_remote_advance(self):
        self.interrupt("commit")
        self.advance()
        self.assertTrue(self.fixture.resume())
        self.assertEqual(self.fixture.state()["phase"], "complete")
        self.assertEqual(self.git(self.root, "log", "--format=%s").count("publish transaction"), 1)
