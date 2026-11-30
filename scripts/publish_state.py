#!/usr/bin/env python3
"""Resumable release publication: verified public assets before Git metadata.

Only explicit publish entry points call this module. A transaction stages metadata
in .state/, reconciles remote state after every interruption, and never rewrites
an already-public asset. All network/Git effects live behind PublishBackend so
failure recovery can be exercised offline.
"""
from __future__ import annotations

import json
import os
from contextlib import contextmanager
import re
import shutil
import subprocess
import tempfile
import uuid
from pathlib import Path
from typing import Callable

from archive_common import atomic_write_json, sha256_file, validate_manifest

STATE_VERSION = 1
METADATA_ROOTS = ("catalog", "manifests")


def _digest(path: Path) -> str | None:
    return sha256_file(path) if path.is_file() else None


def _safe_relative(name: str) -> str:
    from pathlib import PurePosixPath
    p = PurePosixPath(name)
    if not name or "\\" in name or p.is_absolute() or any(x in ("", ".", "..") for x in p.parts) or ":" in name:
        raise ValueError(f"Invalid publication path: {name!r}")
    return p.as_posix()


def _metadata_files(root: Path) -> dict[str, Path]:
    files: dict[str, Path] = {}
    if (root / "README.md").is_file():
        files["README.md"] = root / "README.md"
    for dirname in METADATA_ROOTS:
        folder = root / dirname
        if folder.exists():
            for p in sorted(folder.rglob("*")):
                if p.is_symlink():
                    raise ValueError("Metadata must not contain symbolic links")
                if p.is_file():
                    files[p.relative_to(root).as_posix()] = p
    return files


def _metadata_target(root: Path, name: str) -> Path:
    name = _safe_relative(name)
    if name != "README.md" and name.split("/", 1)[0] not in METADATA_ROOTS:
        raise ValueError(f"Not a publication metadata path: {name}")
    result = root / name
    resolved = result.resolve()
    if root.resolve() not in resolved.parents:
        raise ValueError("Metadata path escapes repository")
    return result


