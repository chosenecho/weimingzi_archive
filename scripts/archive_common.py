"""Shared release contracts, constants, hashing, and deterministic tar packaging."""
from __future__ import annotations

import gzip
import hashlib
import json
import os
import re
import stat
import subprocess
import sys
import tarfile
import tempfile
import time
from collections import defaultdict
from contextlib import contextmanager
from functools import wraps
from inspect import signature
from pathlib import Path, PurePosixPath

KNOWN_MODULES = ("asr", "archive", "polished")
ALLOWED_GROUPS: tuple[str, ...] = ("bili_23191782", "yt_wujixuanshi")
GROUPS = frozenset(ALLOWED_GROUPS)
GROUP_PLATFORMS: dict[str, str] = {
    "bili_23191782": "bilibili",
    "yt_wujixuanshi": "youtube",
}

EXCLUDED_EXTENSIONS: frozenset[str] = frozenset(
    {
        ".mp4",
        ".mkv",
        ".webm",
        ".flv",
        ".mov",
        ".avi",
        ".m4a",
        ".mp3",
        ".wav",
        ".flac",
        ".ogg",
        ".part",
        ".ytdl",
        ".tmp",
    }
)
DATE_PREFIX_RE = re.compile(r"^(\d{4}-\d{2}-\d{2})\s*-\s*")
DEFAULT_MAX_PART_RAW_MB = 450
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


BILI_PART_RE = re.compile(r"^(BV[0-9A-Za-z]+)_p(\d+)$")


def make_source_url(group: str, video_id: str) -> str:
    if group == "bili_23191782":
        m = BILI_PART_RE.match(video_id)
        if m:
            return f"https://www.bilibili.com/video/{m.group(1)}?p={m.group(2)}"
        return f"https://www.bilibili.com/video/{video_id}"
    if group == "yt_wujixuanshi":
        return f"https://www.youtube.com/watch?v={video_id}"
    return ""


_RECEIPT = ".weimingzi-stage"


def _stage_inventory(root, tag):
    """Bind cleanup to this directory and the files present at package completion."""
    digest = hashlib.sha256(repr((str(root), tag, root.stat().st_ino)).encode())
    paths, pending = [], [root]
    while pending:
        with os.scandir(pending.pop()) as children:
            for child in sorted(children, key=lambda e: e.name):
                path = Path(child.path)
                if path == root / _RECEIPT:
                    continue
                info = child.stat(follow_symlinks=False)
                if child.is_symlink() or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
                    raise ValueError("Linked path in staging directory")
                if stat.S_ISDIR(info.st_mode):
                    pending.append(path)
                    content = None
                elif stat.S_ISREG(info.st_mode):
                    content = sha256_file(path)
                else:
                    raise ValueError("Unexpected staging entry")
                digest.update(repr((child.path, content)).encode())
                paths.append(path)
    return digest.hexdigest(), paths


def _check_stage_parents(root):
    for parent in root.parents:
        if (parent / _RECEIPT).exists():
            raise FileExistsError(f"Nested staging directory inside {parent}")


def staged_package(package):
    """Reserve an empty directory exclusively. Retain unfinished work for inspection."""
    params = signature(package)

    @wraps(package)
    def build(*args, **kwargs):
        bound = params.bind(*args, **kwargs)
        root = Path(bound.arguments["out_dir"])
        if root.is_symlink() or (root.is_dir() and any(root.iterdir())):
            raise FileExistsError(f"Use an empty staging directory: {root}")
        root = root.resolve()
        _check_stage_parents(root)
        root.mkdir(parents=True, exist_ok=True)
        # An ancestor may have been reserved while creating the directory.
        _check_stage_parents(root)
        receipt = root / _RECEIPT
        receipt.touch(exist_ok=False)
        if any(p != receipt for p in root.iterdir()):
            raise FileExistsError(f"Staging directory changed: {root}")
        bound.arguments["out_dir"] = root
        result = package(*bound.args, **bound.kwargs)
        digest, _ = _stage_inventory(root, bound.arguments["tag"])
        receipt.write_text(digest, encoding="ascii")
        return result

    return build


def clean_stage(root, tag):
    receipt = root / _RECEIPT
    try:
        if root.resolve() == root and receipt.is_file() and not receipt.is_symlink():
            digest, paths = _stage_inventory(root, tag)
            if receipt.read_bytes() == digest.encode():
                for path in reversed(paths):
                    if path.is_dir():
                        path.rmdir()
                    else:
                        path.unlink()
                receipt.unlink()
                root.rmdir()
                return
    except (OSError, ValueError) as error:
        print(f"Staging cleanup stopped: {error}", file=sys.stderr)
    print(f"Retained unmanaged or modified staging directory: {root}", file=sys.stderr)


