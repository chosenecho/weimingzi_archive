"""One-time import of immutable public archive releases into format 2."""

from __future__ import annotations

from datetime import datetime, timezone
from hashlib import sha256
from pathlib import Path, PurePosixPath
import json
import os
import shutil
import tarfile
from typing import Any

from .store import ArchiveStore, ArchiveV2Error


TARGET_CONFIG = {
    "bili_23191782": ("bilibili", "23191782"),
    "yt_wujixuanshi": ("youtube", None),
}


def _file_digest(path: Path) -> str:
    digest = sha256()
    with path.open("rb") as stream:
        while block := stream.read(1024 * 1024):
            digest.update(block)
    return digest.hexdigest()


def _timestamp(value: str) -> str:
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        raise ArchiveV2Error("Release time has no timezone")
    return parsed.astimezone(timezone.utc).replace(microsecond=0).isoformat()


def _safe_tar_members(archive: tarfile.TarFile) -> list[tarfile.TarInfo]:
    result = archive.getmembers()
    for member in result:
        path = PurePosixPath(member.name)
        if (
            path.is_absolute()
            or ".." in path.parts
            or not (member.isfile() or member.isdir())
        ):
            raise ArchiveV2Error(f"Unsafe release member: {member.name}")
        if member.name.startswith(("data/db/", "data/state/")):
            continue
    return result


def _extract_content_asset(archive_path: Path, destination: Path) -> int:
    files = 0
    with tarfile.open(archive_path, "r:gz") as archive:
        for member in _safe_tar_members(archive):
            if member.name.startswith(("data/db/", "data/state/")):
                continue
            output = destination.joinpath(*PurePosixPath(member.name).parts)
            if member.isdir():
                output.mkdir(parents=True, exist_ok=True)
                continue
            output.parent.mkdir(parents=True, exist_ok=True)
            stream = archive.extractfile(member)
            if stream is None:
                raise ArchiveV2Error(f"Cannot read release member: {member.name}")
            temporary = output.with_name(output.name + ".migration-tmp")
            with stream, temporary.open("wb") as target:
                shutil.copyfileobj(stream, target, 1024 * 1024)
            temporary.replace(output)
            files += 1
    return files


def _link_or_copy(source: Path, destination: Path) -> None:
    destination.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.link(source, destination)
    except OSError:
        shutil.copy2(source, destination)