class PublishBackend:
    """GitHub CLI / Git adapter. Errors do not print credentials or raw responses."""

    def __init__(self, repo_root: Path, repo: str):
        if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repo):
            raise ValueError("Expected GitHub repository owner/name")
        self.root = Path(repo_root).resolve()
        self.repo = repo

    def run(self, args: list[str], *, missing_ok: bool = False) -> str | None:
        proc = subprocess.run(args, cwd=str(self.root), capture_output=True, text=True, encoding="utf-8", errors="replace")
        if proc.returncode:
            if missing_ok and "HTTP 404" in proc.stderr:
                return None
            # Command output can contain credential-bearing URLs; retain only the stage.
            raise RuntimeError(f"Publication command failed ({proc.returncode}): {' '.join(args[:3])}; rerun --resume after resolving connectivity/authentication")
        return proc.stdout

    def ensure_clean(self) -> None:
        if self.run(["git", "branch", "--show-current"]).strip() != "main":
            raise RuntimeError("Publication requires branch main")
        if self.run(["git", "status", "--porcelain"]).strip():
            raise RuntimeError("Publication requires a clean working tree; preserve and commit independent changes first")
        origin = self.run(["git", "config", "--get", "remote.origin.url"]).strip()
        suffix = re.sub(r"\.git$", "", origin).rstrip("/")
        if not (suffix.endswith("github.com/" + self.repo) or suffix.endswith("github.com:" + self.repo)):
            raise RuntimeError("Git origin does not match the requested GitHub repository")

    def head(self) -> str:
        return self.run(["git", "rev-parse", "HEAD"]).strip()

    def remote_head(self) -> str:
        text = self.run(["git", "ls-remote", "--exit-code", "origin", "refs/heads/main"])
        return text.split()[0]

    def transaction_commit(self, transaction_id: str, parent: str) -> str | None:
        head = self.head()
        if head == parent:
            return None
        message = self.run(["git", "log", "-1", "--format=%B"]).strip()
        parents = self.run(["git", "rev-list", "--parents", "-n", "1", "HEAD"]).split()
        if message == f"chore(release): publish transaction {transaction_id}" and parents == [head, parent]:
            return head
        raise RuntimeError("HEAD changed outside the pending publication; preserve the transaction and reconcile it before resuming")

    def fetch_remote(self, expected: str) -> None:
        self.run(["git", "fetch", "--no-tags", "origin", "refs/heads/main"])
        if self.run(["git", "rev-parse", "FETCH_HEAD"]).strip() != expected:
            raise RuntimeError("Remote main changed while fetching; resume to reconcile")

    def contains(self, ancestor: str, descendant: str) -> bool:
        return self.run(["git", "merge-base", ancestor, descendant]).strip() == ancestor

    def changed_paths(self, before: str, after: str) -> set[str]:
        return set(self.run(["git", "diff", "--no-renames", "--name-only", "-z", before, after, "--"]).split("\0")) - {""}

    def merge_remote(self, remote: str, committed: bool) -> None:
        # Never rewrite a published transaction commit or force-push. A merge
        # preserves it when both main branches advanced; otherwise fast-forward.
        option = "--no-ff" if committed else "--ff-only"
        self.run(["git", "merge", option, "--no-edit", remote])

    def merge_parents(self) -> list[str]:
        return self.run(["git", "rev-list", "--parents", "-n", "1", "HEAD"]).split()[1:]

    def status_paths(self) -> list[str]:
        # NUL output keeps Unicode, whitespace and newline filenames unambiguous.
        text = self.run(["git", "status", "--porcelain=v1", "-z", "--untracked-files=all"])
        records = text.split("\0")
        paths: list[str] = []
        i = 0
        while i < len(records):
            record = records[i]
            if not record:
                i += 1
                continue
            code = record[:2]
            paths.append(record[3:])
            if "R" in code or "C" in code:
                raise RuntimeError("Renamed/copied paths require manual reconciliation before resuming publication")
            i += 1
        return paths

    def commit(self, transaction_id: str, paths: list[str]) -> str:
        self.run(["git", "add", "--", *paths])
        self.run(["git", "commit", "-m", f"chore(release): publish transaction {transaction_id}"])
        return self.head()

    def push(self) -> None:
        self.run(["git", "push", "origin", "HEAD:refs/heads/main"])

    def release(self, tag: str) -> dict | None:
        text = self.run(["gh", "api", f"repos/{self.repo}/releases/tags/{tag}"], missing_ok=True)
        if text is not None:
            value = json.loads(text)
        else:
            # GitHub's /releases/tags/{tag} endpoint returns 404 for draft releases.
            raw_list = self.run(["gh", "api", f"repos/{self.repo}/releases?per_page=100", "--paginate", "--slurp"])
            pages = json.loads(raw_list)
            matches = [
                item
                for page in pages
                for item in (page if isinstance(page, list) else [])
                if isinstance(item, dict) and item.get("tag_name") == tag
            ]
            if not matches:
                return None
            value = next((m for m in matches if not m.get("draft", False)), matches[0])
        # List assets independently: the embedded array may be truncated.
        raw = self.run(["gh", "api", f"repos/{self.repo}/releases/{value['id']}/assets?per_page=100", "--paginate", "--slurp"])
        pages = json.loads(raw)
        value["assets"] = [asset for page in pages for asset in page]
        return value

    def create_draft(self, package: dict, parent: str) -> None:
        cmd = ["gh", "release", "create", package["tag"], "-R", self.repo, "--draft", "--target", parent, "--title", package["title"]]
        notes = Path(package["out_dir"]) / "RELEASE_NOTES.md"
        if notes.is_file():
            cmd.extend(["--notes-file", str(notes)])
        else:
            cmd.extend(["--notes", "Verified archive snapshot. Restore with scripts/restore.py."])
        self.run(cmd)

    def asset_matches(self, package: dict, local: dict, remote: dict) -> bool:
        if remote.get("state", "uploaded") != "uploaded" or remote.get("size") != local["size"]:
            return False
        digest = str(remote.get("digest") or "")
        if digest.startswith("sha256:"):
            return digest[7:].lower() == local["sha256"]
        # Older GitHub assets have no digest: verify their actual bytes.
        with tempfile.TemporaryDirectory(prefix="wmz_remote_verify_") as td:
            self.run(["gh", "release", "download", package["tag"], "-R", self.repo, "--pattern", local["name"], "--dir", td])
            return sha256_file(Path(td) / local["name"]) == local["sha256"]

    def upload(self, package: dict, asset: dict, *, replace: bool) -> None:
        cmd = ["gh", "release", "upload", package["tag"], str(Path(package["out_dir"]) / asset["name"]), "-R", self.repo]
        if replace:
            cmd.append("--clobber")
        self.run(cmd)

    def make_public(self, package: dict) -> None:
        self.run(["gh", "release", "edit", package["tag"], "-R", self.repo, "--draft=false"])


