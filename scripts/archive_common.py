"""Shared release contracts, constants, hashing, and deterministic tar packaging."""
from __future__ import annotations

import gzip
import hashlib
import json
import os
import re
import subprocess
import sys
import tarfile
import tempfile
import time
from pathlib import Path, PurePosixPath

ALLOWED_GROUPS: tuple[str, ...] = ("bili_23191782", "yt_wujixuanshi")
GROUPS = frozenset(ALLOWED_GROUPS)
IMAGE_EXTENSIONS = frozenset({".png", ".jpg", ".jpeg", ".gif", ".webp"})
PRIVATE_KEYS = frozenset({
    "cookie", "cookies", "sessdata", "bili_jct", "authorization", "password",
    "passwd", "token", "access_token", "refresh_token", "api_key", "apikey",
    "secret", "username", "user_name", "server_url", "asr_server_url",
    "endpoint", "proxy", "video_path", "audio_path", "local_path",
    "download_path", "output_dir", "config_json", "params_json",
})

DIGEST = re.compile(r"^[0-9a-fA-F]{64}$")
TAG = re.compile(
    r"^(asr|archive|polished)-(?:((?:base|delta))-\d{4}\.\d{2}\.\d{2}-\d{4}\.\d{2}\.\d{2}|v\d{4}\.\d{2}\.\d{2})(?:-r[1-9]\d*)?$"
)


