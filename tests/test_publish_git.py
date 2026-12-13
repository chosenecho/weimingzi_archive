"""Publication faults against disposable Git repositories and a simulated Release."""
from __future__ import annotations

import json
import os
import shlex
import time
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import publish_state as ps
import baseline
import release_metadata


UNIT = Path(__file__).resolve().parents[1] / "systemd/weimingzi-publish.service"


def service_home():
    section = None
    env = {}
    for line in UNIT.read_text(encoding="utf8").splitlines():
        if line.startswith("["):
            section = line
        elif section == "[Service]" and line.startswith("Environment="):
            for assignment in shlex.split(line.partition("=")[2]):
                key, _, value = assignment.partition("=")
                env[key] = value
    return env.get("HOME")


class ServiceEnvironment(unittest.TestCase):
    def test_unset_caller_home_uses_service_home(self):
        # Check the deployed unit without sourcing its private EnvironmentFile.
        self.assertEqual(service_home(), "/root", "missing explicit service HOME")
        with tempfile.TemporaryDirectory() as td:
            home = Path(td) / service_home().lstrip("/")
            home.mkdir()
            # Relocate the declared home into the fixture, never read real user settings.
            (home / ".gitconfig").write_text("[archive]\n  marker = isolated\n", encoding="utf8")
            env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
            env.update(HOME=str(home), XDG_CONFIG_HOME=td, GIT_CONFIG_NOSYSTEM="1", GIT_ALLOW_PROTOCOL="file")
            value = subprocess.check_output(["git", "config", "--global", "--get", "archive.marker"],
                                            cwd=td, env=env, text=True)
            self.assertEqual(value.strip(), "isolated")


class LocalBackend(ps.PublishBackend):
    def __init__(self, root):
        super().__init__(root, "fixture/archive")
        self.release = None
        self.creates = 0
        self.fault = None

    def get_release(self, tag):
        return self.release

    def create_release(self, tag, title, notes, files, draft):
        self.creates += 1
        self.release = dict(isDraft=False, assets=[dict(name=p.name) for p in files])

    def run(self, args, **kwargs):
        if args[0] != "git":
            raise AssertionError("Only local Git operations are allowed")
        stage = args[1]
        if self.fault == "before_" + stage:
            raise RuntimeError("interrupted")
        result = super().run(args, **kwargs)
        if self.fault == "after_" + stage:
            raise RuntimeError("interrupted")
        return result