def _prepare_package(pkg: dict) -> dict:
    out_dir = Path(pkg["out_dir"]).resolve()
    manifest_path = out_dir / "MANIFEST.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    validate_manifest(manifest)
    if manifest.get("tag") != pkg["tag"] or manifest != pkg["manifest"]:
        raise ValueError("Staged manifest differs from the package being published")
    names = ["MANIFEST.json", "SHA256SUMS.txt"] + [a["name"] for a in manifest["assets"]]
    if manifest.get("changes"):
        names.append(manifest["changes"]["name"])
    sums: dict[str, str] = {}
    for line in (out_dir / "SHA256SUMS.txt").read_text(encoding="utf-8").splitlines():
        if line.strip():
            digest, name = line.split(None, 1)
            sums[name.lstrip("*")] = digest.lower()
    from package_staging import ownership
    result = {"tag": pkg["tag"], "out_dir": str(out_dir), "title": pkg.get("title") or pkg["tag"], "files": [],
              "staging_owner": ownership(out_dir)}
    for name in dict.fromkeys(names):
        if _safe_relative(name) != Path(name).name:
            raise ValueError("Release asset names must be single filenames")
        path = out_dir / name
        if path.is_symlink() or not path.is_file():
            raise ValueError(f"Missing or linked release asset: {name}")
        digest = sha256_file(path)
        if name != "SHA256SUMS.txt" and sums.get(name) != digest:
            raise ValueError(f"Release checksum mismatch: {name}")
        for asset in manifest["assets"]:
            if asset["name"] == name and (asset["sha256"] != digest or asset["archive_bytes"] != path.stat().st_size):
                raise ValueError(f"Manifest asset mismatch: {name}")
        if manifest.get("changes", {}).get("name") == name and manifest["changes"]["sha256"] != digest:
            raise ValueError("Changes checksum mismatch")
        result["files"].append({"name": name, "sha256": digest, "size": path.stat().st_size})
    return result


def _prepare_transaction(packages: list[dict], root: Path, repo: str, callback: Callable[[Path], None], backend: PublishBackend, keep_dist: bool, draft: bool) -> Path:
    backend.ensure_clean()
    parent = backend.head()
    if backend.remote_head() != parent:
        raise RuntimeError("Local main and remote main differ; synchronize before preparing publication")
    prepared = [_prepare_package(pkg) for pkg in packages]
    if not prepared:
        raise ValueError("No packages to publish")
    if len({p['tag'] for p in prepared}) != len(prepared):
        raise ValueError("Duplicate publication tag")
    txid = uuid.uuid4().hex
    folder = root / ".state" / "publish" / txid
    shadow = folder / "metadata"
    shadow.mkdir(parents=True)
    before_files = _metadata_files(root)
    before_hashes = {name: sha256_file(path) for name, path in before_files.items()}
    for name, path in before_files.items():
        dest = _metadata_target(shadow, name)
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(path, dest)
    # Callback is pure with respect to the live repository; callers supply shadow root.
    callback(shadow)
    after = _metadata_files(shadow)
    removed = set(before_files) - set(after)
    if removed:
        raise ValueError("Publication metadata preparation unexpectedly removed existing files")
    changes = []
    for name, path in after.items():
        digest = sha256_file(path)
        if digest != before_hashes.get(name):
            changes.append({"path": name, "before": before_hashes.get(name), "after": digest})
    if not changes:
        raise ValueError("Publication produced no metadata changes")
    state = {"schema_version": STATE_VERSION, "id": txid, "repo": repo, "parent_commit": parent, "packages": prepared, "metadata": changes, "phase": "prepared", "commit": None, "keep_dist": keep_dist, "draft_only": draft}
    state_path = folder.with_suffix(".json")
    atomic_write_json(state_path, state)
    return state_path


def _load_state(path: Path, repo: str) -> dict:
    state = json.loads(path.read_text(encoding="utf-8"))
    if state.get("schema_version") != STATE_VERSION or state.get("repo") != repo or state.get("id") != path.stem:
        raise ValueError("Publication transaction identity/version mismatch")
    for entry in state["metadata"]:
        _safe_relative(entry["path"])
    return state


