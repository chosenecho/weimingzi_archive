#!/usr/bin/env python3
"""Direct, idempotent GitHub Release + Git metadata publisher."""
from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import tempfile
from contextlib import contextmanager, nullcontext
from pathlib import Path
from typing import Callable

from archive_common import atomic_write_json, exclusive_lock, clean_stage, parse_checksums, sha256_file, updated_release_index, validate_manifest


class PublishBackend:
    """Thin GitHub CLI (`gh`) and Git wrapper."""

    def __init__(self, repo_root: Path, repo: str):
        if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repo):
            raise ValueError("Expected GitHub repository owner/name")
        self.root = Path(repo_root).resolve()
        self.repo = repo

    def run(self, args: list[str], *, missing_ok: bool = False, cwd=None, env=None) -> str | None:
        proc = subprocess.run(
            args, cwd=str(cwd or self.root), env=env, capture_output=True, text=True, encoding="utf-8", errors="replace"
        )
        if proc.returncode:
            if missing_ok and ("HTTP 404" in proc.stderr or "release not found" in proc.stderr.lower()):
                return None
            raise RuntimeError(f"Command failed ({proc.returncode}): {' '.join(args[:4])}")
        return proc.stdout

    def git(self, *args):
        return self.run(["git", *args]).strip()

    def ensure_clean_main(self):
        if self.git("branch", "--show-current") != "main":
            raise RuntimeError("Publication requires branch main")
        if self.git("status", "--porcelain"):
            raise RuntimeError("Publication requires a clean working tree")
        return self.git("rev-parse", "HEAD")

    def destination(self):
        urls = self.git("remote", "get-url", "--push", "--all", "origin")
        return hashlib.sha256((self.repo + "\n" + urls).encode()).hexdigest()

    def prepare(self, parent, callback):
        """Build a Git tree from HEAD without modifying the checkout or the live index."""
        gitdir = self.git("rev-parse", "--absolute-git-dir")
        with tempfile.TemporaryDirectory() as td:
            shadow = Path(td) / "metadata"
            shadow.mkdir()
            env = dict(os.environ, GIT_INDEX_FILE=str(Path(td) / "index"))

            def stage(*args):
                return self.run(["git", "--git-dir", gitdir, "--work-tree", str(shadow), *args],
                                cwd=shadow, env=env).strip()

            stage("read-tree", parent)
            stage("checkout-index", "--all")
            for name in ("catalog", "manifests", "README.md"):
                path = shadow / name
                if path.is_symlink() or any(child.is_symlink() for child in path.rglob("*")):
                    raise ValueError("Linked publication metadata")
            callback(shadow)
            paths = [p for p in ("README.md", "catalog", "manifests") if (shadow / p).exists()]
            if paths:
                stage("add", "--", *paths)
            for rel in stage("diff", "--cached", "--name-only", parent, "--", "manifests").splitlines():
                if stage("hash-object", "--no-filters", "--", rel) != stage("rev-parse", ":" + rel):
                    raise ValueError(f"Git changed pinned control bytes: {rel}")
            return dict(parent=parent, tree=stage("write-tree"), destination=self.destination())

    def resume(self, journal, streams, *, verified=None):
        """Resume only our own exact staged tree or its single matching commit."""
        plan = json.loads(journal.read_bytes())
        if not {tag.split("-", 1)[0] for tag in plan["tags"]}.issubset(streams):
            raise RuntimeError("Resume all pending publication streams together")
        if self.git("branch", "--show-current") != "main" or self.destination() != plan["destination"]:
            raise RuntimeError("Publication branch or destination changed")
        for tag, expected in plan["releases"].items():
            release = self.get_release(tag)
            if not release or release.get("isDraft", True) or uploaded_assets(tag, release, expected) != expected:
                raise RuntimeError(f"Published release changed: {tag}")
        if "pending" in plan:
            if self.ensure_clean_main() != plan["parent"]:
                raise RuntimeError("Publication parent changed before upload")
            if verified is None:
                verified = []
                for pkg in plan["pending"]:
                    if pkg["tag"] not in plan["releases"]:
                        item = _verify_package(pkg)
                        if _pending(*item) != pkg:
                            raise ValueError("Staged publication changed")
                        verified.append(item)
            _upload(self, verified, False, journal, plan)
            del plan["pending"]
            atomic_write_json(journal, plan)
        parent, tree = plan["parent"], plan["tree"]
        message = "chore(release): publish " + ", ".join(plan["tags"])
        if self.git("rev-parse", "HEAD") == parent:
            if self.git("write-tree") == self.git("rev-parse", "HEAD^{tree}"):
                self.ensure_clean_main()
                self.git("read-tree", "-m", "-u", parent, tree)
            if (self.git("write-tree") != tree or self.git("diff", "--name-only")
                    or self.git("ls-files", "--others", "--exclude-standard")):
                raise RuntimeError("Publication metadata changed before commit")
            self.git("commit", "-m", message)
        head = self.ensure_clean_main()
        if self.git("log", "-1", "--format=%P%n%T%n%s", head).splitlines() != [parent, tree, message]:
            raise RuntimeError("Publication commit changed")
        try:
            self.git("push", "origin", head + ":refs/heads/main")
        except RuntimeError:
            # A retry can be rejected after a successful push whose response was lost.
            if verified is not None or not self.remote_contains(head, plan["destination"]):
                raise
        journal.unlink()

    def remote_contains(self, head, destination):
        """Prove delivery at the single push destination without moving any local ref."""
        push = self.git("remote", "get-url", "--push", "--all", "origin")
        if "\n" in push or push != self.git("remote", "get-url", "--all", "origin"):
            return False
        query = ("ls-remote", "--refs", "origin", "refs/heads/main")
        observed = self.git(*query)
        tip, _, ref = observed.partition("\t")
        if ref != "refs/heads/main" or not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", tip):
            return False
        if tip != head:
            self.git("fetch", "--no-tags", "--no-write-fetch-head", "--no-recurse-submodules",
                     "--refmap=", "origin", tip)
            if self.git("--no-replace-objects", "merge-base", head, tip) != head:
                return False
        return self.git(*query) == observed and self.destination() == destination and self.ensure_clean_main() == head

    def release_pages(self, endpoint=""):
        result = self.run(["gh", "api", f"repos/{self.repo}/releases{endpoint}?per_page=100",
                           "--paginate", "--slurp"])
        pages = json.loads(result)
        if not isinstance(pages, list) or not pages or not all(isinstance(page, list) for page in pages):
            raise ValueError("Invalid paginated release response")
        return [item for page in pages for item in page]

    def get_release(self, tag: str) -> dict | None:
        raw = self.run(
            ["gh", "release", "view", tag, "--repo", self.repo, "--json", "isDraft,assets"],
            missing_ok=True,
        )
        if raw:
            return json.loads(raw)

        # Tag lookup may miss drafts. Embedded asset lists may be truncated.
        matches = [r for r in self.release_pages() if r["tag_name"] == tag]
        if not matches:
            return None
        release = min(matches, key=lambda r: r["draft"])
        return {"isDraft": release["draft"], "assets": self.release_pages(f"/{release['id']}/assets")}

    def create_release(self, tag: str, title: str, notes_file: Path, files: list[Path], draft: bool) -> None:
        cmd = ["gh", "release", "create", tag, "--repo", self.repo, "--title", title]
        if notes_file.is_file():
            cmd += ["--notes-file", str(notes_file)]
        else:
            cmd += ["--notes", title]
        if draft:
            cmd.append("--draft")
        cmd += [str(p) for p in files]
        self.run(cmd)

    def upload_assets(self, tag: str, files: list[Path]) -> None:
        if files:
            self.run(["gh", "release", "upload", tag, "--repo", self.repo, *[str(p) for p in files]])

    def publish_draft(self, tag: str) -> None:
        self.run(["gh", "release", "edit", tag, "--repo", self.repo, "--draft=false"])