@contextmanager
def exclusive_lock(path, operation):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+b") as lock:
        try:
            if os.name == "nt":
                import msvcrt
                lock.seek(0)
                msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            raise RuntimeError(f"Another {operation} is running or cannot acquire lock at {path.parent}") from exc
        # Close releases the OS lock even after exceptions. Keep the inode for contenders.
        yield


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


def file_fingerprint(path) -> tuple[str, int]:
    """Count exactly the bytes passed to SHA-256, even when the source is replaced."""
    with open(path, "rb") as handle:
        return stream_fingerprint(handle)


def stream_fingerprint(handle):
    digest = hashlib.sha256()
    size = 0
    for block in iter(lambda: handle.read(64 * 1024), b""):
        digest.update(block)
        size += len(block)
    return digest.hexdigest(), size


def sha256_file(path) -> str:
    return file_fingerprint(path)[0]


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


def parse_checksums(sums_path: Path, *, raw=None) -> dict[str, str]:
    result = {}
    text = sums_path.read_text(encoding="utf-8") if raw is None else raw.decode("utf-8")
    for line in text.splitlines():
        if line.strip():
            digest, name = line.strip().split(None, 1)
            name = name.lstrip("*")
            if result.setdefault(name, digest.lower()) != digest.lower():
                raise ValueError(f"Conflicting checksums for {name}")
    return result


def checked_schema(db, groups=ALLOWED_GROUPS):
    """Verify exact creator IDs independently of the source column collations."""
    schema = {}
    placeholders = ",".join("?" for _ in groups)
    for (name,) in db.execute("SELECT name FROM main.sqlite_master WHERE type='table' AND name NOT GLOB 'sqlite_*'"):
        table = name.replace('"', '""')
        # Match SELECT * exactly, including generated columns omitted by table_info.
        columns = schema[name] = [c[0] for c in db.execute(f'SELECT * FROM main."{table}" LIMIT 0').description]
        for key in {"source_group", "target_id"}.intersection(c.lower() for c in columns):
            nullable = name == "pipeline_runs" and key == "source_group"
            missing = "" if nullable else f"{key} IS NULL OR "
            query = f'SELECT 1 FROM main."{table}" WHERE {missing}{key} COLLATE BINARY NOT IN ({placeholders}) LIMIT 1'
            if db.execute(query, tuple(groups)).fetchone():
                raise ValueError(f"Unexpected creator in database table: {name}")
    return schema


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
    if not isinstance(modules, list) or not modules or any(m not in KNOWN_MODULES for m in modules):
        raise ValueError("Invalid manifest modules")
    if len(set(modules)) != len(modules) or not manifest["tag"].startswith(tuple(m + "-" for m in modules)):
        raise ValueError("Manifest tag/module mismatch")
    groups = manifest.get("groups", [])
    if not isinstance(groups, (list, tuple)) or any(g not in ALLOWED_GROUPS for g in groups):
        raise ValueError("Invalid manifest creator groups")
    seen = {Path("MANIFEST.json"), Path("SHA256SUMS.txt")}

    def check_file(item):
        if not isinstance(item, dict) or not _name(item.get("name")) or Path(item["name"]) in seen:
            raise ValueError("Invalid or duplicate asset name")
        seen.add(Path(item["name"]))
        digest = item.get("sha256")
        if not isinstance(digest, str) or not DIGEST.fullmatch(digest):
            raise ValueError("Invalid asset sha256")

    if version == 2 or manifest.get("changes"):
        check_file(manifest.get("changes"))
    if version == 2:
        if manifest.get("db_schema_version") not in ((1, 2, 3) if modules == ["archive"] and tag_kind == "delta" else (1, 2)):
            raise ValueError("Unsupported db_schema_version")
        if tag_kind == "delta":
            if not all(_name(manifest.get(k)) for k in ("base_tag", "parent_tag")):
                raise ValueError("v2 delta requires base_tag and parent_tag")
            if type(manifest.get("sequence")) is not int or manifest["sequence"] < 1:
                raise ValueError("v2 delta requires positive sequence")
    assets = manifest.get("assets")
    if not isinstance(assets, list):
        raise ValueError("Manifest assets must be a list")
    kinds = {
        "asr": {"text+srt", "word-json", "sqlite-db"},
        "archive": {
            "markdown", "markdown+profile", "images", "meta-json",
            "platform-srt", "comments-json", "meta-json+platform-srt", "raw", "sqlite-db",
        },
        "polished": {"markdown", "sqlite-db"},
    }
    for asset in assets:
        check_file(asset)
        if asset.get("module") not in modules or asset.get("group") not in GROUPS | {"_meta"}:
            raise ValueError("Invalid asset module/group")
        if asset.get("tier") not in ("light", "images", "raw", "full") or asset.get("kind") not in kinds[asset["module"]]:
            raise ValueError("Invalid asset tier/kind")
        if asset["kind"] == "sqlite-db" and asset["group"] != "_meta":
            raise ValueError("DB asset must use _meta group")
        for key in ("files", "archive_bytes", "raw_bytes"):
            if type(asset.get(key)) is not int or asset[key] < 0:
                raise ValueError(f"Invalid asset {key}")
        if asset["archive_bytes"] >= 2 * 1024**3:
            raise ValueError("Asset exceeds GitHub 2 GiB cap")
    for total, field in (("total_archive_bytes", "archive_bytes"), ("total_raw_bytes", "raw_bytes")):
        if total in manifest and manifest[total] != sum(a[field] for a in assets):
            raise ValueError(f"Manifest {total} does not match assets")
    return manifest