def _save(path: Path, state: dict, phase: str) -> None:
    state["phase"] = phase
    atomic_write_json(path, state)


def assert_staging_available(repo_root: Path, out_dir: Path) -> None:
    """Keep package-only commands from replacing a pending transaction's bytes."""
    target = out_dir.resolve()
    for journal in (repo_root / ".state" / "publish").glob("*.json"):
        state = json.loads(journal.read_text(encoding="utf-8"))
        if state.get("phase") == "complete":
            continue
        for package in state.get("packages", []):
            pending = Path(package["out_dir"]).resolve()
            if target == pending or target in pending.parents or pending in target.parents:
                raise RuntimeError("Staging belongs to an unfinished publication; resume it before repackaging")


def _verify_staged(state: dict) -> None:
    from package_staging import ownership
    for pkg in state["packages"]:
        if pkg.get("staging_owner") is not None and ownership(Path(pkg["out_dir"])) != pkg["staging_owner"]:
            raise ValueError("Pending publication staging ownership changed")
        for entry in pkg["files"]:
            name = _safe_relative(entry["name"])
            if Path(name).name != name:
                raise ValueError("Invalid staged asset filename")
            path = Path(pkg["out_dir"]) / name
            if not path.is_file() or path.is_symlink() or path.stat().st_size != entry["size"] or sha256_file(path) != entry["sha256"]:
                raise ValueError(f"Pending publication asset changed: {name}; restore its original bytes before resuming")


def _validate_metadata(state: dict, path: Path, root: Path, backend: PublishBackend) -> None:
    allowed = {entry["path"] for entry in state["metadata"]}
    if set(backend.status_paths()) - allowed:
        raise RuntimeError("Unrelated working-tree changes found; preserve them before resuming publication")
    shadow = path.with_suffix("") / "metadata"
    for entry in state["metadata"]:
        acceptable = (entry["after"],) if state.get("commit") else (entry["before"], entry["after"])
        if _digest(_metadata_target(root, entry["path"])) not in acceptable:
            raise RuntimeError(f"Independent edit to publication metadata: {entry['path']}")
        if _digest(_metadata_target(shadow, entry["path"])) != entry["after"]:
            raise ValueError("Pending metadata snapshot changed")


def _finish_integration(path: Path, state: dict, backend: PublishBackend) -> None:
    """Replay a recorded merge intent, including a lost successful Git response."""
    integration = state.get("integration")
    if not integration:
        return
    if backend.head() == integration["head"]:
        backend.merge_remote(integration["remote"], integration["committed"])
    head = backend.head()
    if integration["committed"]:
        if backend.merge_parents() != [integration["head"], integration["remote"]]:
            raise RuntimeError("HEAD changed outside the recorded publication merge")
        state["commit"] = head
    else:
        if head != integration["remote"]:
            raise RuntimeError("HEAD changed outside the recorded publication fast-forward")
        state["parent_commit"] = head
    del state["integration"]
    _save(path, state, state["phase"])


def _reconcile_remote(path: Path, state: dict, backend: PublishBackend) -> None:
    remote = backend.remote_head()
    if remote in {state["parent_commit"], state.get("commit")}:
        return
    backend.fetch_remote(remote)
    if state.get("commit") and (backend.contains(state["commit"], remote) or backend.contains(remote, state["commit"])):
        # Either the push already succeeded, or this remote tip was included in
        # our recorded merge and only the ordinary fast-forward push remains.
        return
    if not backend.contains(state["parent_commit"], remote):
        raise RuntimeError("Remote main changed history; transaction retained for reconciliation")
    # No semantic merge of shared metadata: even another stream's edit to a
    # shared file is a conflict. Protect the captured chain also when a callback
    # did not modify the index itself (older/custom transactions).
    protected = {entry["path"] for entry in state["metadata"]} | {"catalog/releases.json"}
    if backend.changed_paths(state["parent_commit"], remote) & protected:
        raise RuntimeError("Remote main changed publication metadata or release chain; conflict retained for reconciliation")
    state["integration"] = {"head": backend.head(), "remote": remote, "committed": bool(state.get("commit"))}
    _save(path, state, state["phase"])
    _finish_integration(path, state, backend)


