#!/usr/bin/env python3
"""Publish archive format 2 releases and run incremental production updates."""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import tempfile
import sys
from typing import Any

try:
    from .archive_common import exclusive_lock
    from .archive_v2 import ArchiveStore
    from .archive_v2.publish import (
        GitHubBackend,
        INDEX_PATH,
        install_release_metadata,
        load_index,
        publish_package,
        release_record,
    )
    from .archive_v2.profile_history import export_history
    from .archive_v2.release import publish_public_delta
    from .archive_v2.store import ArchiveV2Error
except ImportError:  # Running this file directly from scripts/.
    from archive_common import exclusive_lock
    from archive_v2 import ArchiveStore
    from archive_v2.publish import (
        GitHubBackend,
        INDEX_PATH,
        install_release_metadata,
        load_index,
        publish_package,
        release_record,
    )
    from archive_v2.profile_history import export_history
    from archive_v2.release import publish_public_delta
    from archive_v2.store import ArchiveV2Error


def _json(path: Path, value: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + f".{os.getpid()}.tmp")
    try:
        temporary.write_text(
            json.dumps(value, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
            newline="\n",
        )
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def _read_json(path: Path) -> dict[str, Any]:
    value = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(value, dict):
        raise ArchiveV2Error(f"Expected a JSON object: {path}")
    return value


def _git(root: Path, *arguments: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    result = subprocess.run(
        ["git", *arguments],
        cwd=root,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    if check and result.returncode:
        raise RuntimeError(f"git {' '.join(arguments[:3])} failed: {result.stderr.strip()}")
    return result


def _is_ancestor(root: Path, ancestor: str, descendant: str) -> bool:
    return _git(root, "merge-base", "--is-ancestor", ancestor, descendant, check=False).returncode == 0


def _prepare_checkout(root: Path) -> None:
    if _git(root, "branch", "--show-current").stdout.strip() != "main":
        raise ArchiveV2Error("Production publishing requires branch main")
    if _git(root, "status", "--porcelain").stdout.strip():
        raise ArchiveV2Error("Production publishing requires a clean working tree")
    _git(root, "fetch", "origin", "main")
    head = _git(root, "rev-parse", "HEAD").stdout.strip()
    remote = _git(root, "rev-parse", "origin/main").stdout.strip()
    if head == remote:
        return
    if _is_ancestor(root, head, remote):
        _git(root, "merge", "--ff-only", remote)
        return
    if not _is_ancestor(root, remote, head):
        subject = _git(root, "log", "-1", "--format=%s").stdout.strip()
        if subject.startswith("chore(release): publish archive-v2-"):
            result = _git(root, "rebase", "origin/main", check=False)
            if result.returncode:
                _git(root, "rebase", "--abort", check=False)
                raise ArchiveV2Error("Release metadata rebase on origin/main failed")
            return
        raise ArchiveV2Error("Local main and origin/main have diverged")


def _push_metadata(root: Path) -> None:
    _git(root, "fetch", "origin", "main")
    head = _git(root, "rev-parse", "HEAD").stdout.strip()
    remote = _git(root, "rev-parse", "origin/main").stdout.strip()
    if head == remote or _is_ancestor(root, head, remote):
        return
    if not _is_ancestor(root, remote, head):
        raise ArchiveV2Error("Release metadata cannot be pushed without a rebase")
    result = _git(root, "push", "origin", "HEAD:refs/heads/main", check=False)
    if result.returncode:
        _git(root, "fetch", "origin", "main")
        remote = _git(root, "rev-parse", "origin/main").stdout.strip()
        head = _git(root, "rev-parse", "HEAD").stdout.strip()
        if not _is_ancestor(root, remote, head):
            rebased = _git(root, "rebase", "origin/main", check=False)
            if rebased.returncode:
                _git(root, "rebase", "--abort", check=False)
                raise RuntimeError("Release metadata rebase on origin/main failed")
        retry = _git(root, "push", "origin", "HEAD:refs/heads/main", check=False)
        if retry.returncode:
            raise RuntimeError(f"Release metadata push failed: {retry.stderr.strip()}")


def _commit_metadata(root: Path, tag: str) -> None:
    manifest_dir = f"manifests/{tag}"
    index_file = INDEX_PATH.as_posix()
    staged_before = _git(root, "diff", "--cached", "--name-only").stdout.strip()
    if staged_before:
        raise ArchiveV2Error("The Git index already contains staged changes")
    _git(root, "add", "--", index_file, manifest_dir)
    changed = _git(root, "diff", "--cached", "--name-only").stdout.splitlines()
    allowed = {index_file, f"{manifest_dir}/ARCHIVE-V2-RELEASE.json", f"{manifest_dir}/SHA256SUMS.txt"}
    if set(changed) - allowed:
        raise ArchiveV2Error("Unexpected files staged for release metadata")
    if changed:
        _git(root, "commit", "-m", f"chore(release): publish {tag}")
    _push_metadata(root)


def _parse_source(value: str) -> tuple[str, str, Path]:
    platform, separator, remainder = value.partition(":")
    target, separator2, path = remainder.partition(":")
    if not separator or not separator2 or not platform or not target or not path:
        raise ArchiveV2Error(
            "Source must be PLATFORM:TARGET_ID:PATH"
        )
    return platform, target, Path(path).resolve()


def _tag_for(index: dict[str, Any], work_root: Path, created_at: str, root: Path) -> str:
    day = created_at[:10].replace("-", ".")
    used = {release["tag"] for release in index["releases"]}
    used.update(path.name for path in (root / "manifests").glob("archive-v2-delta-*"))
    number = 1
    while True:
        suffix = "" if number == 1 else f"-r{number}"
        candidate = f"archive-v2-delta-{day}-{day}{suffix}"
        if candidate not in used and not (work_root / "releases" / candidate).exists():
            return candidate
        number += 1


def _ingest_sources(
    private: ArchiveStore,
    sources: list[tuple[str, str, Path]],
    observed_at: str,
    profile_db: Path | None = None,
) -> list[dict[str, Any]]:
    results: list[dict[str, Any]] = []
    for platform, target, source in sources:
        if not source.is_dir():
            raise ArchiveV2Error(f"Upstream target does not exist: {source}")
        result = private.ingest_tree(
            source,
            platform=platform,
            target_id=target,
            idempotent_key_prefix=f"archive-v2-upstream:{platform}:{target}:",
            sequence=private.next_sequence(),
            observed_at=observed_at,
            source_kind="upstream-snapshot",
            label=f"archive-v2 production {target}",
        )
        results.append(result)
        if profile_db is not None and platform == "bilibili":
            with tempfile.TemporaryDirectory(prefix="profile-history-") as directory:
                root = Path(directory)
                count = export_history(profile_db, root, target)
                history = private.ingest_tree(
                    root,
                    platform=platform,
                    target_id=target,
                    idempotent_key_prefix=f"archive-v2-profile:{target}:",
                    sequence=private.next_sequence(),
                    observed_at=observed_at,
                    source_kind="profile-history",
                    label=f"Profile observations for {target}",
                )
                results.append(dict(history, observations=count))
    return results


def publish_existing(
    package: Path,
    *,
    repo_root: Path,
    repository: str,
    publish: bool,
) -> dict[str, Any]:
    root = repo_root.resolve()
    _prepare_checkout(root)
    if not publish:
        record = release_record(package)
        return {"uploaded": False, "release": record}
    record = publish_package(package, GitHubBackend(repository))
    install_release_metadata(root, package, repository=repository)
    _commit_metadata(root, record["tag"])
    return {"uploaded": True, "release": record}


def run_incremental(
    *,
    private_store: Path,
    public_store: Path,
    work_root: Path,
    repo_root: Path,
    repository: str,
    sources: list[tuple[str, str, Path]],
    publish: bool,
    profile_db: Path | None = None,
) -> dict[str, Any]:
    root = repo_root.resolve()
    work = work_root.resolve()
    work.mkdir(parents=True, exist_ok=True)
    index_path = root / INDEX_PATH
    pending_path = work / "pending.json"
    _prepare_checkout(root)
    index = load_index(index_path, repository)
    if not index["releases"]:
        raise ArchiveV2Error("Publish and index the archive-v2 base first")
    if not private_store.is_dir() or not public_store.is_dir():
        raise ArchiveV2Error("Private and public production stores must exist")

    private = ArchiveStore(private_store)
    public = ArchiveStore(public_store)
    if pending_path.exists():
        pending = _read_json(pending_path)
        if not pending.get("tag") or not pending.get("package"):
            raise ArchiveV2Error("Production publication record is invalid")
        tag = pending["tag"]
        package = Path(pending["package"])
        base_tag = pending["base_tag"]
        parent_tag = pending["parent_tag"]
        sequence = int(pending["sequence"])
        created_at = pending["created_at"]
        ingested: list[dict[str, Any]] = []
    else:
        created_at = datetime.now(timezone.utc).replace(microsecond=0).isoformat()
        ingested = _ingest_sources(
            private, sources, created_at, profile_db
        )
        head = index["releases"][-1]
        tag = _tag_for(index, work, created_at, root)
        package = work / "releases" / tag
        base_tag = index["base_tag"]
        parent_tag = head["tag"]
        sequence = int(head["sequence"]) + 1
        pending = {
            "tag": tag,
            "package": str(package),
            "base_tag": base_tag,
            "parent_tag": parent_tag,
            "sequence": sequence,
            "created_at": created_at,
        }
        _json(pending_path, pending)

    delta = publish_public_delta(
        private,
        public,
        package,
        tag=tag,
        base_tag=base_tag,
        parent_tag=parent_tag,
        sequence=sequence,
        observed_at=created_at,
        created_at=created_at,
    )
    if not delta["published"]:
        pending_path.unlink(missing_ok=True)
        return {
            "published": False,
            "ingested": ingested,
            "changed_count": 0,
        }

    if not publish:
        pending_path.unlink(missing_ok=True)
        return {
            "published": False,
            "packaged": True,
            "ingested": ingested,
            "changed_count": delta["changed_count"],
            "package": delta["package"],
        }

    record = publish_package(package, GitHubBackend(repository))
    install_release_metadata(root, package, repository=repository)
    _commit_metadata(root, tag)
    pending_path.unlink(missing_ok=True)
    return {
        "published": True,
        "ingested": ingested,
        "delta": delta,
        "release": record,
    }


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)

    existing = commands.add_parser(
        "publish-existing", help="upload and index one verified local package"
    )
    existing.add_argument("package", type=Path)
    existing.add_argument("--repo-root", type=Path, required=True)
    existing.add_argument("--repo", required=True)
    existing.add_argument("--publish", action="store_true")

    run = commands.add_parser(
        "run", help="ingest upstream targets and publish one public delta"
    )
    run.add_argument("--private-store", type=Path, required=True)
    run.add_argument("--public-store", type=Path, required=True)
    run.add_argument("--work-root", type=Path, required=True)
    run.add_argument("--repo-root", type=Path, required=True)
    run.add_argument("--repo", required=True)
    run.add_argument(
        "--source",
        action="append",
        required=True,
        metavar="PLATFORM:TARGET_ID:PATH",
    )
    run.add_argument("--profile-db", type=Path, help="Read Bilibili profile history from upstream SQLite")
    run.add_argument("--publish", action="store_true")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        git_dir = Path(
            _git(args.repo_root.resolve(), "rev-parse", "--absolute-git-dir").stdout.strip()
        )
        with exclusive_lock(git_dir / "weimingzi-publish.lock", "publication"):
            if args.command == "publish-existing":
                result = publish_existing(
                    args.package,
                    repo_root=args.repo_root,
                    repository=args.repo,
                    publish=args.publish,
                )
            else:
                result = run_incremental(
                    private_store=args.private_store,
                    profile_db=args.profile_db,
                    public_store=args.public_store,
                    work_root=args.work_root,
                    repo_root=args.repo_root,
                    repository=args.repo,
                    sources=[_parse_source(value) for value in args.source],
                    publish=args.publish,
                )
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0
    except (ArchiveV2Error, OSError, sqlite3.Error, ValueError, KeyError, RuntimeError) as exc:
        print(f"publish-archive-v2: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
