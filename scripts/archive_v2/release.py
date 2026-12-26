"""Versioned archive format 2 release packages and restoration."""

from __future__ import annotations

from hashlib import sha256
from pathlib import Path, PurePosixPath
import json
import os
import re
import shutil
import sqlite3
import tarfile
import tempfile
from typing import Any, Iterable

from .snapshot import (
    create_snapshot,
    MANIFEST_NAME,
    update_public_store,
    verify_snapshot,
)
from .store import ArchiveStore, ArchiveV2Error, canonical_json, utc_now, validate_time


RELEASE_FORMAT = "weimingzi-archive-v2-release"
RELEASE_MANIFEST = "ARCHIVE-V2-RELEASE.json"
CHECKSUM_FILE = "SHA256SUMS.txt"
PREFERRED_PART_BYTES = 450 * 1024 * 1024
MAX_ASSET_BYTES = 2 * 1024 * 1024 * 1024
TAG_PATTERN = re.compile(
    r"^archive-v2-(base|delta)-[0-9A-Za-z][0-9A-Za-z._-]*$"
)


def _digest_file(path: Path) -> str:
    digest = sha256()
    with path.open("rb") as stream:
        while block := stream.read(1024 * 1024):
            digest.update(block)
    return digest.hexdigest()


def _write_json(path: Path, value: Any) -> None:
    path.write_text(
        json.dumps(value, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
        newline="\n",
    )


def _safe_arcname(value: str) -> str:
    path = PurePosixPath(value)
    if path.is_absolute() or not path.parts or ".." in path.parts:
        raise ArchiveV2Error(f"Unsafe release path: {value}")
    return path.as_posix()


def _prepare_output(destination: str | os.PathLike[str]) -> tuple[Path, Path]:
    target = Path(destination).resolve()
    if target.exists() and (not target.is_dir() or any(target.iterdir())):
        raise ArchiveV2Error(f"Release destination is not empty: {target}")
    target.parent.mkdir(parents=True, exist_ok=True)
    staging = Path(tempfile.mkdtemp(prefix=f".{target.name}.stage-", dir=target.parent))
    return target, staging


def _commit_output(target: Path, staging: Path) -> None:
    if target.exists():
        target.rmdir()
    os.replace(staging, target)


def _file_entries(files: Iterable[tuple[Path, str]]) -> list[dict[str, Any]]:
    result: list[dict[str, Any]] = []
    seen: set[str] = set()
    for source, arcname in files:
        source = Path(source).resolve()
        if not source.is_file() or source.is_symlink():
            raise ArchiveV2Error(f"Release input is not a regular file: {source}")
        name = _safe_arcname(arcname)
        if name in seen:
            raise ArchiveV2Error(f"Duplicate release member: {name}")
        seen.add(name)
        result.append(
            {
                "path": name,
                "source": source,
                "size": source.stat().st_size,
                "sha256": _digest_file(source),
            }
        )
    return sorted(result, key=lambda item: item["path"])


class _SliceReader:
    def __init__(self, path: Path, offset: int, size: int):
        self.path = path
        self.offset = offset
        self.remaining = size
        self.digest = sha256()
        self._stream = path.open("rb")
        self._stream.seek(offset)

    def read(self, size: int = -1) -> bytes:
        if self.remaining == 0:
            return b""
        amount = self.remaining if size < 0 else min(size, self.remaining)
        block = self._stream.read(amount)
        if not block:
            return b""
        self.remaining -= len(block)
        self.digest.update(block)
        return block

    @property
    def hexdigest(self) -> str:
        return self.digest.hexdigest()

    def close(self) -> None:
        self._stream.close()

    def __enter__(self) -> "_SliceReader":
        return self

    def __exit__(self, *args: object) -> None:
        self.close()


def _write_parts(
    entries: list[dict[str, Any]],
    destination: Path,
    prefix: str,
    part_kind: str,
    preferred_bytes: int,
) -> list[dict[str, Any]]:
    segments: list[dict[str, Any]] = []
    member_counter = 0
    for entry in entries:
        if entry["size"] <= preferred_bytes:
            member_counter += 1
            segments.append(
                {
                    "member": entry["path"],
                    "path": entry["path"],
                    "source": entry["source"],
                    "offset": 0,
                    "size": entry["size"],
                    "file_size": entry["size"],
                    "file_sha256": entry["sha256"],
                    "member_counter": member_counter,
                }
            )
            continue
        offset = 0
        while offset < entry["size"]:
            length = min(preferred_bytes, entry["size"] - offset)
            member_counter += 1
            segments.append(
                {
                    "member": f".archive-v2-segments/{member_counter:08d}",
                    "path": entry["path"],
                    "source": entry["source"],
                    "offset": offset,
                    "size": length,
                    "file_size": entry["size"],
                    "file_sha256": entry["sha256"],
                    "member_counter": member_counter,
                }
            )
            offset += length

    groups: list[list[dict[str, Any]]] = []
    current: list[dict[str, Any]] = []
    current_bytes = 0
    for segment in segments:
        if current and current_bytes + segment["size"] > preferred_bytes:
            groups.append(current)
            current = []
            current_bytes = 0
        current.append(segment)
        current_bytes += segment["size"]
    if current:
        groups.append(current)

    assets: list[dict[str, Any]] = []
    for index, group in enumerate(groups, start=1):
        name = f"{prefix}-part-{index:04d}.tar.gz"
        final = destination / name
        temporary = destination / (name + ".partial")
        try:
            with tarfile.open(
                temporary, mode="x:gz", compresslevel=1
            ) as archive:
                for segment in group:
                    info = tarfile.TarInfo(segment["member"])
                    info.size = segment["size"]
                    info.mode = 0o644
                    info.mtime = int(segment["source"].stat().st_mtime)
                    reader = _SliceReader(
                        segment["source"], segment["offset"], segment["size"]
                    )
                    with reader:
                        archive.addfile(info, reader)
                        if reader.remaining:
                            raise ArchiveV2Error(
                                f"Short read while packing: {segment['source']}"
                            )
                    segment["sha256"] = reader.hexdigest
            for source in {
                segment["source"] for segment in group
            }:
                expected = next(
                    segment["file_sha256"]
                    for segment in group
                    if segment["source"] == source
                )
                if _digest_file(source) != expected:
                    raise ArchiveV2Error(
                        f"Release input changed while packing: {source}"
                    )
            archive_bytes = temporary.stat().st_size
            if archive_bytes > MAX_ASSET_BYTES:
                raise ArchiveV2Error(
                    f"Release asset exceeds 2 GiB: {name} ({archive_bytes} bytes)"
                )
            temporary.replace(final)
        except Exception:
            temporary.unlink(missing_ok=True)
            raise
        assets.append(
            {
                "name": name,
                "kind": part_kind,
                "sha256": _digest_file(final),
                "archive_bytes": archive_bytes,
                "raw_bytes": sum(segment["size"] for segment in group),
                "files": [
                    {
                        "member": segment["member"],
                        "path": segment["path"],
                        "offset": segment["offset"],
                        "size": segment["size"],
                        "sha256": segment["sha256"],
                        "file_size": segment["file_size"],
                        "file_sha256": segment["file_sha256"],
                    }
                    for segment in group
                ],
            }
        )
    return assets


def _write_controls(destination: Path, manifest: dict[str, Any]) -> str:
    manifest_path = destination / RELEASE_MANIFEST
    _write_json(manifest_path, manifest)
    manifest_digest = _digest_file(manifest_path)
    lines = [
        f"{asset['sha256']}  {asset['name']}" for asset in manifest["assets"]
    ]
    lines.append(f"{manifest_digest}  {RELEASE_MANIFEST}")
    (destination / CHECKSUM_FILE).write_text(
        "\n".join(sorted(lines)) + "\n",
        encoding="utf-8",
        newline="\n",
    )
    return manifest_digest


def _validate_tag(tag: str, release_type: str) -> None:
    match = TAG_PATTERN.fullmatch(tag)
    if match is None or match.group(1) != release_type:
        raise ArchiveV2Error(
            "New archive releases use archive-v2-base-* or archive-v2-delta-* tags"
        )


def pack_base_release(
    store: ArchiveStore,
    destination: str | os.PathLike[str],
    *,
    tag: str,
    created_at: str | None = None,
    distribution_kind: str = "public",
    preferred_part_bytes: int = PREFERRED_PART_BYTES,
) -> dict[str, Any]:
    """Build a complete independently restorable archive format 2 baseline."""

    _validate_tag(tag, "base")
    target, staging = _prepare_output(destination)
    snapshot_temp = Path(tempfile.mkdtemp(prefix="archive-v2-base-snapshot-"))
    shutil.rmtree(snapshot_temp)
    stamp = validate_time(created_at) if created_at else utc_now()
    try:
        snapshot = create_snapshot(
            store,
            snapshot_temp,
            kind=distribution_kind,
            created_at=stamp,
            reset_release_state=True,
        )
        files = [
            (path, path.relative_to(snapshot).as_posix())
            for path in sorted(snapshot.rglob("*"))
            if path.is_file()
        ]
        entries = _file_entries(files)
        assets = _write_parts(
            entries,
            staging,
            tag,
            "snapshot-part",
            preferred_part_bytes,
        )
        manifest: dict[str, Any] = {
            "format": RELEASE_FORMAT,
            "schema_version": 1,
            "tag": tag,
            "release_type": "base",
            "base_tag": tag,
            "parent_tag": "",
            "sequence": 0,
            "created_at_utc": stamp,
            "distribution_kind": distribution_kind,
            "assets": assets,
            "operations": [],
            "public_mapping": [],
        }
        manifest_digest = _write_controls(staging, manifest)
        _commit_output(target, staging)
        return {
            "tag": tag,
            "release_type": "base",
            "manifest_sha256": manifest_digest,
            "assets": len(assets),
            "raw_bytes": sum(asset["raw_bytes"] for asset in assets),
            "archive_bytes": sum(asset["archive_bytes"] for asset in assets),
        }
    except Exception:
        shutil.rmtree(staging, ignore_errors=True)
        raise
    finally:
        shutil.rmtree(snapshot_temp, ignore_errors=True)


def _normalize_operations(
    tag: str,
    deliveries: list[dict[str, Any]],
    delta_root: Path,
) -> list[dict[str, Any]]:
    operations: list[dict[str, Any]] = []
    expected_paths: set[str] = set()
    seen_targets: set[tuple[str, str]] = set()
    for delivery in deliveries:
        platform = str(delivery["platform"])
        target_id = str(delivery["target_id"])
        identity = (platform, target_id)
        if identity in seen_targets:
            raise ArchiveV2Error(f"Duplicate delta target: {platform}/{target_id}")
        seen_targets.add(identity)
        files: list[dict[str, Any]] = []
        for item in delivery.get("files", []):
            relpath = _safe_arcname(item["relpath"])
            source = delta_root / platform / target_id / Path(*PurePosixPath(relpath).parts)
            if not source.is_file() or source.is_symlink():
                raise ArchiveV2Error(f"Delta file is missing: {source}")
            size = source.stat().st_size
            digest = _digest_file(source)
            if size != int(item["size"]) or digest != item["sha256"]:
                raise ArchiveV2Error(f"Delta file changed before packing: {source}")
            files.append({"relpath": relpath, "size": size, "sha256": digest})
            expected_paths.add(f"{platform}/{target_id}/{relpath}")
        if not files:
            continue
        operations.append(
            {
                "platform": platform,
                "target_id": target_id,
                "target_uid": delivery.get("target_uid"),
                "delivery_key": f"archive-v2-release:{tag}:{platform}:{target_id}",
                "sequence": delivery["sequence"],
                "files": sorted(files, key=lambda item: item["relpath"]),
            }
        )
    actual_paths = {
        path.relative_to(delta_root).as_posix()
        for path in delta_root.rglob("*")
        if path.is_file()
    }
    if actual_paths != expected_paths:
        missing = sorted(expected_paths - actual_paths)
        extra = sorted(actual_paths - expected_paths)
        raise ArchiveV2Error(
            f"Delta directory does not match update report; missing={missing[:5]}, "
            f"extra={extra[:5]}"
        )
    return operations


def pack_delta_release(
    delta_directory: str | os.PathLike[str],
    destination: str | os.PathLike[str],
    *,
    tag: str,
    base_tag: str,
    parent_tag: str,
    sequence: int,
    deliveries: list[dict[str, Any]],
    projection_updates: list[dict[str, Any]] | None = None,
    created_at: str | None = None,
    preferred_part_bytes: int = PREFERRED_PART_BYTES,
) -> dict[str, Any]:
    """Package only public files changed by one verified projection update."""

    _validate_tag(tag, "delta")
    if sequence < 1 or not parent_tag or parent_tag == tag:
        raise ArchiveV2Error("A delta requires a positive sequence and parent tag")
    delta_root = Path(delta_directory).resolve()
    operations = _normalize_operations(tag, deliveries, delta_root)
    if not operations:
        raise ArchiveV2Error("A delta release must contain at least one changed file")
    target, staging = _prepare_output(destination)
    stamp = validate_time(created_at) if created_at else utc_now()
    try:
        files: list[tuple[Path, str]] = []
        for operation in operations:
            for item in operation["files"]:
                if item["relpath"].lower().startswith(".biliyt/"):
                    raise ArchiveV2Error("Private collection manifests cannot enter public deltas")
                source = (
                    delta_root
                    / operation["platform"]
                    / operation["target_id"]
                    / Path(*PurePosixPath(item["relpath"]).parts)
                )
                files.append(
                    (
                        source,
                        f"{operation['platform']}/{operation['target_id']}/{item['relpath']}",
                    )
                )
        assets = _write_parts(
            _file_entries(files),
            staging,
            tag,
            "delta-part",
            preferred_part_bytes,
        )
        public_mapping = []
        for row in projection_updates or []:
            if row.get("status") != "current":
                continue
            public_mapping.append(
                {
                    "platform": row["platform"],
                    "target_id": row["target_id"],
                    "relpath": row["relpath"],
                    "public_sha256": row["public_sha256"],
                    "policy_version": row["policy_version"],
                }
            )
        manifest: dict[str, Any] = {
            "format": RELEASE_FORMAT,
            "schema_version": 1,
            "tag": tag,
            "release_type": "delta",
            "base_tag": base_tag,
            "parent_tag": parent_tag,
            "sequence": sequence,
            "created_at_utc": stamp,
            "distribution_kind": "public",
            "assets": assets,
            "operations": operations,
            "public_mapping": sorted(
                public_mapping,
                key=lambda item: (
                    item["platform"],
                    item["target_id"],
                    item["relpath"],
                ),
            ),
        }
        manifest_digest = _write_controls(staging, manifest)
        _commit_output(target, staging)
        return {
            "tag": tag,
            "release_type": "delta",
            "manifest_sha256": manifest_digest,
            "assets": len(assets),
            "files": sum(len(operation["files"]) for operation in operations),
            "raw_bytes": sum(asset["raw_bytes"] for asset in assets),
            "archive_bytes": sum(asset["archive_bytes"] for asset in assets),
        }
    except Exception:
        shutil.rmtree(staging, ignore_errors=True)
        raise


def _parse_checksums(path: Path) -> dict[str, str]:
    result: dict[str, str] = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        match = re.fullmatch(r"([0-9a-f]{64})  (.+)", line)
        if match is None:
            raise ArchiveV2Error(f"Invalid checksum line in {path}")
        digest, name = match.groups()
        if name in result or _safe_arcname(name) != name:
            raise ArchiveV2Error(f"Invalid checksum name in {path}: {name}")
        result[name] = digest
    return result


def verify_release(release: str | os.PathLike[str]) -> dict[str, Any]:
    """Validate new release controls before reading any payload."""

    root = Path(release).resolve()
    manifest_path = root / RELEASE_MANIFEST
    if not manifest_path.is_file():
        if (root / "MANIFEST.json").is_file():
            raise ArchiveV2Error(
                "Old archive release format is not supported by archive-v2 restore"
            )
        raise ArchiveV2Error(f"Missing archive-v2 release manifest: {manifest_path}")
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    if (
        manifest.get("format") != RELEASE_FORMAT
        or manifest.get("schema_version") != 1
    ):
        raise ArchiveV2Error("Unsupported archive-v2 release format")
    release_type = manifest.get("release_type")
    tag = manifest.get("tag")
    if release_type not in {"base", "delta"} or not isinstance(tag, str):
        raise ArchiveV2Error("Release type or tag is invalid")
    _validate_tag(tag, release_type)
    sequence = manifest.get("sequence")
    if not isinstance(sequence, int) or isinstance(sequence, bool):
        raise ArchiveV2Error("Release sequence must be an integer")
    if release_type == "base":
        if (
            sequence != 0
            or manifest.get("base_tag") != tag
            or manifest.get("parent_tag") != ""
        ):
            raise ArchiveV2Error("Base release ancestry is invalid")
    else:
        if (
            sequence < 1
            or not manifest.get("base_tag")
            or not manifest.get("parent_tag")
            or manifest.get("parent_tag") == tag
        ):
            raise ArchiveV2Error("Delta release ancestry is invalid")
    validate_time(manifest.get("created_at_utc", ""))
    assets = manifest.get("assets")
    if not isinstance(assets, list) or not assets:
        raise ArchiveV2Error("Release has no data assets")
    names: list[str] = []
    for asset in assets:
        name = asset.get("name")
        if (
            not isinstance(name, str)
            or _safe_arcname(name) != name
            or PurePosixPath(name).name != name
        ):
            raise ArchiveV2Error("Release asset name is unsafe")
        names.append(name)
    if len(names) != len(set(names)):
        raise ArchiveV2Error("Release contains duplicate asset names")
    checksum_names = set(names) | {RELEASE_MANIFEST}
    checksum_path = root / CHECKSUM_FILE
    if not checksum_path.is_file():
        raise ArchiveV2Error(f"Missing release checksums: {checksum_path}")
    checksums = _parse_checksums(checksum_path)
    if set(checksums) != checksum_names:
        raise ArchiveV2Error("Release checksum list does not match manifest controls")
    for name, expected in checksums.items():
        path = root / name
        if not path.is_file() or _digest_file(path) != expected:
            raise ArchiveV2Error(f"Release control or asset digest mismatch: {name}")
    manifest_digest = checksums[RELEASE_MANIFEST]

    member_names: list[str] = []
    logical_files: dict[str, list[dict[str, Any]]] = {}
    operations = manifest.get("operations", [])
    if not isinstance(operations, list):
        raise ArchiveV2Error("Release operations are invalid")
    for asset in assets:
        asset_path = root / asset["name"]
        if asset_path.stat().st_size != asset.get("archive_bytes"):
            raise ArchiveV2Error(
                f"Release asset size differs from manifest: {asset['name']}"
            )
        if asset_path.stat().st_size > MAX_ASSET_BYTES:
            raise ArchiveV2Error(
                f"Release asset exceeds 2 GiB: {asset['name']}"
            )
        asset_files = asset.get("files", [])
        if asset.get("raw_bytes") != sum(
            int(item.get("size", -1)) for item in asset_files
        ):
            raise ArchiveV2Error(
                f"Release part raw byte count is invalid: {asset['name']}"
            )
        for item in asset.get("files", []):
            member = _safe_arcname(item.get("member", ""))
            path = _safe_arcname(item.get("path", ""))
            member_names.append(member)
            logical_files.setdefault(path, []).append(item)
    if len(member_names) != len(set(member_names)):
        raise ArchiveV2Error("A tar member is duplicated across release parts")
    for path, pieces in logical_files.items():
        ordered = sorted(pieces, key=lambda item: int(item.get("offset", -1)))
        offset = 0
        file_size = int(ordered[0].get("file_size", -1))
        file_digest = ordered[0].get("file_sha256")
        for item in ordered:
            size = int(item.get("size", -1))
            if (
                int(item.get("offset", -1)) != offset
                or size < 0
                or int(item.get("file_size", -1)) != file_size
                or item.get("file_sha256") != file_digest
            ):
                raise ArchiveV2Error(
                    f"Release file segments are not contiguous: {path}"
                )
            offset += size
        if offset != file_size or not isinstance(file_digest, str):
            raise ArchiveV2Error(f"Release file assembly is incomplete: {path}")
    if release_type == "delta":
        expected = {
            f"{operation['platform']}/{operation['target_id']}/{file['relpath']}"
            for operation in operations
            for file in operation.get("files", [])
        }
        if set(logical_files) != expected or not expected:
            raise ArchiveV2Error(
                "Delta asset members do not match the declared operations"
            )
        delivery_keys = [operation.get("delivery_key") for operation in operations]
        sequences = [operation.get("sequence") for operation in operations]
        if len(delivery_keys) != len(set(delivery_keys)):
            raise ArchiveV2Error("Delta delivery keys are not unique")
        if len(sequences) != len(set(sequences)) or not all(
            isinstance(value, int) for value in sequences
        ):
            raise ArchiveV2Error("Delta delivery sequences are not unique integers")
    return {
        "root": root,
        "manifest": manifest,
        "manifest_sha256": manifest_digest,
    }


def _extract_release(
    verified: dict[str, Any], destination: Path
) -> list[str]:
    manifest = verified["manifest"]
    root = verified["root"]
    expected_members: dict[str, dict[str, Any]] = {}
    logical: dict[str, dict[str, Any]] = {}
    for asset in manifest["assets"]:
        for item in asset["files"]:
            member_name = _safe_arcname(item["member"])
            path = _safe_arcname(item["path"])
            expected_members[member_name] = item
            existing = logical.get(path)
            if existing is None:
                logical[path] = {
                    "file_size": int(item["file_size"]),
                    "file_sha256": item["file_sha256"],
                    "bytes": 0,
                }
            existing = logical[path]
            existing["bytes"] += int(item["size"])
    actual_members: set[str] = set()
    for asset in manifest["assets"]:
        asset_path = root / asset["name"]
        with tarfile.open(asset_path, "r:gz") as archive:
            for member in archive:
                member_name = _safe_arcname(member.name)
                if not member.isfile():
                    raise ArchiveV2Error(
                        f"Release parts may contain regular files only: {member.name}"
                    )
                if (
                    member_name not in expected_members
                    or member_name in actual_members
                ):
                    raise ArchiveV2Error(
                        f"Unexpected or repeated release member: {member.name}"
                    )
                expected = expected_members[member_name]
                if member.size != int(expected["size"]):
                    raise ArchiveV2Error(
                        f"Release segment size differs from manifest: {member_name}"
                    )
                stream = archive.extractfile(member)
                if stream is None:
                    raise ArchiveV2Error(
                        f"Cannot read release member: {member_name}"
                    )
                path = _safe_arcname(expected["path"])
                output = destination.joinpath(*PurePosixPath(path).parts)
                output.parent.mkdir(parents=True, exist_ok=True)
                digest = sha256()
                size = 0
                offset = int(expected["offset"])
                if offset == 0:
                    if output.exists():
                        raise ArchiveV2Error(
                            f"Release restarts a file without an offset: {path}"
                        )
                    target = output.open("xb")
                else:
                    if not output.is_file() or output.stat().st_size != offset:
                        raise ArchiveV2Error(
                            f"Release file segments are out of order: {path}"
                        )
                    target = output.open("r+b")
                    target.seek(offset)
                with stream, target:
                    while block := stream.read(1024 * 1024):
                        size += len(block)
                        if size > int(expected["size"]):
                            raise ArchiveV2Error(
                                f"Release segment exceeds declared size: {member_name}"
                            )
                        digest.update(block)
                        target.write(block)
                    target.flush()
                    os.fsync(target.fileno())
                if (
                    size != int(expected["size"])
                    or digest.hexdigest() != expected["sha256"]
                ):
                    raise ArchiveV2Error(
                        f"Release segment failed verification: {member_name}"
                    )
                actual_members.add(member_name)
    if actual_members != set(expected_members):
        missing = sorted(set(expected_members) - actual_members)
        raise ArchiveV2Error(
            f"Release is missing segments: {', '.join(missing[:5])}"
        )
    all_paths: list[str] = []
    for path, expected in sorted(logical.items()):
        output = destination.joinpath(*PurePosixPath(path).parts)
        if (
            not output.is_file()
            or output.stat().st_size != expected["file_size"]
            or _digest_file(output) != expected["file_sha256"]
        ):
            raise ArchiveV2Error(f"Assembled release file failed verification: {path}")
        all_paths.append(path)
    return all_paths


def _applied(store: ArchiveStore, tag: str) -> sqlite3.Row | None:
    with store.connection(read_only=True) as connection:
        return connection.execute(
            "SELECT * FROM applied_releases WHERE tag=?", (tag,)
        ).fetchone()


def _record_applied(
    store: ArchiveStore,
    manifest: dict[str, Any],
    manifest_digest: str,
    applied_at: str | None,
) -> None:
    stamp = validate_time(applied_at) if applied_at else utc_now()
    with store.connection() as connection:
        connection.execute(
            """
            INSERT INTO applied_releases(
                tag,release_type,base_tag,parent_tag,sequence,
                manifest_sha256,applied_at
            ) VALUES(?,?,?,?,?,?,?)
            """,
            (
                manifest["tag"],
                manifest["release_type"],
                manifest["base_tag"],
                manifest["parent_tag"],
                manifest["sequence"],
                manifest_digest,
                stamp,
            ),
        )
        connection.commit()


def record_base_release(
    store: ArchiveStore,
    release: str | os.PathLike[str],
) -> dict[str, Any]:
    """Record an already packed baseline as the publisher store's chain base."""

    verified = verify_release(release)
    manifest = verified["manifest"]
    if manifest["release_type"] != "base":
        raise ArchiveV2Error("Only a base release can initialize a publisher store")
    existing = _applied(store, manifest["tag"])
    if existing:
        if existing["manifest_sha256"] != verified["manifest_sha256"]:
            raise ArchiveV2Error("Applied base tag has a different manifest digest")
        return {"unchanged": True, "tag": manifest["tag"]}
    with store.connection(read_only=True) as connection:
        count = connection.execute(
            "SELECT count(*) FROM applied_releases"
        ).fetchone()[0]
    if count:
        raise ArchiveV2Error("Publisher store already has a different release base")
    _record_applied(store, manifest, verified["manifest_sha256"], None)
    return {"unchanged": False, "tag": manifest["tag"]}


def apply_release(
    store_root: str | os.PathLike[str],
    release: str | os.PathLike[str],
    *,
    applied_at: str | None = None,
) -> dict[str, Any]:
    """Restore a base into an empty path or apply one verified delta."""

    verified = verify_release(release)
    manifest = verified["manifest"]
    root = Path(store_root).resolve()
    tag = manifest["tag"]
    manifest_digest = verified["manifest_sha256"]

    if manifest["release_type"] == "base":
        if root.exists() and any(root.iterdir()):
            store = ArchiveStore(root)
            existing = _applied(store, tag)
            if existing:
                if existing["manifest_sha256"] != manifest_digest:
                    raise ArchiveV2Error(
                        "Applied base tag has a different manifest digest"
                    )
                store.upgrade_search()
                return {
                    "tag": tag,
                    "release_type": "base",
                    "unchanged": True,
                    "store": str(root),
                }
            raise ArchiveV2Error("Base release destination is not empty")
        root.parent.mkdir(parents=True, exist_ok=True)
        staging = Path(
            tempfile.mkdtemp(prefix=f".{root.name}.restore-", dir=root.parent)
        )
        try:
            _extract_release(verified, staging)
            verify_snapshot(staging)
            snapshot_manifest = staging / "ARCHIVE-V2.json"
            snapshot_manifest.unlink()
            store = ArchiveStore(staging)
            store.upgrade_search()
            _record_applied(store, manifest, manifest_digest, applied_at)
            if root.exists():
                root.rmdir()
            os.replace(staging, root)
        except Exception:
            shutil.rmtree(staging, ignore_errors=True)
            raise
        return {
            "tag": tag,
            "release_type": "base",
            "unchanged": False,
            "store": str(root),
        }

    if not root.is_dir():
        raise ArchiveV2Error("A delta release requires an existing archive store")
    store = ArchiveStore(root)
    existing = _applied(store, tag)
    if existing:
        if existing["manifest_sha256"] != manifest_digest:
            raise ArchiveV2Error("Applied delta tag has a different manifest digest")
        store.upgrade_search()
        return {
            "tag": tag,
            "release_type": "delta",
            "unchanged": True,
            "store": str(root),
        }
    parent = _applied(store, manifest["parent_tag"])
    if parent is None or parent["base_tag"] != manifest["base_tag"]:
        raise ArchiveV2Error("Delta parent or base has not been applied")
    if parent["sequence"] + 1 != manifest["sequence"]:
        raise ArchiveV2Error("Delta sequence does not immediately follow its parent")

    staging = Path(tempfile.mkdtemp(prefix="archive-v2-delta-apply-"))
    try:
        _extract_release(verified, staging)
        for operation in manifest["operations"]:
            tree = (
                staging
                / operation["platform"]
                / operation["target_id"]
            )
            if not tree.is_dir():
                raise ArchiveV2Error(
                    f"Delta operation tree is missing: {operation['target_id']}"
                )
            store.ingest_tree(
                tree,
                platform=operation["platform"],
                target_id=operation["target_id"],
                target_uid=operation.get("target_uid"),
                delivery_key=operation["delivery_key"],
                sequence=int(operation["sequence"]),
                observed_at=manifest["created_at_utc"],
                source_kind="archive-v2-release",
                label=tag,
                metadata={
                    "release_tag": tag,
                    "base_tag": manifest["base_tag"],
                    "parent_tag": manifest["parent_tag"],
                    "sequence": manifest["sequence"],
                },
            )
        _record_applied(store, manifest, manifest_digest, applied_at)
    finally:
        shutil.rmtree(staging, ignore_errors=True)
    return {
        "tag": tag,
        "release_type": "delta",
        "unchanged": False,
        "store": str(root),
    }


def restore_release_chain(
    destination: str | os.PathLike[str],
    releases: Iterable[str | os.PathLike[str]],
) -> ArchiveStore:
    root = Path(destination).resolve()
    applied = []
    for release in releases:
        applied.append(apply_release(root, release))
    if not applied:
        raise ArchiveV2Error("At least one release is required")
    if applied[0]["release_type"] != "base":
        raise ArchiveV2Error("A release chain must begin with a base")
    return ArchiveStore(root)


def _copy_projection_state(source: ArchiveStore, target: ArchiveStore) -> None:
    with source.connection(read_only=True) as source_connection:
        rows = list(source_connection.execute("SELECT * FROM projection_state"))
    with target.connection() as target_connection:
        target_connection.executemany(
            """
            INSERT INTO projection_state(
                platform,target_id,relpath,private_sha256,public_sha256,
                status,policy_version
            ) VALUES(?,?,?,?,?,?,?)
            ON CONFLICT(platform,target_id,relpath) DO UPDATE SET
                private_sha256=excluded.private_sha256,
                public_sha256=excluded.public_sha256,
                status=excluded.status,
                policy_version=excluded.policy_version
            """,
            (
                (
                    row["platform"],
                    row["target_id"],
                    row["relpath"],
                    row["private_sha256"],
                    row["public_sha256"],
                    row["status"],
                    row["policy_version"],
                )
                for row in rows
            ),
        )
        target_connection.commit()


def _copy_matching_projection_state(
    source: ArchiveStore, target: ArchiveStore
) -> None:
    public_files = {
        (row["platform"], row["target_id"], row["relpath"]): row["sha256"]
        for row in target.current_file_versions()
    }
    with source.connection(read_only=True) as source_connection:
        rows = [
            row
            for row in source_connection.execute(
                "SELECT * FROM projection_state"
            )
            if (
                row["status"] == "omitted"
                and (row["platform"], row["target_id"], row["relpath"])
                not in public_files
            )
            or (
                row["status"] == "current"
                and public_files.get(
                    (row["platform"], row["target_id"], row["relpath"])
                )
                == row["public_sha256"]
            )
        ]
    with target.connection() as target_connection:
        target_connection.executemany(
            """
            INSERT INTO projection_state(
                platform,target_id,relpath,private_sha256,public_sha256,
                status,policy_version
            ) VALUES(?,?,?,?,?,?,?)
            ON CONFLICT(platform,target_id,relpath) DO UPDATE SET
                private_sha256=excluded.private_sha256,
                public_sha256=excluded.public_sha256,
                status=excluded.status,
                policy_version=excluded.policy_version
            """,
            (
                (
                    row["platform"],
                    row["target_id"],
                    row["relpath"],
                    row["private_sha256"],
                    row["public_sha256"],
                    row["status"],
                    row["policy_version"],
                )
                for row in rows
            ),
        )
        target_connection.commit()


def _public_work_copy(store: ArchiveStore, root: Path) -> ArchiveStore:
    # The verified snapshot already has an independent SQLite backup. Reuse
    # it in place to avoid a second multi-gigabyte copy on the publisher.
    create_snapshot(store, root, kind="internal")
    verify_snapshot(root)
    (root / MANIFEST_NAME).unlink()
    return ArchiveStore(root)


def publish_public_delta(
    private_store: ArchiveStore,
    public_store: ArchiveStore,
    destination: str | os.PathLike[str],
    *,
    tag: str,
    base_tag: str,
    parent_tag: str,
    sequence: int,
    observed_at: str | None = None,
    created_at: str | None = None,
    preferred_part_bytes: int = PREFERRED_PART_BYTES,
) -> dict[str, Any]:
    """Project an update into a work copy, package it, then commit locally."""

    _validate_tag(tag, "delta")
    base = _applied(public_store, base_tag)
    parent = _applied(public_store, parent_tag)
    if base is None or parent is None:
        raise ArchiveV2Error(
            "Record the public base and every parent release before publishing"
        )
    if base["release_type"] != "base" or parent["base_tag"] != base_tag:
        raise ArchiveV2Error("Public release ancestry does not match the store")
    if parent["sequence"] + 1 != sequence:
        raise ArchiveV2Error("Public delta sequence does not follow its parent")
    destination_path = Path(destination).resolve()
    work_root = Path(tempfile.mkdtemp(prefix="archive-v2-public-work-"))
    delta_root = Path(tempfile.mkdtemp(prefix="archive-v2-public-delta-"))
    try:
        if destination_path.exists() and any(destination_path.iterdir()):
            existing_release = verify_release(destination_path)
            existing = existing_release["manifest"]
            if (
                existing["release_type"] != "delta"
                or existing["tag"] != tag
                or existing["base_tag"] != base_tag
                or existing["parent_tag"] != parent_tag
                or existing["sequence"] != sequence
            ):
                raise ArchiveV2Error(
                    "Existing release package does not match the requested chain"
                )
            applied = apply_release(public_store.root, destination_path)
            working = _public_work_copy(public_store, work_root)
            update = update_public_store(
                private_store,
                working,
                observed_at=observed_at,
            )
            _copy_matching_projection_state(working, public_store)
            return {
                "published": True,
                "recovered": True,
                "changed_count": sum(
                    len(operation["files"])
                    for operation in existing["operations"]
                ),
                "package": {
                    "tag": tag,
                    "manifest_sha256": existing_release["manifest_sha256"],
                },
                "apply": applied,
            }
        working = _public_work_copy(public_store, work_root)
        update = update_public_store(
            private_store,
            working,
            observed_at=observed_at,
            delta_directory=delta_root,
        )
        if update["changed_count"]:
            packed = pack_delta_release(
                delta_root,
                destination,
                tag=tag,
                base_tag=base_tag,
                parent_tag=parent_tag,
                sequence=sequence,
                deliveries=update["deliveries"],
                projection_updates=update["projection_updates"],
                created_at=created_at,
                preferred_part_bytes=preferred_part_bytes,
            )
            applied = apply_release(public_store.root, destination)
            _copy_projection_state(working, public_store)
            return {
                "published": True,
                "changed_count": update["changed_count"],
                "package": packed,
                "apply": applied,
            }
        _copy_projection_state(working, public_store)
        return {
            "published": False,
            "changed_count": 0,
            "package": None,
            "apply": None,
        }
    finally:
        shutil.rmtree(work_root, ignore_errors=True)
        shutil.rmtree(delta_root, ignore_errors=True)


def _digest_rows(rows: Iterable[Iterable[Any]]) -> tuple[int, str]:
    digest = sha256()
    count = 0
    for row in rows:
        count += 1
        digest.update(
            canonical_json(list(row)).encode("utf-8")
        )
        digest.update(b"\n")
    return count, digest.hexdigest()


def store_view(store: ArchiveStore) -> dict[str, dict[str, Any]]:
    """Compute comparable public content views without database row ids."""

    result: dict[str, dict[str, Any]] = {}
    current_files = (
        (
            row["platform"],
            row["target_id"],
            row["relpath"],
            row["role"],
            row["format"],
            row["language"],
            row["item_key"],
            row["status"],
            row["sha256"],
        )
        for row in store.current_file_versions()
    )
    result["files"] = dict(
        zip(("count", "sha256"), _digest_rows(current_files))
    )
    with store.connection(read_only=True) as connection:
        for table in (
            "targets",
            "deliveries",
            "blobs",
            "file_versions",
            "file_seen",
            "excluded_files",
            "records",
            "comments",
            "legacy_sources",
            "legacy_observations",
        ):
            if table == "comments":
                # Backfilling an installed catalogue can assign different local
                # row IDs from a clean restore. Compare every observation field
                # using the table's unique identity within its file version.
                cursor = connection.execute(
                    "SELECT * FROM comments ORDER BY file_version_id,carrier_kind,rtype,oid,rpid"
                )
                rows = (tuple(row)[1:] for row in cursor)
            else:
                cursor = connection.execute(f'SELECT * FROM "{table}" ORDER BY rowid')
                rows = (tuple(row) for row in cursor)
            result[f"history:{table}"] = dict(
                zip(
                    ("count", "sha256"),
                    _digest_rows(rows),
                )
            )
        cursor = connection.execute(
            """
            SELECT * FROM (
              SELECT r.platform,r.target_id,r.kind,r.item_key,r.title,r.body,
                     r.source_url,r.published_at,r.payload_json,r.method,
                     fv.relpath,fv.sha256,
                     ROW_NUMBER() OVER (
                       PARTITION BY r.platform,r.target_id,r.kind,r.item_key
                       ORDER BY max(d.sequence) DESC,max(d.observed_at) DESC,r.id DESC
                     ) AS rank
              FROM records r
              JOIN file_versions fv ON fv.id=r.file_version_id
              JOIN file_seen fs ON fs.file_version_id=fv.id
              JOIN deliveries d ON d.id=fs.delivery_id
              GROUP BY r.id
            )
            WHERE rank=1
            ORDER BY platform,target_id,kind,item_key
            """
        )
        result["records"] = dict(
            zip(
                ("count", "sha256"),
                _digest_rows(
                    tuple(row)[:-1] for row in cursor
                ),
            )
        )
        cursor = connection.execute(
            """
            SELECT * FROM (
              SELECT c.platform,c.target_id,c.carrier_kind,c.rtype,c.oid,c.rpid,
                     c.root_rpid,c.parent_rpid,c.author_mid,c.author_name,
                     c.is_up,c.labels_json,c.body,c.like_count,c.ctime,
                     c.payload_json,c.inferred_json,fv.relpath,fv.sha256,
                     ROW_NUMBER() OVER (
                       PARTITION BY c.platform,c.target_id,c.carrier_kind,
                                    c.rtype,c.oid,c.rpid
                       ORDER BY max(d.sequence) DESC,max(d.observed_at) DESC,c.id DESC
                     ) AS rank
              FROM comments c
              JOIN file_versions fv ON fv.id=c.file_version_id
              JOIN file_seen fs ON fs.file_version_id=fv.id
              JOIN deliveries d ON d.id=fs.delivery_id
              GROUP BY c.id
            )
            WHERE rank=1
            ORDER BY platform,target_id,carrier_kind,rtype,oid,rpid
            """
        )
        result["comments"] = dict(
            zip(
                ("count", "sha256"),
                _digest_rows(tuple(row)[:-1] for row in cursor),
            )
        )
        from .contract import contract_current
        if contract_current(connection):
            samples = connection.execute("""
                SELECT platform,target_id,sample_key,snapshot_id,fetched_at,
                       follower,following,archive_views,likes
                FROM profile_samples ORDER BY platform,target_id,sample_key
            """)
            result["profile_samples"] = dict(
                zip(("count", "sha256"), _digest_rows(tuple(row) for row in samples))
            )
            cursor = connection.execute("""
                SELECT platform,target_id,item_key,is_pinned,has_up_reply
                FROM current_comment_flags ORDER BY platform,target_id,item_key
            """)
            result["comment_flags"] = dict(
                zip(("count", "sha256"), _digest_rows(tuple(row) for row in cursor))
            )
        cursor = connection.execute(
            """
            SELECT target_id,kind,item_key,title,body,source_url,published_at,
                   local_path
            FROM search_fts
            ORDER BY target_id,kind,item_key,local_path
            """
        )
        result["search"] = dict(
            zip(("count", "sha256"), _digest_rows(tuple(row) for row in cursor))
        )
        cursor = connection.execute(
            """
            SELECT platform,target_id,kind,item_key,title,body,source_url,
                   published_at,payload_json
            FROM legacy_observations
            ORDER BY platform,target_id,kind,item_key,source_url,published_at,
                     payload_json
            """
        )
        result["legacy"] = dict(
            zip(("count", "sha256"), _digest_rows(tuple(row) for row in cursor))
        )
    return result


def compare_stores(left: ArchiveStore, right: ArchiveStore) -> dict[str, Any]:
    left_view = store_view(left)
    right_view = store_view(right)
    differences = [
        name for name in left_view if left_view[name] != right_view.get(name)
    ]
    return {
        "equal": not differences,
        "differences": differences,
        "left": left_view,
        "right": right_view,
    }


PUBLIC_LEAK_PATTERNS = (
    ("cookie-session", re.compile(rb"(?i)sessdata=")),
    ("cookie-auth", re.compile(rb"(?i)bili_jct=")),
    (
        "authorization",
        re.compile(rb"(?i)authorization[\"'\s:=]+bearer"),
    ),
    (
        "repository-token",
        re.compile(
            rb"(?i)(?:gh[pousr]_[a-z0-9_]{12,}|github_pat_[a-z0-9_]{12,})"
        ),
    ),
    (
        "private-password-path",
        re.compile(rb"(?i)(?<![a-z0-9])[a-z]:[\\/](?:users|bili_yt_dl)"),
    ),
    ("private-unix-path", re.compile(rb"(?i)/(?:opt/biliyt|home|root)/")),
    ("private-host", re.compile(rb"(?i)modal\.run|localhost(?![\w-])")),
)


def _scan_bytes(path: Path, relative: str) -> list[dict[str, Any]]:
    findings: list[dict[str, Any]] = []
    seen: set[str] = set()
    overlap = 256
    with path.open("rb") as stream:
        previous = b""
        offset = 0
        while block := stream.read(1024 * 1024):
            combined = previous + block
            base_offset = offset - len(previous)
            for name, pattern in PUBLIC_LEAK_PATTERNS:
                if name in seen:
                    continue
                match = pattern.search(combined)
                if match is not None:
                    seen.add(name)
                    findings.append(
                        {
                            "path": relative,
                            "pattern": name,
                            "offset": base_offset + match.start(),
                        }
                    )
            previous = combined[-overlap:]
            offset += len(block)
    return findings


def scan_public_store(store: ArchiveStore) -> dict[str, Any]:
    """Scan every packaged object and the catalogue for known private markers."""

    findings: list[dict[str, Any]] = []
    files = 0
    total_bytes = 0
    for path in sorted(store.root.rglob("*")):
        if not path.is_file() or path.name in {
            ".write.lock",
            "catalog.sqlite-journal",
            "catalog.sqlite-wal",
            "catalog.sqlite-shm",
        }:
            continue
        if path.parent == store.root or "objects" in path.relative_to(store.root).parts:
            files += 1
            total_bytes += path.stat().st_size
            findings.extend(
                _scan_bytes(
                    path,
                    path.relative_to(store.root).as_posix(),
                )
            )
    return {
        "files_scanned": files,
        "bytes_scanned": total_bytes,
        "findings": findings,
    }