def _remote_acknowledged(state: dict, backend: PublishBackend) -> bool:
    remote = backend.remote_head()
    if remote == state["commit"]:
        return True
    if remote == state["parent_commit"]:
        return False
    backend.fetch_remote(remote)
    return backend.contains(state["commit"], remote)


def _run_transaction(path: Path, root: Path, repo: str, backend: PublishBackend, *, finish_draft: bool = False) -> None:
    state = _load_state(path, repo)
    if state["phase"] == "complete":
        return
    _verify_staged(state)
    # Validate before any merge, including replay of an interrupted merge intent.
    # Partly applied transaction bytes are allowed; independent edits are not.
    _validate_metadata(state, path, root, backend)
    _finish_integration(path, state, backend)
    if state.get("commit"):
        if backend.head() != state["commit"]:
            raise RuntimeError("Pending transaction commit changed")
    elif backend.head() != state["parent_commit"]:
        try:
            state["commit"] = backend.transaction_commit(state["id"], state["parent_commit"])
        except RuntimeError:
            if backend.head() != backend.remote_head():
                raise
            # A maintainer may already have fast-forwarded the clean checkout.
            # Apply the same ancestry/path checks before adopting that new base.
            _reconcile_remote(path, state, backend)
    _validate_metadata(state, path, root, backend)
    _reconcile_remote(path, state, backend)
    allowed_paths = {entry["path"] for entry in state["metadata"]}
    shadow = path.with_suffix("") / "metadata"
    for pkg in state["packages"]:
        release = backend.release(pkg["tag"])
        if release is None:
            backend.create_draft(pkg, state["parent_commit"])
            release = backend.release(pkg["tag"])
            if release is None:
                raise RuntimeError("Draft creation not visible; resume to reconcile")
        remote_assets = {asset["name"]: asset for asset in release.get("assets", [])}
        for asset in pkg["files"]:
            remote = remote_assets.get(asset["name"])
            if remote and backend.asset_matches(pkg, asset, remote):
                continue
            if not release.get("draft", False):
                raise RuntimeError(f"Published asset differs or is missing: {pkg['tag']}/{asset['name']}; immutable release retained")
            backend.upload(pkg, asset, replace=remote is not None)
        # Re-fetch and verify actual remote bytes after uploads, including a
        # previous upload that succeeded immediately before a process failure.
        release = backend.release(pkg["tag"])
        if release is None:
            raise RuntimeError("Release disappeared while publishing")
        remote_assets = {asset["name"]: asset for asset in release.get("assets", [])}
        for asset in pkg["files"]:
            remote = remote_assets.get(asset["name"])
            if not remote or not backend.asset_matches(pkg, asset, remote):
                raise RuntimeError("Remote release verification incomplete; transaction retained")
    _save(path, state, "uploaded")
    if state.get("draft_only") and not finish_draft:
        return
    state["draft_only"] = False
    for pkg in state["packages"]:
        release = backend.release(pkg["tag"])
        if release.get("draft", False):
            backend.make_public(pkg)
        release = backend.release(pkg["tag"])
        if not release or release.get("draft", True):
            raise RuntimeError("Release is not yet public; metadata not advanced")
    _save(path, state, "public")
    if not state.get("commit"):
        if backend.head() != state["parent_commit"] or backend.remote_head() != state["parent_commit"]:
            raise RuntimeError("Git history changed before applying publication metadata")
        for entry in state["metadata"]:
            target = _metadata_target(root, entry["path"])
            target.parent.mkdir(parents=True, exist_ok=True)
            # Keep interrupted copy files in the ignored journal, so a crash
            # cannot leave an untracked file that blocks the next resume.
            temp = path.with_suffix("") / "apply" / entry["path"]
            temp.parent.mkdir(parents=True, exist_ok=True)
            with _metadata_target(shadow, entry["path"]).open("rb") as source, temp.open("wb") as output:
                shutil.copyfileobj(source, output)
                output.flush()
                os.fsync(output.fileno())
            temp.replace(target)
        _save(path, state, "metadata_applied")
        state["commit"] = backend.commit(state["id"], sorted(allowed_paths))
        _save(path, state, "committed")
    # A successful push whose response was lost is detected without a second commit.
    if not _remote_acknowledged(state, backend):
        backend.push()
    if not _remote_acknowledged(state, backend):
        raise RuntimeError("Remote main has not acknowledged the publication commit")
    _save(path, state, "complete")
    if not state["keep_dist"]:
        from package_staging import cleanup
        for pkg in state["packages"]:
            # Legacy journals remain resumable, but have no proof for deletion.
            cleanup(Path(pkg["out_dir"]), pkg.get("staging_owner"))