def jsonl_records(raw: bytes):
    """Unicode line and paragraph separators are valid inside JSON strings."""
    return (json.loads(line.decode("utf-8")) for line in raw.splitlines() if line.strip())


def load_release_index(path_or_dict) -> dict:
    index = path_or_dict if isinstance(path_or_dict, dict) else json.loads(Path(path_or_dict).read_text(encoding="utf-8"))
    if not isinstance(index, dict) or index.get("schema_version") != 1 or not isinstance(index.get("streams"), dict):
        raise ValueError("Unsupported release index schema")
    for module, stream in index["streams"].items():
        if module not in KNOWN_MODULES or not isinstance(stream, dict):
            raise ValueError("Unknown or invalid release stream")
        base = stream.get("base")
        deltas = stream.get("deltas", [])
        if not isinstance(base, dict) or not isinstance(deltas, list):
            raise ValueError("Index requires base object and delta list")
        validate_release_chain(module, [base, *deltas])
    return index


def validate_release_chain(module, chain):
    """Both the repository index and a restore prefix must describe one ordered chain."""
    tags = set()
    for position, entry in enumerate(chain):
        if not isinstance(entry, dict):
            raise ValueError("Invalid index entry")
        tag = entry.get("tag")
        match = TAG.fullmatch(tag) if isinstance(tag, str) else None
        if not match or match.group(1) != module or tag in tags:
            raise ValueError("Invalid or duplicate index tag")
        if (match.group(2) == "delta") != bool(position):
            raise ValueError("Index base/delta tag mismatch")
        tags.add(tag)
        if not DIGEST.fullmatch(str(entry.get("manifest_sha256", ""))):
            raise ValueError("Index requires manifest_sha256")
        sequence = entry.get("sequence", 0)
        if (type(sequence) is not int or sequence != position
                or position and (entry.get("base_tag") != chain[0]["tag"]
                                 or entry.get("parent_tag") != chain[position - 1]["tag"])):
            raise ValueError(f"Broken dependency chain at {tag}")


def _index_entry(raw, tag, predecessors, expected=None):
    """Bind the pin and declared dependencies to the same bytes, filling only v1 omissions."""
    manifest = validate_manifest(json.loads(raw.decode("utf-8")))
    if tag != manifest["tag"] or (expected is not None and manifest != expected):
        raise ValueError("Manifest does not match release")
    entry = dict(tag=manifest["tag"], manifest_sha256=hashlib.sha256(raw).hexdigest())
    if predecessors:
        entry.update(base_tag=manifest.get("base_tag"), parent_tag=manifest.get("parent_tag", predecessors[-1]["tag"]),
                     sequence=manifest.get("sequence", len(predecessors)))
    return entry


def _initial_index(root: Path) -> dict:
    stats_path = root / "catalog/stats.json"
    stats = json.loads(stats_path.read_text(encoding="utf-8")) if stats_path.exists() else {}
    index = {"schema_version": 1, "streams": {}}
    for module, tag in stats.get("latest_tags", {}).items():
        entries = []
        for current in [tag] + stats.get("delta_tags", {}).get(module, []):
            if not isinstance(current, str) or not TAG.fullmatch(current):
                raise ValueError("Invalid historical release tag")
            raw = (root / "manifests" / current / "MANIFEST.json").read_bytes()
            entries.append(_index_entry(raw, current, entries))
        index["streams"][module] = dict(base=entries[0], deltas=entries[1:])
    return load_release_index(index)