def uploaded_assets(tag, release, names):
    assets = {a["name"]: a for a in (release or {}).get("assets", [])}
    if any(name not in assets or assets[name].get("state", "uploaded") != "uploaded" for name in names):
        raise RuntimeError(f"Missing or incomplete release asset: {tag}")
    return {name: assets[name].get("digest") for name in names}


def publication_dir(root):
    if (root / ".git").is_file():
        return Path(subprocess.check_output(["git", "rev-parse", "--absolute-git-dir"], cwd=root, text=True).strip())
    return root / (".git" if (root / ".git").is_dir() else ".state")


@contextmanager
def publication_session(root, repo, streams, backend=None):
    directory = publication_dir(root)
    with exclusive_lock(directory / "weimingzi-publish.lock", "publication"):
        journal = directory / "weimingzi-push.json"
        if journal.exists():
            if not streams or not (root / ".git").exists():
                raise RuntimeError("Pending publication requires a non-draft Git publish")
            (backend or PublishBackend(root, repo)).resume(journal, streams)
        yield journal


def _verify_package(pkg: dict) -> tuple[str, str, Path, dict[Path, str]]:
    out_dir = Path(pkg["out_dir"]).resolve()
    manifest_path = out_dir / "MANIFEST.json"
    sums_path = out_dir / "SHA256SUMS.txt"
    if not manifest_path.is_file() or not sums_path.is_file():
        raise FileNotFoundError(f"Missing MANIFEST.json or SHA256SUMS.txt in {out_dir}")
    controls = {path: path.read_bytes() for path in (manifest_path, sums_path)}
    manifest = validate_manifest(json.loads(controls[manifest_path].decode("utf-8")))
    if pkg.get("manifest", manifest) != manifest:
        raise ValueError("Package manifest changed before publication")
    tag = pkg["tag"]
    if manifest["tag"] != tag:
        raise ValueError(f"Manifest tag mismatch: {manifest['tag']} != {tag}")

    sums = parse_checksums(sums_path, raw=controls[sums_path])
    entries = manifest["assets"] + ([manifest["changes"]] if manifest.get("changes") else [])
    expected = {item["name"]: item["sha256"].lower() for item in entries}
    files = {}
    for name in (*expected, "MANIFEST.json", "SHA256SUMS.txt"):
        path = out_dir / name
        if path.resolve() != path or path.is_symlink():
            raise ValueError(f"Linked release asset: {name}")
        if not path.is_file():
            raise FileNotFoundError(f"Missing release asset: {path}")
        digest = hashlib.sha256(controls[path]).hexdigest() if path in controls else sha256_file(path)
        if digest != expected.get(name, digest) or (name != "SHA256SUMS.txt" and sums.get(name) != digest):
            raise ValueError(f"Checksum mismatch for {name}")
        files[path] = digest

    return tag, pkg.get("title") or tag, out_dir, files