def migrate_public_releases(
    store: ArchiveStore,
    releases: list[tuple[Path, int]],
    work_directory: str | Path,
    report_path: str | Path,
) -> dict[str, Any]:
    """Overlay historical public releases in order and import every target.

    Each input directory must contain its original MANIFEST.json and assets.
    The caller supplies the base first and then each descendant in order.
    """

    work = Path(work_directory).resolve()
    if work.exists() and any(work.iterdir()):
        raise ArchiveV2Error(f"Migration work directory is not empty: {work}")
    work.mkdir(parents=True, exist_ok=True)
    report: dict[str, Any] = {
        "format_version": 2,
        "source_kind": "old-public-release-overlay",
        "releases": [],
    }
    previous_base = ""
    cumulative: dict[tuple[str, str, str], str] = {}
    for release_index, (release_dir, base_sequence) in enumerate(releases):
        release = Path(release_dir).resolve()
        manifest_path = release / "MANIFEST.json"
        if not manifest_path.is_file():
            raise ArchiveV2Error(f"Release manifest is missing: {manifest_path}")
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        if manifest.get("tag") is None or manifest.get("release_type") not in {
            "base",
            "delta",
        }:
            raise ArchiveV2Error(f"Not an archive release manifest: {manifest_path}")
        if manifest.get("release_type") == "delta":
            if manifest.get("parent_tag") != previous_base:
                raise ArchiveV2Error(
                    f"Release {manifest['tag']} does not follow {previous_base}"
                )
        elif release_index != 0:
            raise ArchiveV2Error("A base release must be the first migration input")
        created_at = _timestamp(manifest["created_at_utc"])
        assets_report = []
        extracted_files = 0
        release_work = work / f"{release_index:02d}-{manifest['tag']}"
        release_work.mkdir(parents=True)
        for asset in manifest.get("assets", []):
            if asset.get("module") != "archive" or asset.get("kind") == "sqlite-db":
                continue
            asset_path = release / asset["name"]
            if not asset_path.is_file():
                raise ArchiveV2Error(f"Release asset is missing: {asset_path}")
            actual = _file_digest(asset_path)
            if actual != asset.get("sha256"):
                raise ArchiveV2Error(f"Release asset digest mismatch: {asset_path}")
            count = _extract_content_asset(asset_path, release_work)
            extracted_files += count
            assets_report.append(
                {
                    "name": asset["name"],
                    "sha256": actual,
                    "files": count,
                }
            )
        imported = []
        archive_root = release_work / "data" / "archive"
        if not archive_root.is_dir():
            raise ArchiveV2Error("Release content assets contained no archive root")
        target_dirs = sorted(
            target_dir
            for platform_dir in archive_root.iterdir()
            if platform_dir.is_dir()
            for target_dir in platform_dir.iterdir()
            if target_dir.is_dir()
        )
        file_report: list[dict[str, Any]] = []
        for target_index, target_dir in enumerate(target_dirs):
            if target_dir.name not in TARGET_CONFIG:
                raise ArchiveV2Error(
                    f"No target mapping for archive directory {target_dir.name}"
                )
            platform, platform_uid = TARGET_CONFIG[target_dir.name]
            if target_dir.parent.name != platform:
                raise ArchiveV2Error(
                    f"Target {target_dir.name} is under {target_dir.parent.name}, "
                    f"expected {platform}"
                )
            target_files: list[tuple[str, Path, str]] = []
            for path in sorted(target_dir.rglob("*")):
                if not path.is_file():
                    continue
                relpath = path.relative_to(target_dir).as_posix()
                digest = _file_digest(path)
                key = (platform, target_dir.name, relpath)
                prior = cumulative.get(key)
                if prior == digest:
                    status = "unchanged"
                elif prior is None:
                    status = "new"
                    target_files.append((relpath, path, digest))
                else:
                    status = "changed"
                    target_files.append((relpath, path, digest))
                cumulative[key] = digest
                file_report.append(
                    {
                        "platform": platform,
                        "target_id": target_dir.name,
                        "relpath": relpath,
                        "sha256": digest,
                        "size": path.stat().st_size,
                        "status": status,
                    }
                )
            if not target_files:
                imported.append(
                    {
                        "target_id": target_dir.name,
                        "platform": platform,
                        "files": 0,
                        "new_file_versions": 0,
                        "unchanged_delivery": True,
                    }
                )
                continue
            import_root = (
                work
                / "imports"
                / f"{release_index:02d}"
                / platform
                / target_dir.name
            )
            if import_root.exists():
                raise ArchiveV2Error(
                    f"Duplicate target directory in release: {import_root}"
                )
            for relpath, source, _ in target_files:
                _link_or_copy(
                    source,
                    import_root.joinpath(*PurePosixPath(relpath).parts),
                )
            sequence = base_sequence + target_index
            result = store.ingest_tree(
                import_root,
                platform=platform,
                target_id=target_dir.name,
                target_uid=platform_uid,
                delivery_key=f"old-public:{manifest['tag']}:{target_dir.name}",
                sequence=sequence,
                observed_at=created_at,
                source_kind="old-public-release",
                label=manifest["tag"],
                metadata={
                    "tag": manifest["tag"],
                    "release_type": manifest["release_type"],
                    "assets": [item["name"] for item in assets_report],
                    "scope": "projected public release; not private original",
                    "changed_files": len(target_files),
                },
            )
            imported.append(
                {
                    "target_id": target_dir.name,
                    "platform": platform,
                    **result,
                }
            )
        report["releases"].append(
            {
                "tag": manifest["tag"],
                "release_type": manifest["release_type"],
                "created_at": created_at,
                "manifest_sha256": _file_digest(manifest_path),
                "assets": assets_report,
                "extracted_files": extracted_files,
                "files": file_report,
                "file_status_counts": {
                    status: sum(
                        1 for item in file_report if item["status"] == status
                    )
                    for status in ("new", "changed", "unchanged")
                },
                "imported": imported,
            }
        )
        previous_base = manifest["tag"]
    report["store"] = store.stats()
    report["object_verification"] = store.verify_objects()
    destination = Path(report_path).resolve()
    destination.parent.mkdir(parents=True, exist_ok=True)
    temporary = destination.with_name(destination.name + ".tmp")
    temporary.write_text(
        json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    temporary.replace(destination)
    return report