def updated_release_index(repo_root, manifest: dict, manifest_path, *, index=None, payload=None) -> dict:
    validate_manifest(manifest)
    if index is None:
        path = Path(repo_root) / "catalog/releases.json"
        index = load_release_index(path) if path.exists() else _initial_index(Path(repo_root))
    raw = Path(manifest_path).read_bytes() if payload is None else payload
    tag = manifest["tag"]
    module = manifest.get("modules", [tag.split("-")[0]])[0]
    stream = index["streams"].get(module)
    chain = [stream["base"], *stream.get("deltas", [])] if stream else []
    position = next((n for n, e in enumerate(chain) if e["tag"] == tag), len(chain))
    delta = manifest.get("release_type") == "delta"
    entry = _index_entry(raw, tag, chain[:position] if delta else [], manifest)
    if position < len(chain):
        if chain[position] != entry:
            raise ValueError("Published index entry is immutable")
    elif delta and stream:
        stream.setdefault("deltas", []).append(entry)
    elif delta:
        raise ValueError("Delta requires an indexed base")
    else:
        index["streams"][module] = dict(base=entry, deltas=[])
    return load_release_index(index)


def update_release_index(repo_root, manifest: dict, manifest_path) -> dict:
    index = updated_release_index(repo_root, manifest, manifest_path)
    atomic_write_json(Path(repo_root) / "catalog/releases.json", index)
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
        for item in (source, PurePosixPath(name)):
            if item.suffix.lower() in EXCLUDED_EXTENSIONS or item.name.lower() in {"cookies.txt", "config.yaml"}:
                raise RuntimeError("Refusing to pack excluded media or sensitive file")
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

def package_assets(out_dir, stem, entries, module, group, tier, kind, level,
                   max_bytes=0, *, verbose=True):
    """Split in input order, write deterministic archives and return manifest entries."""
    parts = split_entries_by_raw_size(entries, max_bytes)
    assets = []
    for number, part in enumerate(parts, 1):
        suffix = f"-part{number:02d}" if len(parts) > 1 else ""
        path = out_dir / f"{stem}{suffix}.tar.gz"
        start = time.monotonic()
        count, raw = build_tar_gz(path, part, compresslevel=level)
        size = path.stat().st_size
        if size >= 2 * 1024**3:
            raise RuntimeError(f"Asset exceeds GitHub 2 GiB limit: {path.name}")
        assets.append({
            "name": path.name, "module": module, "group": group, "tier": tier,
            "kind": kind, "files": count, "raw_bytes": raw, "archive_bytes": size,
            "sha256": sha256_file(path),
        })
        if verbose:
            print(f"  [OK] {path.name}: {count:,} files, {format_size(raw)} -> "
                  f"{format_size(size)} ({time.monotonic() - start:.1f}s)")
    return assets


def classify_group_files(group, files_map, *, baseline=True):
    prefix = f"data/archive/{GROUP_PLATFORMS[group]}/{group}"
    buckets = defaultdict(list)
    for rel, src in sorted(files_map.items()):
        buckets[classify_archive_file(group, rel, baseline=baseline)].append((src, f"{prefix}/{rel}"))
    return buckets


def database_assets(out_dir, stream, db, level, *, tag=None):
    """Retain the distinct v1 base and delta DB names for every stream."""
    kind, name = {"asr": ("pipeline", "asr_pipeline"), "archive": ("biliyt", "biliyt"),
                  "polished": ("polished" if tag else "meta", "polished")}[stream]
    if tag:
        name = "deltas/" + (tag + ".db" if stream == "polished" else db.name)
    else:
        name += ".db"
    return package_assets(out_dir, f"{tag or stream}-{kind}-db", [(db, f"data/db/{name}")],
                          stream, "_meta", "light", "sqlite-db", level, verbose=not tag)


def polished_assets(out_dir, groups, level, limit, *, tag=None):
    for group, entries in groups.items():
        yield from package_assets(out_dir, f"{tag or 'polished'}-{group}-md",
                                  sorted(entries, key=lambda pair: pair[1]), "polished",
                                  group, "light", "markdown", level, limit, verbose=not tag)