class PublishGit(unittest.TestCase):
    def setUp(self):
        run = subprocess.run

        def local(*args, **kwargs):
            clean = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
            clean.update(GIT_ALLOW_PROTOCOL="file", GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull)
            if kwargs.get("env"):
                clean["GIT_INDEX_FILE"] = kwargs["env"]["GIT_INDEX_FILE"]
            kwargs["env"] = clean
            return run(*args, **kwargs)

        env = patch.object(subprocess, "run", local)
        env.start()
        self.addCleanup(env.stop)
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.remote = self.root / "origin.git"
        self.repo = self.root / "repo"
        self.repo.mkdir()
        self.git("init", "-q", "-b", "main")
        self.git("config", "user.name", "Local test")
        self.git("config", "user.email", "test@example.invalid")
        self.git("init", "--bare", "-q", "-b", "main", str(self.remote))
        self.git("remote", "add", "origin", str(self.remote))
        self.value = self.repo / "catalog/value"
        self.value.parent.mkdir()
        self.value.write_text("old")
        self.git("add", "catalog")
        self.git("commit", "-qm", "base")
        self.git("push", "-qu", "origin", "main")
        self.base = self.git("rev-parse", "HEAD")
        self.backend = LocalBackend(self.repo)
        self.tag = "asr-base-2026.01.01-2026.01.02"

    def git(self, *args):
        return subprocess.check_output(["git", *args], cwd=self.repo, text=True).strip()

    def publish(self, callback=None):
        asset = self.root / "fixture"
        asset.write_bytes(b"fixture")
        verified = self.tag, self.tag, self.root, {asset: ps.sha256_file(asset)}
        with patch.object(ps, "_verify_package", return_value=verified):
            ps.publish_packages([dict(tag=self.tag)], self.repo, self.backend.repo,
                                callback or self.update, backend=self.backend, keep_dist=True)

    @staticmethod
    def update(root):
        (root / "catalog/value").write_text("new")

    def test_multistream_retry_resumes_partial_release(self):
        tags = [self.tag.replace("asr", stream) for stream in ("asr", "archive", "polished")]
        packages = []
        for tag in tags:
            out = self.root / tag
            out.mkdir()
            change = release_metadata.write_changes(out, [])
            release_metadata.write_controls(out, dict(tag=tag, schema_version=2, db_schema_version=1,
                                                       assets=[], changes=change))
            packages.append(dict(tag=tag, out_dir=out))

        releases, events = {}, []

        def upload(tag, files):
            for file in files:
                events.append((tag, file.name))
                releases[tag]["assets"].append(dict(name=file.name, digest="sha256:" + ps.sha256_file(file)))

        def create(tag, title, notes, files, draft):
            self.assertNotIn(tag, releases)
            releases[tag] = dict(isDraft=tag == tags[1], assets=[])
            if tag == tags[1]:
                upload(tag, files[:1])
                raise RuntimeError("lost response")
            upload(tag, files)

        def promote(tag):
            releases[tag]["isDraft"] = False
            raise RuntimeError("draft promoted")

        self.backend.get_release = releases.get
        self.backend.create_release = create
        def lose_upload_response(tag, files):
            upload(tag, files)
            raise RuntimeError("upload response lost")

        self.backend.upload_assets = lose_upload_response
        self.backend.publish_draft = promote
        with self.assertRaisesRegex(RuntimeError, "lost response"):
            ps.publish_packages(packages, self.repo, self.backend.repo, self.update,
                                backend=self.backend, keep_dist=True)
        journal = self.repo / ".git/weimingzi-push.json"
        self.assertTrue(journal.is_file(), "partial release was forgotten")
        self.assertEqual(self.git("rev-parse", "HEAD"), self.base)

        def retry():
            with ps.publication_session(self.repo, self.backend.repo, {"asr", "archive", "polished"}, self.backend):
                pass

        before = events.copy()
        note = packages[-1]["out_dir"] / "RELEASE_NOTES.md"
        note.write_text("later edit")
        with self.assertRaisesRegex(ValueError, "changed"):
            retry()
        note.unlink()
        saved = releases.pop(tags[0])
        with self.assertRaisesRegex(RuntimeError, "release"):
            retry()
        releases[tags[0]] = saved
        asset = releases[tags[1]]["assets"][0]
        digest = asset["digest"]
        asset["digest"] = "sha256:" + "0" * 64
        with self.assertRaisesRegex(RuntimeError, "digest mismatch"):
            retry()
        asset["digest"] = digest
        self.assertEqual(events, before)
        with self.assertRaisesRegex(RuntimeError, "upload response lost"):
            retry()
        self.assertEqual(len(events), 6)
        self.assertEqual(self.value.read_text(), "old")
        with self.assertRaisesRegex(RuntimeError, "draft promoted"):
            retry()
        self.assertEqual(self.value.read_text(), "old")
        write = ps.atomic_write_json

        def lose_confirmation(path, plan):
            if len(plan["releases"]) == 3:
                raise OSError("journal interrupted")
            write(path, plan)

        with patch.object(ps, "atomic_write_json", lose_confirmation), self.assertRaisesRegex(OSError, "journal interrupted"):
            retry()
        self.assertEqual(self.value.read_text(), "old")
        retry()
        retry()
        self.assertFalse(journal.exists())
        self.assertEqual(len(events), 9)
        self.assertEqual(len(set(events)), 9)
        self.assertEqual(self.git("rev-parse", "HEAD^"), self.base)
        self.assertEqual(self.git("ls-remote", "origin", "refs/heads/main").split()[0],
                         self.git("rev-parse", "HEAD"))
        self.assertEqual(self.value.read_text(), "new")
        self.assertFalse(any(r["isDraft"] for r in releases.values()))

    def test_callback_failure_leaves_checkout_and_release_untouched(self):
        def fail(root):
            self.update(root)
            raise RuntimeError("stop generating")
        with self.assertRaisesRegex(RuntimeError, "stop generating"):
            self.publish(fail)
        self.assertEqual(self.value.read_text(), "old", "partial metadata reached checkout")
        self.assertEqual(self.backend.creates, 0)
        self.assertEqual(self.git("status", "--porcelain"), "")

    def test_configured_origin_survives_git_rewrites(self):
        destination = self.remote.as_uri()
        for prefix in ("https://github.com/", "git@github.com:", "ssh://git@github.com/"):
            for suffix in ("", ".git"):
                configured = prefix + self.backend.repo + suffix
                with self.subTest(origin=configured):
                    self.git("remote", "set-url", "origin", configured)
                    self.git("config", "url." + destination + ".insteadOf", configured)
                    self.assertEqual(self.git("config", "--get", "remote.origin.url"), configured)
                    self.assertEqual(self.git("remote", "get-url", "origin"), destination)
                    self.backend.ensure_clean_main()

    def test_changed_push_rewrite_blocks_pending_commit(self):
        configured = "https://github.com/" + self.backend.repo + ".git"
        self.git("remote", "set-url", "origin", configured)
        key = "url." + self.remote.as_uri() + ".insteadOf"
        self.git("config", key, configured)
        self.backend.fault = "before_push"
        with self.assertRaisesRegex(RuntimeError, "interrupted"):
            self.publish()
        self.backend.fault = None
        journal = self.repo / ".git/weimingzi-push.json"
        before = journal.read_bytes()
        committed = self.git("rev-parse", "HEAD")
        other = (self.root / "other.git").as_uri()
        self.git("config", "--unset", key)
        changed = "url." + other + ".insteadOf"
        self.git("config", changed, configured)
        for push_url in (None, other):
            if push_url:
                self.git("config", "--unset", changed)
                self.git("config", key, configured)
                self.git("config", "remote.origin.pushurl", push_url)
            self.assertEqual(self.git("config", "--get", "remote.origin.url"), configured)
            self.assertEqual(self.git("remote", "get-url", "--push", "origin"), other)
            with self.assertRaisesRegex(RuntimeError, "destination changed"):
                self.publish()
            self.assertEqual(journal.read_bytes(), before)
            self.assertEqual(self.git("rev-parse", "HEAD"), committed)
        self.git("config", "--unset", "remote.origin.pushurl")
        self.publish()
        self.assertEqual(self.git("ls-remote", "origin", "refs/heads/main").split()[0], committed)
        self.assertEqual(self.backend.creates, 1)

    def peer_clone(self):
        peer = self.root / "peer"
        self.git("clone", "-q", str(self.remote), str(peer))

        def other(*args):
            return self.git("-C", str(peer), *args)

        other("config", "user.name", "Peer")
        other("config", "user.email", "peer@example.invalid")
        return peer, other

    def test_remote_descendant_still_protects_dirty_metadata(self):
        self.backend.fault = "after_push"
        with self.assertRaisesRegex(RuntimeError, "interrupted"):
            self.publish()
        self.backend.fault = None
        journal = self.repo / ".git/weimingzi-push.json"
        before = journal.read_bytes()
        head = self.git("rev-parse", "HEAD")
        peer, other = self.peer_clone()
        for i in range(2):
            (peer / "README.md").write_text(f"remote edit {i}")
            other("add", "README.md")
            other("commit", "-qm", f"peer {i}")
            other("push", "-q", "origin", "main")
        remote = other("rev-parse", "HEAD")
        self.assertEqual(other("rev-parse", "HEAD~2"), head)

        def resume():
            with ps.publication_session(self.repo, self.backend.repo, {"asr"}, self.backend):
                pass

        self.value.write_text("independent edit")
        with self.assertRaisesRegex(RuntimeError, "clean working tree"):
            resume()
        self.assertEqual(self.value.read_text(), "independent edit")
        self.assertEqual(journal.read_bytes(), before)
        self.value.write_text("new")
        refs = self.git("show-ref")
        fetch_head = self.repo / ".git/FETCH_HEAD"
        fetch_head.write_bytes(b"prior fetch\n")
        for phase in ("before_ls-remote", "before_fetch", "after_fetch"):
            with self.subTest(phase=phase):
                self.backend.fault = phase
                with self.assertRaises(RuntimeError):
                    resume()
                self.assertEqual(journal.read_bytes(), before)
                self.assertEqual(self.git("show-ref"), refs)
        self.backend.fault = None
        resume()
        self.assertEqual(fetch_head.read_bytes(), b"prior fetch\n")
        self.assertEqual(self.git("show-ref"), refs)
        self.assertFalse(journal.exists())
        self.assertEqual(self.git("ls-remote", "origin", "refs/heads/main").split()[0], remote)
        self.assertEqual(self.git("rev-parse", "HEAD"), head)
        self.assertEqual(self.git("status", "--porcelain"), "")
        self.assertEqual(self.backend.creates, 1)

    def test_remote_acknowledgement_requires_one_stable_destination_and_tip(self):
        origin = self.backend.destination()
        url = str(self.remote)
        observed = self.base + "\trefs/heads/main"
        for urls, first, second in (
            ((url, url + ".other"), observed, observed),
            ((url + "\n" + url,) * 2, observed, observed),
            ((url, url), "", ""),
            ((url, url), observed + "\n" + observed, observed),
            ((url, url), observed.replace("main", "other"), observed),
            ((url, url), observed, ""),
            ((url, url), observed, observed.replace(self.base, "a" * len(self.base))),
        ):
            with self.subTest(urls=urls, first=first, second=second):
                with patch.object(self.backend, "git", side_effect=[*urls, first, second]):
                    self.assertFalse(self.backend.remote_contains(self.base, origin))

    def test_competing_clone_preserves_remote_and_pending_metadata(self):
        self.backend.fault = "before_push"
        with self.assertRaisesRegex(RuntimeError, "interrupted"):
            self.publish()
        self.backend.fault = None
        journal = self.repo / ".git/weimingzi-push.json"
        before = journal.read_bytes()
        pending = self.git("rev-parse", "HEAD")
        peer, other = self.peer_clone()
        for source, target in (("README.md", "README.md"), ("catalog/value", "catalog/value"),
                               ("catalog/value", "catalog/renamed")):
            with self.subTest(source=source, target=target):
                if source != target:
                    other("mv", source, target)
                (peer / target).write_text("peer " + target)
                other("add", target)
                other("commit", "-qm", "peer " + target)
                other("push", "-q", "origin", "main")
                remote = other("rev-parse", "HEAD")
                with self.assertRaisesRegex(RuntimeError, "git push"):
                    self.publish()
                self.assertEqual(self.git("ls-remote", "origin", "refs/heads/main").split()[0], remote)
                self.assertEqual(self.git("rev-parse", "HEAD"), pending)
                self.assertEqual(self.git("status", "--porcelain"), "")
                self.assertEqual(self.value.read_text(), "new")
                self.assertEqual(journal.read_bytes(), before)
                self.assertEqual(self.backend.creates, 1)

    def test_manual_push_after_interruption_reuses_commit(self):
        self.backend.fault = "after_commit"
        with self.assertRaisesRegex(RuntimeError, "interrupted"):
            self.publish()
        head = self.git("rev-parse", "HEAD")
        self.git("push", "-q", "origin", "main")
        self.backend.fault = None
        journal = self.repo / ".git/weimingzi-push.json"
        before = journal.read_bytes()
        published = self.value.read_bytes()
        for staged in (False, True):
            with self.subTest(staged=staged):
                self.value.write_text("independent edit")
                if staged:
                    self.git("add", "catalog/value")
                status = self.git("status", "--porcelain")
                with self.assertRaisesRegex(RuntimeError, "clean working tree"):
                    self.publish()
                self.assertEqual(self.value.read_text(), "independent edit")
                self.assertEqual(self.git("status", "--porcelain"), status)
                self.assertEqual(self.git("rev-parse", "HEAD"), head)
                self.assertEqual(self.git("ls-remote", "origin", "refs/heads/main").split()[0], head)
                self.assertEqual(journal.read_bytes(), before)
                self.assertEqual(self.backend.creates, 1)
                self.value.write_bytes(published)
                if staged:
                    self.git("add", "catalog/value")
        self.publish()
        self.assertEqual(self.git("rev-parse", "HEAD"), head)
        self.assertEqual(self.git("ls-remote", "origin", "refs/heads/main").split()[0], head)
        self.assertEqual(self.backend.creates, 1)
        self.assertFalse((self.repo / ".git/weimingzi-push.json").exists())

    def test_push_retry_reaches_original_commit(self):
        self.backend.fault = "before_push"
        with self.assertRaisesRegex(RuntimeError, "interrupted"):
            self.publish()
        committed = self.git("rev-parse", "HEAD")
        self.assertNotEqual(committed, self.base)
        self.backend.fault = None
        self.publish()
        self.assertEqual(self.git("rev-parse", "HEAD"), committed)
        self.assertEqual(self.git("ls-remote", "origin", "refs/heads/main").split()[0], committed,
                         "remote still points at baseline")
        self.assertEqual(self.backend.creates, 1)

    def test_retry_faults_at_each_git_boundary(self):
        for phase in ("before_read-tree", "after_read-tree", "before_commit", "after_commit", "after_push"):
            with self.subTest(phase=phase):
                base = self.git("rev-parse", "HEAD")
                expected = "new " + phase
                self.backend.fault = phase
                with self.assertRaisesRegex(RuntimeError, "interrupted"):
                    self.publish(lambda root: (root / "catalog/value").write_text(expected))
                self.assertTrue((self.repo / ".git/weimingzi-push.json").is_file())
                self.backend.fault = None
                with ps.publication_session(self.repo, self.backend.repo, {"asr"}, self.backend):
                    self.assertEqual(self.value.read_text(), expected)
                self.assertEqual(self.git("rev-parse", "HEAD^"), base)
                self.assertEqual(self.git("ls-remote", "origin", "refs/heads/main").split()[0],
                                 self.git("rev-parse", "HEAD"))
                self.assertEqual(self.git("status", "--porcelain"), "")
                self.assertFalse((self.repo / ".git/weimingzi-push.json").exists())
                self.assertEqual(self.backend.creates, 1)

    def test_pending_push_rejects_dirty_edit_wrong_scope_or_new_destination(self):
        self.backend.fault = "before_push"
        with self.assertRaisesRegex(RuntimeError, "interrupted"):
            self.publish()
        self.backend.fault = None
        journal = self.repo / ".git/weimingzi-push.json"
        before = journal.read_bytes()
        for streams in (set(), {"archive"}, {"polished"}):
            with self.assertRaisesRegex(RuntimeError, "pending|Pending"), ps.publication_session(
                    self.repo, self.backend.repo, streams):
                self.fail("wrong stream resumed publication")
        self.git("remote", "set-url", "origin", str(self.root / "other.git"))
        with self.assertRaisesRegex(RuntimeError, "destination changed"):
            self.publish()
        self.git("remote", "set-url", "origin", str(self.remote))
        original = self.backend.release
        for release in (None, dict(original, isDraft=True), dict(original, assets=[]),
                        dict(original, assets=[dict(name="fixture", digest="sha256:" + "0" * 64)])):
            self.backend.release = release
            with self.assertRaisesRegex(RuntimeError, "release"):
                self.publish()
            self.assertEqual(journal.read_bytes(), before)
        self.backend.release = original
        head = self.git("rev-parse", "HEAD")
        self.assertNotEqual(head, self.base)
        for edit in ("independent edit", "old"):
            with self.subTest(edit=edit):
                self.value.write_text(edit)
                with self.assertRaisesRegex(RuntimeError, "clean working tree"):
                    self.publish()
                self.assertEqual(self.value.read_text(), edit)
                self.assertEqual(self.git("rev-parse", "HEAD"), head)
                self.assertEqual(self.git("ls-remote", "origin", "refs/heads/main").split()[0], self.base)
                self.assertEqual(journal.read_bytes(), before)

    def test_process_exit_after_upload_releases_lock_and_resumes(self):
        out = self.root / self.tag
        out.mkdir()
        change = release_metadata.write_changes(out, [])
        release_metadata.write_controls(out, dict(tag=self.tag, schema_version=2, db_schema_version=1,
                                                  assets=[], changes=change))
        worker = """
import json, os, sys
from pathlib import Path
from test_publish_git import LocalBackend, PublishGit, ps

repo, out = map(Path, sys.argv[1:])
backend = LocalBackend(repo)
def create(tag, title, notes, files, draft):
    (repo.parent / "release.json").write_text(json.dumps(dict(isDraft=False, assets=[
        dict(name=p.name, digest="sha256:" + ps.sha256_file(p)) for p in files])))
    os._exit(73)
backend.create_release = create
ps.publish_packages([dict(tag=out.name, out_dir=out)], repo, backend.repo,
                    PublishGit.update, backend=backend, keep_dist=True)
"""
        result = subprocess.run([sys.executable, "-c", worker, str(self.repo), str(out)],
                                cwd=Path(__file__).parent, capture_output=True, timeout=30)
        self.assertEqual(result.returncode, 73, result.stderr)
        self.assertEqual(self.value.read_text(), "old")
        self.backend.release = json.loads((self.root / "release.json").read_bytes())
        with ps.publication_session(self.repo, self.backend.repo, {"asr"}, self.backend):
            self.assertEqual(self.value.read_text(), "new")
        self.assertEqual(self.backend.creates, 0)
        self.assertEqual(self.git("rev-parse", "HEAD^"), self.base)
        self.assertEqual(self.git("ls-remote", "origin", "refs/heads/main").split()[0],
                         self.git("rev-parse", "HEAD"))

    def test_concurrent_publisher_rejected_before_backend(self):
        worker = """
import sys
from pathlib import Path
import publish_state as ps
import baseline
import release_metadata
with ps.publication_session(Path(sys.argv[1]), "fixture/archive", {"asr"}):
    print("entered")
"""
        with ps.publication_session(self.repo, self.backend.repo, {"asr"}, self.backend):
            blocked = subprocess.run([sys.executable, "-c", worker, str(self.repo)],
                                     cwd=Path(ps.__file__).parent, capture_output=True, timeout=10)
            self.assertNotEqual(blocked.returncode, 0)
            self.assertIn(b"Another publication", blocked.stderr)
            with self.assertRaisesRegex(RuntimeError, "Another publication"):
                self.publish()
            self.assertEqual(self.backend.creates, 0)
        with ps.publication_session(self.repo, self.backend.repo, {"asr"}, self.backend):
            self.assertEqual(self.git("status", "--porcelain"), "")

    def test_legacy_crlf_controls_rejected_before_upload(self):
        (self.repo / ".gitattributes").write_bytes(b"manifests/*/* text eol=lf\n")
        self.git("add", ".gitattributes")
        self.git("commit", "-qm", "eol")

        def legacy(root):
            out = root / "manifests" / self.tag
            out.mkdir(parents=True)
            (out / "MANIFEST.json").write_bytes(b"{}\r\n")

        with self.assertRaisesRegex(ValueError, "Git changed pinned control bytes"):
            self.publish(legacy)
        self.assertEqual(self.backend.creates, 0)
        self.assertFalse((self.repo / "manifests").exists())

    def test_git_preserves_all_pinned_controls(self):
        group = "bili_23191782"
        attributes = Path(__file__).resolve().parents[1] / ".gitattributes"
        (self.repo / ".gitattributes").write_bytes(attributes.read_bytes())
        self.git("add", ".gitattributes")
        outputs = {}
        for stream in ("asr", "archive", "polished"):
            base = f"{stream}-base-2026.01.01-2026.01.02"
            item = dict(entity_key=f"{group}:video:1", group=group, title="标题")
            for kind in ("base", "delta"):
                tag = base.replace("-base-", f"-{kind}-")
                out = self.repo / "manifests" / tag
                out.mkdir(parents=True)
                if kind == "base":
                    baseline.stage_baseline(stream, tag, [group], [], [item], {}, {}, None,
                                            self.repo, out, lambda *_: "", time.time(), False)
                else:
                    delta = dict(groups=[group], date_start="2026-01-01", date_end="2026-01-02",
                                 items=[dict(entity_record=item)], source_snapshot={},
                                 dependency=dict(base_tag=base, parent_tag=base, sequence=1))
                    release_metadata.write_delta_manifest(stream, tag, "fixture/archive", delta, [], out)
                for name in ("MANIFEST.json", "CHANGES.jsonl", "SHA256SUMS.txt"):
                    outputs[f"manifests/{tag}/{name}"] = (out / name).read_bytes()
        self.git("add", "--", *outputs)
        for path, data in outputs.items():
            with self.subTest(path=path):
                staged = subprocess.check_output(["git", "show", ":" + path], cwd=self.repo)
                self.assertEqual(staged, data, "Git changed pinned control bytes")