def atomic_write_json(path, value) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(prefix=path.name + ".", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            json.dump(value, handle, ensure_ascii=False, indent=2)
            handle.write("\n")
        os.replace(name, path)
    finally:
        if os.path.exists(name):
            os.unlink(name)


def sha256_file(path) -> str:
    digest = hashlib.sha256()
    with Path(path).open("rb") as handle:
        for block in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def format_size(num_bytes: int) -> str:
    units = ("B", "KiB", "MiB", "GiB")
    val = float(num_bytes)
    for unit in units:
        if val < 1024.0 or unit == units[-1]:
            return f"{val:.2f} {unit}" if unit != "B" else f"{int(val)} B"
        val /= 1024.0
    return f"{num_bytes} B"


def split_entries_by_raw_size(entries: list[tuple[Path, str]], max_part_raw_bytes: int) -> list[list[tuple[Path, str]]]:
    if not entries:
        return []
    if max_part_raw_bytes <= 0:
        return [entries]
    parts: list[list[tuple[Path, str]]] = []
    current: list[tuple[Path, str]] = []
    current_bytes = 0
    for src, arc in entries:
        sz = src.stat().st_size
        if current and current_bytes + sz > max_part_raw_bytes:
            parts.append(current)
            current = []
            current_bytes = 0
        current.append((src, arc))
        current_bytes += sz
    if current:
        parts.append(current)
    return parts


def run_cmd_with_retry(cmd: list[str], retries: int = 4, label: str = "", cwd: Path | None = None) -> None:
    last_err: Exception | None = None
    for attempt in range(1, retries + 1):
        try:
            subprocess.run(cmd, cwd=str(cwd) if cwd else None, check=True)
            return
        except subprocess.CalledProcessError as exc:
            last_err = exc
            if attempt < retries:
                wait = 3 * attempt
                print(
                    f"  [WARN] {label or cmd[0]} failed (attempt {attempt}/{retries}), retrying in {wait}s...",
                    file=sys.stderr,
                )
                time.sleep(wait)
    assert last_err is not None
    raise last_err


def _name(value) -> bool:
    return (
        isinstance(value, str)
        and bool(value)
        and not any(c in value for c in "/\\:")
        and not any(ord(c) < 32 or ord(c) == 127 for c in value)
        and value not in (".", "..")
        and not value.endswith((" ", "."))
    )


def validate_manifest(manifest: dict) -> dict:
    if not isinstance(manifest, dict):
        raise ValueError("Manifest must be an object")
    version = manifest.get("schema_version", 1)
    if type(version) is not int or version not in (1, 2):
        raise ValueError(f"Unsupported manifest schema_version: {version}")
    if not _name(manifest.get("tag")) or not TAG.fullmatch(manifest["tag"]):
        raise ValueError("Invalid manifest tag")
    tag_kind = TAG.fullmatch(manifest["tag"]).group(2) or "base"
    if manifest.get("release_type", "base") != tag_kind:
        raise ValueError("Manifest tag/release_type mismatch")
    modules = manifest.get("modules", [manifest["tag"].split("-")[0]])
    if not isinstance(modules, list) or not modules or any(m not in ("asr", "archive", "polished") for m in modules):
        raise ValueError("Invalid manifest modules")
    if len(set(modules)) != len(modules) or not manifest["tag"].startswith(tuple(m + "-" for m in modules)):
        raise ValueError("Manifest tag/module mismatch")
    if version == 2:
        if manifest.get("db_schema_version") not in (1, 2):
            raise ValueError("Unsupported db_schema_version (expected 1 or 2)")
        changes = manifest.get("changes", {})
        if not isinstance(changes, dict) or not _name(changes.get("name")) or not DIGEST.fullmatch(str(changes.get("sha256", ""))):
            raise ValueError("v2 requires changes name and sha256")
        if manifest.get("release_type") == "delta":
            if not all(_name(manifest.get(k)) for k in ("base_tag", "parent_tag")):
                raise ValueError("v2 delta requires base_tag and parent_tag")
            if type(manifest.get("sequence")) is not int or manifest["sequence"] < 1:
                raise ValueError("v2 delta requires positive sequence")
    assets = manifest.get("assets")
    if not isinstance(assets, list):
        raise ValueError("Manifest assets must be a list")
    seen = set()
    kinds = {
        "asr": {"text+srt", "word-json", "sqlite-db"},
        "archive": {
            "markdown", "markdown+profile", "images", "meta-json",
            "platform-srt", "comments-json", "meta-json+platform-srt", "raw", "sqlite-db",
        },
        "polished": {"markdown", "sqlite-db"},
    }
    for asset in assets:
        if not isinstance(asset, dict) or not _name(asset.get("name")) or asset["name"] in seen:
            raise ValueError("Invalid or duplicate asset name")
        seen.add(asset["name"])
        if asset.get("module") not in modules or asset.get("group") not in GROUPS | {"_meta"}:
            raise ValueError("Invalid asset module/group")
        if asset.get("tier") not in ("light", "images", "raw", "full") or asset.get("kind") not in kinds[asset["module"]]:
            raise ValueError("Invalid asset tier/kind")
        if asset["kind"] == "sqlite-db" and asset["group"] != "_meta":
            raise ValueError("DB asset must use _meta group")
        if not DIGEST.fullmatch(str(asset.get("sha256", ""))):
            raise ValueError("Invalid asset sha256")
        for key in ("files", "archive_bytes", "raw_bytes"):
            if type(asset.get(key)) is not int or asset[key] < 0:
                raise ValueError(f"Invalid asset {key}")
        if asset["archive_bytes"] >= 2 * 1024**3:
            raise ValueError("Asset exceeds GitHub 2 GiB cap")
    for total, field in (("total_archive_bytes", "archive_bytes"), ("total_raw_bytes", "raw_bytes")):
        if total in manifest and manifest[total] != sum(a[field] for a in assets):
            raise ValueError(f"Manifest {total} does not match assets")
    return manifest


def load_release_index(path_or_dict) -> dict:
    index = path_or_dict if isinstance(path_or_dict, dict) else json.loads(Path(path_or_dict).read_text(encoding="utf-8"))
    if not isinstance(index, dict) or index.get("schema_version") != 1 or not isinstance(index.get("streams"), dict):
        raise ValueError("Unsupported release index schema")
    tags = set()
    for module, stream in index["streams"].items():
        if module not in ("asr", "archive", "polished") or not isinstance(stream, dict):
            raise ValueError("Unknown or invalid release stream")
        base = stream.get("base")
        deltas = stream.get("deltas", [])
        if not isinstance(base, dict) or not isinstance(deltas, list):
            raise ValueError("Index requires base object and delta list")
        previous = base.get("tag")
        for sequence, entry in enumerate([base] + deltas):
            if not isinstance(entry, dict):
                raise ValueError("Invalid index entry")
            tag = entry.get("tag")
            match = TAG.fullmatch(tag) if isinstance(tag, str) else None
            if not match or match.group(1) != module or tag in tags:
                raise ValueError("Invalid or duplicate index tag")
            if (match.group(2) == "delta") != bool(sequence):
                raise ValueError("Index base/delta tag mismatch")
            tags.add(tag)
            if not DIGEST.fullmatch(str(entry.get("manifest_sha256", ""))):
                raise ValueError("Index requires manifest_sha256")
            if sequence:
                if (
                    type(entry.get("sequence")) is not int
                    or entry["sequence"] != sequence
                    or entry.get("base_tag") != base["tag"]
                    or entry.get("parent_tag") != previous
                ):
                    raise ValueError(f"Broken dependency chain at {tag}")
                previous = tag
    return index


def _initial_index(root: Path) -> dict:
    stats_path = root / "catalog/stats.json"
    stats = json.loads(stats_path.read_text(encoding="utf-8")) if stats_path.exists() else {}
    index = {"schema_version": 1, "streams": {}}
    for module, tag in stats.get("latest_tags", {}).items():
        entries = []
        previous = tag
        for sequence, current in enumerate([tag] + stats.get("delta_tags", {}).get(module, [])):
            path = root / "manifests" / current / "MANIFEST.json"
            manifest = validate_manifest(json.loads(path.read_text(encoding="utf-8")))
            entry = {"tag": current, "manifest_sha256": sha256_file(path)}
            if sequence:
                if manifest.get("base_tag") != tag:
                    raise ValueError(f"Base mismatch in {current}")
                entry.update(base_tag=tag, parent_tag=previous, sequence=sequence)
            entries.append(entry)
            previous = current
        index["streams"][module] = {"base": entries[0], "deltas": entries[1:]}
    return load_release_index(index)


def update_release_index(repo_root, manifest: dict, manifest_path) -> dict:
    root = Path(repo_root)
    validate_manifest(manifest)
    path = root / "catalog/releases.json"
    index = load_release_index(path) if path.exists() else _initial_index(root)
    module = manifest.get("modules", [manifest["tag"].split("-")[0]])[0]
    entry = {"tag": manifest["tag"], "manifest_sha256": sha256_file(manifest_path)}
    if manifest.get("release_type", "base") == "base":
        current = index["streams"].get(module, {}).get("base")
        if current and current["tag"] == entry["tag"]:
            if current != entry:
                raise ValueError("Published index entry is immutable")
        else:
            index["streams"][module] = {"base": entry, "deltas": []}
    else:
        stream = index["streams"][module]
        existing = next((e for e in stream["deltas"] if e["tag"] == manifest["tag"]), None)
        sequence = len(stream["deltas"]) + 1
        parent = stream["deltas"][-1]["tag"] if stream["deltas"] else stream["base"]["tag"]
        if existing:
            sequence, parent = existing["sequence"], existing["parent_tag"]
        entry.update(
            base_tag=manifest["base_tag"],
            parent_tag=manifest.get("parent_tag", parent),
            sequence=manifest.get("sequence", sequence),
        )
        if existing:
            if entry != existing:
                raise ValueError("Published index entry is immutable")
        else:
            stream["deltas"].append(entry)
    load_release_index(index)
    atomic_write_json(path, index)
    return index


def build_tar_gz(archive_path, entries, compresslevel: int = 6) -> tuple[int, int]:
    """Write deterministic portable PAX tar+gzip from (file_path, arcname) entries."""
    prepared = []
    names = set()
    for source, name in entries:
        source = Path(source)
        if (
            not isinstance(name, str)
            or not name
            or "\\" in name
            or ":" in name
            or any(ord(c) < 32 for c in name)
            or PurePosixPath(name).is_absolute()
            or any(part in ("", ".", "..") for part in name.split("/"))
        ):
            raise ValueError(f"Unsafe archive name: {name!r}")
        if name in names:
            raise ValueError(f"Duplicate archive name: {name}")
        if source.is_symlink() or not source.is_file():
            raise ValueError(f"Archive source is not a regular file: {source.name}")
        names.add(name)
        prepared.append((source, name))
    archive_path = Path(archive_path)
    archive_path.parent.mkdir(parents=True, exist_ok=True)
    count = raw = 0
    with archive_path.open("wb") as output:
        with gzip.GzipFile(filename="", fileobj=output, mode="wb", compresslevel=compresslevel, mtime=0) as compressed:
            with tarfile.open(fileobj=compressed, mode="w", format=tarfile.PAX_FORMAT) as archive:
                for source, name in sorted(prepared, key=lambda item: item[1]):
                    with source.open("rb") as handle:
                        info = tarfile.TarInfo(name)
                        info.size = os.fstat(handle.fileno()).st_size
                        info.uid = info.gid = info.mtime = 0
                        info.uname = info.gname = ""
                        info.mode = 0o644
                        archive.addfile(info, handle)
                    count += 1
                    raw += info.size
    return count, raw