def asr_assets(out_dir, groups, level, limit, *, tag=None):
    """Keep the same tier order and split policy for ASR bases and deltas."""
    for group, selected in groups.items():
        for key, tier, kind in (("text", "light", "text+srt"), ("json", "full", "word-json")):
            entries = [(path, arc) for arc, (path, ext) in selected.items() if (ext == "json") == (key == "json")]
            if entries:
                yield from package_assets(out_dir, f"{tag or 'asr'}-{group}-{key}", entries, "asr",
                                          group, tier, kind, level, limit, verbose=not tag)


def archive_assets(out_dir, buckets, level, limit, *, tag=None):
    """Keep the historical tier order and base-only compression and split settings."""
    for group, files in buckets.items():
        md_kind = "markdown" if not tag and group == "yt_wujixuanshi" else "markdown+profile"
        for key, tier, kind in (
            ("md", "light", md_kind), ("images", "images", "images"),
            ("meta-json", "raw", "meta-json"), ("platform-srt", "raw", "platform-srt"),
            ("comments-json", "raw", "comments-json"), ("raw", "raw", "meta-json+platform-srt"),
        ):
            if files.get(key):
                yield from package_assets(out_dir, f"{tag or 'archive'}-{group}-{key}", files[key],
                                          "archive", group, tier, kind, 1 if not tag and key == "images" else level,
                                          0 if not tag and key == "md" else limit, verbose=not tag)


_POST_TYPES = {
    "comments.json": "comments-json", "dynamic.json": "meta-json", "article.json": "meta-json",
    "dynamic.md": "md", "article.md": "md", "comments.md": "md",
}


def classify_archive_file(group: str, rel: str, *, baseline=False) -> str:
    parts = rel.split("/")
    folder, name = parts[0], parts[-1].lower()
    ext = Path(name).suffix
    if group == "yt_wujixuanshi":
        if name.endswith(".md"):
            return "md"
        if ext in IMAGE_EXTENSIONS:
            return "images"
        if ext == ".srt" or name.endswith((".info.json", ".comments.json")):
            return "raw"
        raise RuntimeError(f"Unclassified file in {group}: {rel}")
    if group != "bili_23191782":
        raise ValueError(f"Unsupported group: {group}")

    if folder == "profile":
        return "md"
    if folder in ("dynamics", "articles"):
        if "images" in parts[1:-1] or ext in IMAGE_EXTENSIONS:
            return "images"
        if name in _POST_TYPES:
            return _POST_TYPES[name]
        raise RuntimeError(f"Unclassified file in {group}/{folder}: {rel}")

    if folder == "comments" or len(parts) == 1:
        # Only incremental comments directories accept arbitrary JSON and Markdown names.
        suffix = "" if folder == "comments" and not baseline else ".comments"
        if name.endswith(suffix + ".json"):
            return "comments-json"
        if name.endswith(suffix + ".md"):
            return "md"
    if len(parts) > 1:
        raise RuntimeError(f"Unexpected subdirectory in {group}: {rel}")
    if name.endswith(".info.json"):
        return "meta-json"
    if ext == ".srt":
        return "platform-srt"
    if ext in IMAGE_EXTENSIONS:
        return "images"
    raise RuntimeError(f"Unclassified root file in {group}: {rel}")


def release_asset_notes(manifest, catalog_label=None):
    """Render the shared asset table with the original per-stream closing text."""
    assets = manifest["assets"]
    lines = ["### 资产清单", "",
             "| Asset | Group | Tier | Type | Files | Raw Size | Archive Size |",
             "|---|---|---|---|---:|---:|---:|"]
    for a in assets:
        lines.append(
            f"| `{a['name']}` | `{a['group']}` | `{a['tier']}` | {a['kind']} | "
            f"{a['files']:,} | {format_size(a['raw_bytes'])} | {format_size(a['archive_bytes'])} |"
        )
    if not catalog_label:
        return lines + ["", "完整校验和见 `SHA256SUMS.txt`、机器可读清单见 `MANIFEST.json`、实体指纹变化见 `CHANGES.jsonl`。"]
    url = "https://github.com/" + manifest["repo"]
    return lines + [
        "",
        f"**总计**：{len(assets)} 个归档分包 | 原始体积 {format_size(manifest['total_raw_bytes'])} → "
        f"压缩体积 {format_size(manifest['total_archive_bytes'])}",
        "", "### 完整性校验", "", "```bash", "sha256sum -c SHA256SUMS.txt", "```", "",
        f"{catalog_label}见仓库内 [`catalog/`]({url}/tree/main/catalog)，"
        f"内容权利声明见 [`CONTENT-RIGHTS.md`]({url}/blob/main/CONTENT-RIGHTS.md)。",
    ]
