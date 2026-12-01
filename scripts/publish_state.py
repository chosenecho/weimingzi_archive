#!/usr/bin/env python3
"""Direct, idempotent GitHub Release + Git metadata publisher."""
from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path
from typing import Callable

from archive_common import sha256_file, validate_manifest


class PublishBackend:
    """Thin GitHub CLI (`gh`) and Git wrapper."""

    def __init__(self, repo_root: Path, repo: str):
        if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repo):
            raise ValueError("Expected GitHub repository owner/name")
        self.root = Path(repo_root).resolve()
        self.repo = repo

    def run(self, args: list[str], *, missing_ok: bool = False) -> str | None:
        proc = subprocess.run(
            args, cwd=str(self.root), capture_output=True, text=True, encoding="utf-8", errors="replace"
        )
        if proc.returncode:
            if missing_ok and ("HTTP 404" in proc.stderr or "release not found" in proc.stderr.lower()):
                return None
            raise RuntimeError(f"Command failed ({proc.returncode}): {' '.join(args[:4])}")
        return proc.stdout

    def ensure_clean_main(self) -> None:
        if (self.run(["git", "branch", "--show-current"]) or "").strip() != "main":
            raise RuntimeError("Publication requires branch main")
        if (self.run(["git", "status", "--porcelain"]) or "").strip():
            raise RuntimeError("Publication requires a clean working tree")

    def get_release(self, tag: str) -> dict | None:
        raw = self.run(
            ["gh", "release", "view", tag, "--repo", self.repo, "--json", "isDraft,assets"],
            missing_ok=True,
        )
        return json.loads(raw) if raw else None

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

    def commit_and_push(self, message: str) -> None:
        paths = [p for p in ("README.md", "catalog", "manifests") if (self.root / p).exists()]
        if not paths:
            return
        self.run(["git", "add", "--", *paths])
        if not (self.run(["git", "status", "--porcelain"]) or "").strip():
            return
        self.run(["git", "commit", "-m", message])
        self.run(["git", "push", "origin", "main"])


def _verify_package(pkg: dict) -> tuple[str, str, Path, list[Path]]:
    out_dir = Path(pkg["out_dir"]).resolve()
    manifest_path = out_dir / "MANIFEST.json"
    sums_path = out_dir / "SHA256SUMS.txt"
    if not manifest_path.is_file() or not sums_path.is_file():
        raise FileNotFoundError(f"Missing MANIFEST.json or SHA256SUMS.txt in {out_dir}")
    manifest = validate_manifest(json.loads(manifest_path.read_text(encoding="utf-8")))
    tag = pkg["tag"]
    if manifest["tag"] != tag:
        raise ValueError(f"Manifest tag mismatch: {manifest['tag']} != {tag}")

    sums: dict[str, str] = {}
    for line in sums_path.read_text(encoding="utf-8").splitlines():
        if line.strip():
            digest, name = line.split(None, 1)
            sums[name.lstrip("*")] = digest.lower()

    names = [a["name"] for a in manifest["assets"]]
    if manifest.get("changes"):
        names.append(manifest["changes"]["name"])
    names.extend(["MANIFEST.json", "SHA256SUMS.txt"])

    files: list[Path] = []
    for name in dict.fromkeys(names):
        path = out_dir / name
        if not path.is_file():
            raise FileNotFoundError(f"Missing release asset: {path}")
        digest = sha256_file(path)
        if name != "SHA256SUMS.txt" and sums.get(name) != digest:
            raise ValueError(f"Checksum mismatch for {name}")
        files.append(path)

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
) -> None:
    """Verify local assets, upload to GitHub Releases, then commit/push repo metadata."""
    if not packages:
        raise ValueError("No packages to publish")
    root = Path(repo_root).resolve()
    backend = backend or PublishBackend(root, repo)
    backend.ensure_clean_main()

    verified = [_verify_package(pkg) for pkg in packages]

    for tag, title, out_dir, files in verified:
        existing = backend.get_release(tag)
        if existing is None:
            backend.create_release(tag, title, out_dir / "RELEASE_NOTES.md", files, draft=draft)
        else:
            existing_names = {a["name"] for a in existing.get("assets", [])}
            missing = [f for f in files if f.name not in existing_names]
            if missing:
                backend.upload_assets(tag, missing)
            if existing.get("isDraft") and not draft:
                backend.publish_draft(tag)

    if not draft:
        update_metadata_callback(root)
        tags = ", ".join(tag for tag, _, _, _ in verified)
        backend.commit_and_push(f"chore(release): publish {tags}")

    if not keep_dist and not draft:
        for _, _, out_dir, _ in verified:
            if out_dir.exists():
                shutil.rmtree(out_dir)