def _recover_pending(repo_root: Path, repo: str, tag: str | None = None, keep_dist: bool = False, *, backend: PublishBackend | None = None) -> bool:
    """Resume pending transactions; explicit tag also finishes an intentional draft."""
    root = Path(repo_root).resolve()
    backend = backend or PublishBackend(root, repo)
    recovered = False
    folder = root / ".state" / "publish"
    candidates = [(path, _load_state(path, repo))
                  for path in (sorted(folder.glob("*.json")) if folder.exists() else [])]
    pending_tags: dict[str, list[str]] = {}
    selected_tags: set[str] = set()
    for path, state in candidates:
        if state["phase"] != "complete":
            tags = {package["tag"] for package in state["packages"]}
            for name in tags:
                pending_tags.setdefault(name, []).append(str(path))
            if (tag is not None and tag in tags) or (tag is None and not state.get("draft_only")):
                selected_tags.update(tags)
    # Resuming one label runs its entire (possibly multi-stream) transaction.
    # Every label it would publish must be unambiguous across all pending logs.
    conflicts = {name: paths for name, paths in pending_tags.items()
                 if len(paths) > 1 and name in selected_tags}
    if conflicts:
        raise RuntimeError("Multiple unfinished publication transactions for tag; preserve and reconcile journals: " + json.dumps(conflicts, ensure_ascii=False))
    for path, state in candidates:
        tags = {p["tag"] for p in state["packages"]}
        if tag is not None and tag not in tags:
            continue
        if state["phase"] == "complete" or (state.get("draft_only") and tag is None):
            continue
        if keep_dist:
            state["keep_dist"] = True
            atomic_write_json(path, state)
        _run_transaction(path, root, repo, backend, finish_draft=tag is not None)
        recovered = True
    if tag is not None and not recovered:
        raise ValueError(f"No unfinished publication transaction for tag {tag}")
    return recovered


@contextmanager
def _publication_lock(root: Path):
    """OS locks release on process exit; stale lock files need no manual deletion."""
    folder = root / ".state"
    folder.mkdir(parents=True, exist_ok=True)
    handle = (folder / "publication.lock").open("a+b")
    locked = False
    try:
        if os.name == "nt":
            import msvcrt
            handle.seek(0, 2)
            if handle.tell() == 0:
                handle.write(b"0")
                handle.flush()
            handle.seek(0)
            try:
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            except OSError as exc:
                raise RuntimeError("Another publication transaction is running") from exc
        else:
            import fcntl
            try:
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise RuntimeError("Another publication transaction is running") from exc
        locked = True
        yield
    finally:
        if locked:
            if os.name == "nt":
                import msvcrt
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        handle.close()


def recover_pending(repo_root: Path, repo: str, tag: str | None = None, keep_dist: bool = False, *, backend: PublishBackend | None = None) -> bool:
    root = Path(repo_root).resolve()
    with _publication_lock(root):
        return _recover_pending(root, repo, tag, keep_dist, backend=backend)


def publish_packages(packages: list[dict], repo_root: Path, repo: str, update_metadata_callback: Callable[[Path], None], keep_dist: bool = False, *, backend: PublishBackend | None = None, draft: bool = False) -> None:
    """Prepare an isolated metadata snapshot, then publish with resumable effects."""
    root = Path(repo_root).resolve()
    backend = backend or PublishBackend(root, repo)
    with _publication_lock(root):
        _recover_pending(root, repo, keep_dist=keep_dist, backend=backend)
        for pending_path in (root / ".state" / "publish").glob("*.json"):
            pending = _load_state(pending_path, repo)
            if pending["phase"] != "complete":
                tags = ", ".join(p["tag"] for p in pending["packages"])
                raise RuntimeError(f"Pending draft publication: {tags}; explicitly resume it before starting another publication")
        path = _prepare_transaction(packages, root, repo, update_metadata_callback, backend, keep_dist, draft)
        _run_transaction(path, root, repo, backend)
