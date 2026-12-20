"""GitHub Release publishing and the archive-v2 Git index."""

from __future__ import annotations

from hashlib import sha256
import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
from typing import Any

from .store import ArchiveV2Error
from .release import CHECKSUM_FILE, RELEASE_MANIFEST, verify_release


INDEX_FORMAT = "weimingzi-archive-v2-releases"
INDEX_SCHEMA_VERSION = 1
INDEX_PATH = Path("catalog/archive-v2-releases.json")


def _digest(path: Path) -> str:
    value = sha256()
    with path.open("rb") as handle:
        while block := handle.read(1024 * 1024):
            value.update(block)
    return value.hexdigest()


def _write_json(path: Path, value: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(
        prefix=path.name + ".", suffix=".tmp", dir=path.parent
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            json.dump(value, handle, ensure_ascii=False, indent=2)
            handle.write("\n")
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def _copy_exact(source: Path, destination: Path) -> None:
    raw = source.read_bytes()
    if destination.exists():
        if destination.is_symlink() or destination.read_bytes() != raw:
            raise ArchiveV2Error(f"Existing release metadata differs: {destination}")
        return
    destination.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(
        prefix=destination.name + ".", suffix=".tmp", dir=destination.parent
    )
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(raw)
        os.replace(temporary, destination)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def release_record(package: str | os.PathLike[str]) -> dict[str, Any]:
    """Describe one verified local package using only stable public fields."""

    verified = verify_release(package)
    manifest = verified["manifest"]
    assets = manifest["assets"]
    record: dict[str, Any] = {
        "tag": manifest["tag"],
        "release_type": manifest["release_type"],
        "base_tag": manifest["base_tag"],
        "parent_tag": manifest["parent_tag"],
        "sequence": manifest["sequence"],
        "manifest_sha256": verified["manifest_sha256"],
        "created_at_utc": manifest["created_at_utc"],
        "assets": len(assets),
        "raw_bytes": sum(int(asset["raw_bytes"]) for asset in assets),
        "archive_bytes": sum(int(asset["archive_bytes"]) for asset in assets),
    }
    if manifest["release_type"] == "delta":
        record["files"] = sum(
            len(operation["files"]) for operation in manifest["operations"]
        )
    return record


def new_index(repository: str) -> dict[str, Any]:
    if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repository):
        raise ArchiveV2Error("Expected GitHub repository owner/name")
    return {
        "format": INDEX_FORMAT,
        "schema_version": INDEX_SCHEMA_VERSION,
        "repository": repository,
        "base_tag": "",
        "releases": [],
    }


def validate_index(value: Any, repository: str | None = None) -> dict[str, Any]:
    if (
        not isinstance(value, dict)
        or value.get("format") != INDEX_FORMAT
        or value.get("schema_version") != INDEX_SCHEMA_VERSION
        or not isinstance(value.get("releases"), list)
    ):
        raise ArchiveV2Error("Unsupported archive-v2 release index")
    if repository is not None and value.get("repository") != repository:
        raise ArchiveV2Error("Archive-v2 release index belongs to another repository")
    last_tag = ""
    last_sequence = -1
    base_tag = ""
    for release in value["releases"]:
        if not isinstance(release, dict):
            raise ArchiveV2Error("Invalid release entry in archive-v2 index")
        tag = release.get("tag")
        sequence = release.get("sequence")
        digest = release.get("manifest_sha256")
        if (
            not isinstance(tag, str)
            or not isinstance(sequence, int)
            or isinstance(sequence, bool)
            or not isinstance(digest, str)
            or not re.fullmatch(r"[0-9a-f]{64}", digest)
        ):
            raise ArchiveV2Error("Invalid release entry in archive-v2 index")
        if not base_tag:
            if release.get("release_type") != "base" or sequence != 0:
                raise ArchiveV2Error("Archive-v2 index must begin with a base")
            base_tag = tag
            if release.get("base_tag") != tag:
                raise ArchiveV2Error("Archive-v2 base tag is inconsistent")
        elif release.get("release_type") != "delta":
            raise ArchiveV2Error("Archive-v2 index can contain only one base")
        if release.get("base_tag") != base_tag:
            raise ArchiveV2Error("Archive-v2 index mixes different bases")
        if sequence != last_sequence + 1:
            raise ArchiveV2Error("Archive-v2 index sequence is not continuous")
        if sequence and release.get("parent_tag") != last_tag:
            raise ArchiveV2Error("Archive-v2 index parent does not match its predecessor")
        last_tag, last_sequence = str(tag), sequence
    if value.get("base_tag") != base_tag:
        raise ArchiveV2Error("Archive-v2 index base tag does not match its entries")
    return value


def load_index(path: str | os.PathLike[str], repository: str | None = None) -> dict[str, Any]:
    index_path = Path(path)
    try:
        value = json.loads(index_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ArchiveV2Error(f"Cannot read archive-v2 release index: {index_path}") from exc
    return validate_index(value, repository)


def append_release(index: dict[str, Any], record: dict[str, Any]) -> dict[str, Any]:
    """Return an index with one release added, or confirm an exact retry."""

    releases = index["releases"]
    for existing in releases:
        if existing["tag"] == record["tag"]:
            if existing != record:
                raise ArchiveV2Error(
                    f"Release tag already has different metadata: {record['tag']}"
                )
            return index
    if not releases:
        if record.get("release_type") != "base" or record.get("sequence") != 0:
            raise ArchiveV2Error("The first archive-v2 release must be a base")
        if record.get("base_tag") != record.get("tag"):
            raise ArchiveV2Error("Archive-v2 base tag is inconsistent")
        updated = dict(index)
        updated["base_tag"] = record["tag"]
        updated["releases"] = [record]
        return updated
    previous = releases[-1]
    if (
        record.get("release_type") != "delta"
        or record.get("base_tag") != index["base_tag"]
        or record.get("parent_tag") != previous["tag"]
        or record.get("sequence") != previous["sequence"] + 1
    ):
        raise ArchiveV2Error("Archive-v2 release does not extend the indexed chain")
    updated = dict(index)
    updated["releases"] = [*releases, record]
    return updated


def install_release_metadata(
    repo_root: str | os.PathLike[str],
    package: str | os.PathLike[str],
    *,
    repository: str,
) -> dict[str, Any]:
    """Copy immutable controls and add one verified package to the Git index."""

    root = Path(repo_root).resolve()
    package_path = Path(package).resolve()
    record = release_record(package_path)
    index_path = root / INDEX_PATH
    if index_path.exists():
        index = load_index(index_path, repository)
    else:
        index = new_index(repository)
        if record["release_type"] != "base":
            raise ArchiveV2Error("Publish a base before the first delta")
    folder = root / "manifests" / record["tag"]
    _copy_exact(package_path / RELEASE_MANIFEST, folder / RELEASE_MANIFEST)
    _copy_exact(package_path / CHECKSUM_FILE, folder / CHECKSUM_FILE)
    updated = append_release(index, record)
    if updated != index or not index_path.exists():
        _write_json(index_path, updated)
    return record


class GitHubBackend:
    """Only the GitHub operations needed by archive-v2 publishing."""

    def __init__(self, repository: str) -> None:
        if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repository):
            raise ArchiveV2Error("Expected GitHub repository owner/name")
        self.repository = repository

    def _run(self, arguments: list[str], *, missing_ok: bool = False) -> str | None:
        result = subprocess.run(
            arguments,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )
        if result.returncode:
            if missing_ok and (
                "HTTP 404" in result.stderr
                or "release not found" in result.stderr.lower()
            ):
                return None
            raise RuntimeError(
                f"Command failed ({result.returncode}): {' '.join(arguments[:4])}"
            )
        return result.stdout

    def release_pages(self) -> list[dict[str, Any]]:
        raw = self._run(
            [
                "gh",
                "api",
                f"repos/{self.repository}/releases?per_page=100",
                "--paginate",
                "--slurp",
            ]
        )
        pages = json.loads(raw or "[]")
        if not isinstance(pages, list) or not all(isinstance(page, list) for page in pages):
            raise ArchiveV2Error("GitHub returned an invalid release list")
        return [item for page in pages for item in page]

    def get_release(self, tag: str) -> dict[str, Any] | None:
        raw = self._run(
            [
                "gh",
                "release",
                "view",
                tag,
                "--repo",
                self.repository,
                "--json",
                "isDraft,assets,url",
            ],
            missing_ok=True,
        )
        if raw:
            return json.loads(raw)
        matches = [item for item in self.release_pages() if item.get("tag_name") == tag]
        if not matches:
            return None
        release = min(matches, key=lambda item: bool(item.get("draft")))
        assets = json.loads(
            self._run(
                [
                    "gh",
                    "api",
                    f"repos/{self.repository}/releases/{release['id']}/assets?per_page=100",
                    "--paginate",
                    "--slurp",
                ]
            )
            or "[]"
        )
        if not isinstance(assets, list) or not all(isinstance(page, list) for page in assets):
            raise ArchiveV2Error("GitHub returned an invalid asset list")
        return {
            "isDraft": bool(release.get("draft")),
            "assets": [asset for page in assets for asset in page],
            "url": release.get("html_url"),
        }

    def create_draft(self, tag: str, manifest_sha256: str, files: list[Path]) -> None:
        notes = (
            f"Archive format 2 release `{tag}`.\n\n"
            f"Manifest SHA-256: `{manifest_sha256}`"
        )
        self._run(
            [
                "gh",
                "release",
                "create",
                tag,
                "--repo",
                self.repository,
                "--title",
                tag,
                "--notes",
                notes,
                "--draft",
                "--latest=false",
                *[str(path) for path in files],
            ]
        )

    def upload_missing(self, tag: str, files: list[Path]) -> None:
        if files:
            self._run(
                [
                    "gh",
                    "release",
                    "upload",
                    tag,
                    "--repo",
                    self.repository,
                    *[str(path) for path in files],
                ]
            )

    def publish_draft(self, tag: str) -> None:
        self._run(
            [
                "gh",
                "release",
                "edit",
                tag,
                "--repo",
                self.repository,
                "--draft=false",
                "--latest=false",
            ]
        )


def release_files(package: str | os.PathLike[str]) -> tuple[dict[str, Any], list[Path], dict[str, str]]:
    verified = verify_release(package)
    root = Path(package).resolve()
    manifest = verified["manifest"]
    names = [
        *[asset["name"] for asset in manifest["assets"]],
        RELEASE_MANIFEST,
        CHECKSUM_FILE,
    ]
    files = [root / name for name in names]
    expected = {}
    for path in files:
        if not path.is_file() or path.is_symlink() or path.resolve().parent != root:
            raise ArchiveV2Error(f"Invalid release asset path: {path}")
        expected[path.name] = _digest(path)
    if expected[RELEASE_MANIFEST] != verified["manifest_sha256"]:
        raise ArchiveV2Error("Release manifest changed after verification")
    return manifest, files, expected


def _verify_remote(
    release: dict[str, Any] | None,
    tag: str,
    expected: dict[str, str],
) -> dict[str, dict[str, Any]]:
    if release is None:
        raise ArchiveV2Error(f"GitHub Release is missing: {tag}")
    assets = {item["name"]: item for item in release.get("assets", [])}
    extra = sorted(set(assets) - set(expected))
    if extra:
        raise ArchiveV2Error(f"GitHub Release has unexpected assets: {extra[:5]}")
    for name, digest in expected.items():
        asset = assets.get(name)
        if asset is None or asset.get("state", "uploaded") != "uploaded":
            raise ArchiveV2Error(f"GitHub Release asset is missing: {tag}/{name}")
        remote_digest = asset.get("digest")
        if remote_digest != f"sha256:{digest}":
            raise ArchiveV2Error(
                f"GitHub Release digest mismatch: {tag}/{name}"
            )
    return assets


def publish_package(
    package: str | os.PathLike[str],
    backend: GitHubBackend,
    *,
    draft_only: bool = False,
) -> dict[str, Any]:
    """Upload or resume one package and verify every GitHub asset digest."""

    manifest, files, expected = release_files(package)
    tag = manifest["tag"]
    release = backend.get_release(tag)
    existing_names = (
        {asset["name"] for asset in release.get("assets", [])} if release else set()
    )
    extra = sorted(existing_names - set(expected))
    if extra:
        raise ArchiveV2Error(f"GitHub Release has unexpected assets: {extra[:5]}")
    if release is None:
        backend.create_draft(tag, release_record(package)["manifest_sha256"], files)
    else:
        for name in existing_names:
            asset = next(
                item for item in release["assets"] if item["name"] == name
            )
            if asset.get("digest") != f"sha256:{expected[name]}":
                raise ArchiveV2Error(
                    f"GitHub Release digest mismatch: {tag}/{name}"
                )
        backend.upload_missing(
            tag, [path for path in files if path.name not in existing_names]
        )
    release = backend.get_release(tag)
    _verify_remote(release, tag, expected)
    if not draft_only and release and release.get("isDraft"):
        backend.publish_draft(tag)
        _verify_remote(backend.get_release(tag), tag, expected)
    return release_record(package)