def publish_packages(
    packages: list[dict],
    repo_root: Path,
    repo: str,
    update_metadata_callback: Callable[[Path], None],
    keep_dist: bool = False,
    *,
    backend: PublishBackend | None = None,
    draft: bool = False,
    session: Path | None = None,
) -> None:
    """Verify local assets, upload to GitHub Releases, then commit/push repo metadata."""
    if not packages:
        raise ValueError("No packages to publish")
    root = Path(repo_root).resolve()
    backend = backend or PublishBackend(root, repo)
    streams = set() if draft else {pkg["tag"].split("-", 1)[0] for pkg in packages}
    with nullcontext(session) if session else publication_session(root, repo, streams, backend) as journal:
        _publish(packages, root, update_metadata_callback, keep_dist, backend, draft, journal)


def _publish(packages, root, update_metadata_callback, keep_dist, backend, draft, journal):
    parent = backend.ensure_clean_main()
    verified = [_verify_package(pkg) for pkg in packages]
    for pkg, (_, _, out_dir, _) in zip(packages, verified):
        if pkg.get("manifest", {}).get("release_type") == "delta":
            updated_release_index(root, pkg["manifest"], out_dir / "MANIFEST.json")

    # Alternate backends can implement their own non-Git commit protocol.
    plan = backend.prepare(parent, update_metadata_callback) if parent and not draft else None
    tags = [item[0] for item in verified]
    if plan and plan["tree"] != backend.git("rev-parse", plan["parent"] + "^{tree}"):
        plan.update(tags=tags, releases={}, pending=[_pending(*item) for item in verified])
        atomic_write_json(journal, plan)
        backend.resume(journal, {tag.split("-", 1)[0] for tag in tags}, verified=verified)
    else:
        _upload(backend, verified, draft)
        if not draft and plan is None:
            update_metadata_callback(root)
            backend.commit_and_push("chore(release): publish " + ", ".join(tags))

    if not keep_dist and not draft:
        for tag, _, out_dir, _ in verified:
            if out_dir.exists():
                clean_stage(out_dir, tag)


def _pending(tag, title, out_dir, files):
    # The manifest pins all payloads and the change list. Pin auxiliary controls too.
    controls = {}
    for name in ("MANIFEST.json", "SHA256SUMS.txt", "RELEASE_NOTES.md"):
        path = out_dir / name
        if path.is_symlink() or path.resolve() != path:
            raise ValueError("Linked publication control")
        if path in files or path.is_file():
            controls[name] = sha256_file(path)
            if path in files and files[path] != controls[name]:
                raise ValueError("Staged publication changed")
    return dict(tag=tag, title=title, out_dir=str(out_dir), controls=controls)


def _check_remote(tag, release, files):
    hashes = uploaded_assets(tag, release, [f.name for f in files])
    for file, expected in files.items():
        digest = hashes[file.name]
        if (digest and digest != "sha256:" + expected) or sha256_file(file) != expected:
            raise RuntimeError(f"Release asset digest mismatch: {tag}/{file.name}")
    return hashes


def _upload(backend, verified, draft, journal=None, plan=None):
    for tag, title, out_dir, files in verified:
        existing = backend.get_release(tag)
        if existing is None:
            backend.create_release(tag, title, out_dir / "RELEASE_NOTES.md", list(files), draft=draft)
        else:
            existing_names = {a["name"] for a in existing.get("assets", [])}
            missing = [f for f in files if f.name not in existing_names]
            if missing:
                _check_remote(tag, existing, {f: files[f] for f in files if f.name in existing_names})
                backend.upload_assets(tag, missing)
        uploaded = backend.get_release(tag)
        hashes = _check_remote(tag, uploaded, files)
        if not draft and uploaded["isDraft"]:
            backend.publish_draft(tag)
            published = backend.get_release(tag)
            if not published or published.get("isDraft", True):
                raise RuntimeError(f"Release is still a draft: {tag}")
            hashes = _check_remote(tag, published, files)
        if plan:
            plan["releases"][tag] = hashes
            atomic_write_json(journal, plan)
