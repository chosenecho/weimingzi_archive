#!/usr/bin/env python3
"""Download, verify, and restore release assets for weimingzi_archive.

Pure Python 3.9+ standard library implementation.
Supports base + incremental delta releases across `asr`, `archive`, and `polished`,
automatic latest-tag chain resolution via `catalog/releases.json` (with Releases API
fallback), HTTP Range resume with retry/backoff, SHA-256 verification, safe tar
extraction, transactional SQLite delta merge, and offline `--src-dir` mode.
"""
from __future__ import annotations

import argparse
import base64
import http.client
import json
import os
import re
import sqlite3
import sys
import tarfile
import tempfile
import time
import urllib.error
import urllib.request
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Literal

from archive_common import (
    GROUPS,
    atomic_write_json,
    format_size,
    load_release_index,
    sha256_file,
    validate_manifest,
)

MANIFEST_PINS: dict[str, str] = {}
RELEASE_ENTRIES: dict[str, dict] = {}

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_REPO = "chosenecho/weimingzi_archive"
USER_AGENT = "weimingzi_archive-restore/2.3"
DOWNLOAD_CHUNK_BYTES = 256 * 1024
DOWNLOAD_TIMEOUT_SEC = 45
DOWNLOAD_RETRIES = 6
DOWNLOAD_RESUME_DELAY_SEC = 0.5

KNOWN_MODULES: tuple[str, ...] = ("asr", "archive", "polished")
MODULE_BASE_PREFIXES: dict[str, tuple[str, ...]] = {
    "asr": ("asr-base-", "asr-v"),
    "archive": ("archive-base-", "archive-v"),
    "polished": ("polished-base-", "polished-v"),
}
MODULE_DELTA_PREFIX: dict[str, str] = {
    "asr": "asr-delta-",
    "archive": "archive-delta-",
    "polished": "polished-delta-",
}
STATE_VERSION = 2


@dataclass(frozen=True)
class RestoreResult:
    archive_count: int
    extracted_file_count: int
    status: Literal["applied", "saved_only", "no_match", "listed"]


def load_restore_state(path: Path) -> dict:
    path = Path(path)
    if not path.is_file():
        return {"schema_version": STATE_VERSION, "releases": {}}
    state = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(state, dict) or not isinstance(state.get("releases"), dict):
        raise ValueError(f"Invalid restore state file: {path}")
    return state


def save_restore_state(path: Path, state: dict) -> None:
    state["schema_version"] = STATE_VERSION
    atomic_write_json(path, state)


def _github_token() -> str | None:
    token = (os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN") or "").strip()
    return token or None


def _retry_after_seconds(headers: object, default_wait: float) -> float:
    if headers is None or not hasattr(headers, "get"):
        return default_wait
    raw = headers.get("Retry-After")
    if raw:
        try:
            return max(1.0, min(float(raw.strip()), 60.0))
        except ValueError:
            pass
    return default_wait


def _parse_content_range_total(header_val: str | None) -> int:
    if not header_val or "/" not in header_val:
        return 0
    tail = header_val.rsplit("/", 1)[-1].strip()
    return int(tail) if tail.isdigit() else 0


def fetch_json_with_retry(url: str) -> object:
    headers = {"User-Agent": USER_AGENT, "Accept": "application/vnd.github+json"}
    token = _github_token()
    if token and url.startswith("https://api.github.com/"):
        headers["Authorization"] = f"Bearer {token}"

    last_err: Exception | None = None
    for attempt in range(1, DOWNLOAD_RETRIES + 1):
        req = urllib.request.Request(url, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                return json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            if e.code == 403 and (
                (e.headers and e.headers.get("X-RateLimit-Remaining") == "0")
                or "rate limit" in str(e.reason or "").lower()
            ):
                raise RuntimeError(
                    f"GitHub API rate limit exceeded (HTTP 403) for {url}. "
                    "Set GH_TOKEN/GITHUB_TOKEN or pass --tag directly."
                ) from e
            if 400 <= e.code < 500 and e.code != 429:
                raise
            last_err = e
            if attempt < DOWNLOAD_RETRIES:
                wait = _retry_after_seconds(e.headers, float(min(2**attempt, 15)))
                print(f"    Retry {attempt}/{DOWNLOAD_RETRIES - 1} fetching {url} after {wait:g}s ({e})", file=sys.stderr)
                time.sleep(wait)
        except (urllib.error.URLError, TimeoutError, OSError, http.client.HTTPException) as e:
            last_err = e
            if attempt < DOWNLOAD_RETRIES:
                wait = min(2**attempt, 15)
                print(f"    Retry {attempt}/{DOWNLOAD_RETRIES - 1} fetching {url} after {wait}s ({e})", file=sys.stderr)
                time.sleep(wait)
    assert last_err is not None
    raise last_err


def fetch_remote_index(repo: str) -> dict | None:
    url = f"https://api.github.com/repos/{repo}/contents/catalog/releases.json"
    try:
        result = fetch_json_with_retry(url)
        if isinstance(result, dict) and result.get("encoding") == "base64":
            result = json.loads(base64.b64decode(result["content"]).decode("utf-8"))
        return load_release_index(result)
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            return None
        raise


def fetch_release_manifest(repo: str, tag: str) -> dict:
    return validate_manifest(
        fetch_json_with_retry(f"https://github.com/{repo}/releases/download/{tag}/MANIFEST.json")
    )


def resolve_latest_tags_by_module(
    repo: str, requested_modules: list[str], include_deltas: bool = True
) -> list[tuple[str, str]]:
    MANIFEST_PINS.clear()
    RELEASE_ENTRIES.clear()
    index = fetch_remote_index(repo)
    if index is not None:
        resolved: list[tuple[str, str]] = []
        for module in requested_modules:
            if module not in index["streams"]:
                raise RuntimeError(f"Missing release stream: {module}")
            stream = index["streams"][module]
            entries = [stream["base"]] + (stream.get("deltas", []) if include_deltas else [])
            for entry in entries:
                MANIFEST_PINS[entry["tag"]] = entry["manifest_sha256"]
                RELEASE_ENTRIES[entry["tag"]] = entry
                resolved.append((module, entry["tag"]))
        return resolved

    releases: list[dict] = []
    page = 1
    while True:
        batch = fetch_json_with_retry(f"https://api.github.com/repos/{repo}/releases?per_page=50&page={page}")
        if not isinstance(batch, list):
            raise RuntimeError("Unexpected releases response")
        releases.extend(r for r in batch if isinstance(r, dict) and not r.get("draft") and not r.get("prerelease"))
        if len(batch) < 50:
            break
        page += 1

    resolved = []
    for module in requested_modules:
        bases = [r for r in releases if str(r.get("tag_name", "")).startswith(MODULE_BASE_PREFIXES[module])]
        if not bases:
            raise RuntimeError(f"No published base for {module}")
        base = max(bases, key=lambda r: (r.get("published_at") or r.get("created_at") or "", r["tag_name"]))["tag_name"]
        resolved.append((module, base))
        if not include_deltas:
            continue
        candidates = []
        for release in releases:
            tag = str(release.get("tag_name", ""))
            if not tag.startswith(MODULE_DELTA_PREFIX[module]):
                continue
            manifest = fetch_release_manifest(repo, tag)
            if manifest.get("base_tag") == base:
                candidates.append(manifest)
            elif not manifest.get("base_tag"):
                raise RuntimeError(f"Legacy delta {tag} lacks base_tag; pass --tag explicitly")
        explicit = [m for m in candidates if m.get("parent_tag")]
        if explicit and len(explicit) != len(candidates):
            raise RuntimeError("Mixed implicit and explicit delta dependencies; use catalog/releases.json")
        previous = base
        if explicit:
            for manifest in sorted(explicit, key=lambda m: m["sequence"]):
                expected = len([t for mod, t in resolved if mod == module])
                if manifest["parent_tag"] != previous or manifest["sequence"] != expected:
                    raise RuntimeError(f"Broken delta dependency at {manifest['tag']}")
                resolved.append((module, manifest["tag"]))
                RELEASE_ENTRIES[manifest["tag"]] = manifest
                previous = manifest["tag"]
        else:
            if len(candidates) > 1:
                raise RuntimeError("Multiple v1 deltas lack parent/sequence; pass --tag explicitly")
            for manifest in candidates:
                resolved.append((module, manifest["tag"]))
                RELEASE_ENTRIES[manifest["tag"]] = dict(manifest, parent_tag=base, sequence=1)
    return resolved


def download_file(url: str, dest: Path, retries: int = DOWNLOAD_RETRIES) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_suffix(dest.suffix + ".part")
    last_err: Exception | None = None
    consecutive_failures = 0
    high_water = tmp.stat().st_size if tmp.exists() else 0

    while consecutive_failures < retries:
        existing = tmp.stat().st_size if tmp.exists() else 0
        written = existing
        total = 0
        retry_after_headers = None
        headers = {"User-Agent": USER_AGENT}
        if existing > 0:
            headers["Range"] = f"bytes={existing}-"

        req = urllib.request.Request(url, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=DOWNLOAD_TIMEOUT_SEC) as resp:
                status = getattr(resp, "status", 200)
                if existing > 0 and status == 206:
                    mode = "ab"
                    total = _parse_content_range_total(resp.headers.get("Content-Range"))
                    if total == 0:
                        content_len = int(resp.headers.get("Content-Length") or 0)
                        total = existing + content_len if content_len > 0 else 0
                else:
                    mode = "wb"
                    written = 0
                    total = int(resp.headers.get("Content-Length") or 0)

                with tmp.open(mode) as fh:
                    while True:
                        chunk = resp.read(DOWNLOAD_CHUNK_BYTES)
                        if not chunk:
                            break
                        fh.write(chunk)
                        written += len(chunk)

                if total > 0 and written < total:
                    raise OSError(f"Incomplete download ({written}/{total} bytes)")
            os.replace(tmp, dest)
            return
        except urllib.error.HTTPError as e:
            if e.code == 416 and existing > 0:
                tmp.unlink(missing_ok=True)
                high_water = 0
                consecutive_failures += 1
                continue
            if 400 <= e.code < 500 and e.code != 429:
                raise
            last_err = e
            retry_after_headers = e.headers
        except (urllib.error.URLError, TimeoutError, OSError, http.client.HTTPException) as e:
            last_err = e

        current_size = tmp.stat().st_size if tmp.exists() else 0
        if current_size > high_water:
            high_water = current_size
            consecutive_failures = 0
            time.sleep(DOWNLOAD_RESUME_DELAY_SEC)
        else:
            consecutive_failures += 1
            if consecutive_failures < retries:
                wait = _retry_after_seconds(retry_after_headers, float(min(2**consecutive_failures, 15)))
                print(f"    Retry {consecutive_failures}/{retries - 1} downloading {dest.name} after {wait:g}s ({last_err})", file=sys.stderr)
                time.sleep(wait)

    assert last_err is not None
    raise last_err


def parse_checksums(sums_path: Path) -> dict[str, str]:
    result: dict[str, str] = {}
    for line in sums_path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        parts = line.split(None, 1)
        if len(parts) == 2:
            result[parts[1].lstrip("*")] = parts[0].lower()
    return result


def verify_file(path: Path, expected_sha256: str) -> None:
    actual = sha256_file(path)
    if actual.lower() != expected_sha256.lower():
        raise RuntimeError(f"SHA-256 mismatch for {path.name}: expected {expected_sha256}, got {actual}")


def select_assets(
    manifest: dict,
    preset: str,
    groups: list[str] | None,
    modules: list[str] | None,
    tiers: list[str] | None = None,
) -> list[dict]:
    selected: list[dict] = []
    for asset in manifest.get("assets", []):
        if modules and asset.get("module") not in modules:
            continue
        if groups and asset.get("group") not in ("_meta", *groups):
            continue
        tier = asset.get("tier", "light")
        kind = asset.get("kind", "")
        if tiers is not None:
            if tier not in tiers:
                continue
        elif preset == "db":
            if kind != "sqlite-db":
                continue
        elif preset == "light":
            if tier != "light":
                continue
        elif preset == "media":
            if tier not in ("light", "images"):
                continue
        elif preset == "raw":
            if tier not in ("light", "raw", "full"):
                continue
        elif preset != "full":
            raise ValueError(f"Unknown preset: {preset}")
        selected.append(asset)
    return selected


def safe_extract_tar_gz(archive_path: Path, dest_dir: Path) -> tuple[int, list[str]]:
    dest_resolved = dest_dir.resolve()
    extracted = 0
    extracted_paths: list[str] = []
    with tarfile.open(archive_path, "r:gz") as tf:
        members = tf.getmembers()
        for m in members:
            if m.issym() or m.islnk() or m.isdev():
                raise RuntimeError(f"Unsafe link/device member '{m.name}' in {archive_path.name}")
            norm = m.name.replace("\\", "/")
            if norm.startswith("/") or ":" in norm or ".." in norm.split("/"):
                raise RuntimeError(f"Path traversal detected for member '{m.name}' in {archive_path.name}")
            target = (dest_resolved / norm).resolve()
            if dest_resolved != target and dest_resolved not in target.parents:
                raise RuntimeError(f"Path traversal detected for member '{m.name}' in {archive_path.name}")
            if m.isfile():
                extracted += 1
                extracted_paths.append(norm)
        if sys.version_info >= (3, 12):
            tf.extractall(path=dest_resolved, filter="data")
        else:
            tf.extractall(path=dest_resolved, members=members)
    return extracted, extracted_paths


def _columns(connection: sqlite3.Connection, table: str) -> list[str]:
    return [row[1] for row in connection.execute(f'PRAGMA table_info("{table}")')]


def validate_sqlite(path: Path, module: str, db_schema_version: int = 1) -> None:
    if db_schema_version not in (1, 2):
        raise ValueError(f"Unsupported DB schema: {db_schema_version}")
    with closing(sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True)) as con:
        if con.execute("PRAGMA quick_check").fetchone()[0] != "ok":
            raise ValueError(f"Corrupt database: {path.name}")
        if module == "asr":
            required = {"media_items": {"source_group", "video_id", "video_path"}}
        elif module == "polished":
            required = {"polished_documents": {"source_group", "video_id", "polished_md_path"}}
        else:
            required = {"videos": {"target_id", "video_id"}, "comments": {"target_id", "carrier_kind", "oid", "rpid"}}
        for table, columns in required.items():
            if not columns.issubset(_columns(con, table)):
                raise ValueError(f"Unsupported database schema: {table}")
        for (table,) in con.execute("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"):
            escaped = table.replace('"', '""')
            for group_column in ("source_group", "target_id"):
                if group_column not in _columns(con, escaped):
                    continue
                if table == "pipeline_runs" and group_column == "source_group":
                    query = f'SELECT 1 FROM "{escaped}" WHERE "{group_column}" IS NOT NULL AND "{group_column}" NOT IN (?,?) LIMIT 1'
                else:
                    query = f'SELECT 1 FROM "{escaped}" WHERE "{group_column}" IS NULL OR "{group_column}" NOT IN (?,?) LIMIT 1'
                if con.execute(query, tuple(sorted(GROUPS))).fetchone():
                    raise ValueError(f"Unexpected creator in database table: {table}")


def _comment_carriers(changes: list[dict] | None) -> set[tuple[str, str, str]]:
    carriers: set[tuple[str, str, str]] = set()
    for change in changes or []:
        key = str(change.get("entity_key", "")).split(":", 3)
        if len(key) == 4 and key[1] == "comments":
            carriers.add((key[0], key[2], key[3]))
        elif change.get("entity_type", change.get("type")) == "comments":
            carriers.add((change["group"], change["carrier_kind"], str(change.get("oid", change.get("item_id")))))
    return carriers


def main_database_path(dest_dir: Path, module: str) -> Path:
    names = {"asr": "asr_pipeline.db", "archive": "biliyt.db", "polished": "polished.db"}
    return dest_dir / "data/db" / names[module]


def require_main_database(dest_dir: Path, module: str, db_schema_version: int = 1) -> Path:
    path = main_database_path(dest_dir, module)
    if not path.is_file():
        raise RuntimeError(f"Required main database missing: {path}; restore the matching baseline first")
    validate_sqlite(path, module, db_schema_version)
    return path


def merge_delta_sqlite_db(
    delta_rel: str,
    dest_dir: Path,
    module: str,
    changes: list[dict] | None = None,
    groups: list[str] | None = None,
    db_schema_version: int = 1,
) -> str:
    """Apply an entire DB delta in one transaction; errors roll back cleanly."""
    delta_path = dest_dir / delta_rel
    validate_sqlite(delta_path, module, db_schema_version)
    base_path = require_main_database(dest_dir, module, db_schema_version)
    source = sqlite3.connect(f"{delta_path.resolve().as_uri()}?mode=ro", uri=True)
    target = None
    try:
        target = sqlite3.connect(f"{base_path.resolve().as_uri()}?mode=rw", uri=True)
        target.execute("BEGIN IMMEDIATE")
        if module == "asr":
            tables = ("media_items",)
        elif module == "polished":
            tables = ("polished_documents",)
        else:
            tables = (
                "profiles", "profile_snapshots", "videos", "dynamics",
                "articles", "comments", "favorites", "favorite_items", "search_fts",
            )
        if module == "archive":
            if _columns(target, "search_fts"):
                for entity_table, item_column, entity_kinds in (
                    ("videos", "video_id", ("video", "subtitle")),
                    ("dynamics", "dynamic_id", ("dynamic",)),
                    ("articles", "cv_id", ("article",)),
                ):
                    if not _columns(source, entity_table):
                        continue
                    for group, item_id in source.execute(f"SELECT target_id,{item_column} FROM {entity_table}"):
                        if groups and group not in groups:
                            continue
                        for entity_kind in entity_kinds:
                            target.execute(
                                "DELETE FROM search_fts WHERE target_id=? AND kind=? AND item_id=?",
                                (group, entity_kind, item_id),
                            )
            carriers = _comment_carriers(changes) or set(
                source.execute("SELECT DISTINCT target_id,carrier_kind,oid FROM comments")
            )
            for group, kind, oid in carriers:
                if groups and group not in groups:
                    continue
                if _columns(target, "search_fts"):
                    prefix = f"{kind}:{oid}:"
                    target.execute(
                        "DELETE FROM search_fts WHERE target_id=? AND kind IN ('comment','comments') AND substr(item_id,1,?)=?",
                        (group, len(prefix), prefix),
                    )
                target.execute(
                    "DELETE FROM comments WHERE target_id=? AND carrier_kind=? AND oid=?",
                    (group, kind, oid),
                )

        keys = {
            "media_items": ("source_group", "video_id"),
            "polished_documents": ("source_group", "video_id"),
            "videos": ("target_id", "video_id"),
            "dynamics": ("target_id", "dynamic_id"),
            "articles": ("target_id", "cv_id"),
            "comments": ("target_id", "carrier_kind", "oid", "rpid"),
            "profiles": ("target_id",),
            "favorites": ("target_id", "media_id"),
            "favorite_items": ("target_id", "media_id", "bvid"),
            "search_fts": ("target_id", "kind", "item_id"),
        }
        path_columns_by_table = {
            "media_items": ("txt_path", "srt_path", "json_path"),
            "polished_documents": ("polished_md_path",),
        }
        superseded_by_table: dict[str, set[str]] = {}
        counts = []
        for table in tables:
            scols, dcols = _columns(source, table), _columns(target, table)
            if not scols:
                continue
            if not dcols or set(scols) != set(dcols):
                raise ValueError(f"Incompatible delta/base columns: {table}")
            columns = [c for c in scols if c != "id"]
            rows = source.execute(f'SELECT {",".join(columns)} FROM "{table}"').fetchall()
            group_col = "source_group" if table in ("media_items", "polished_documents") else "target_id"
            if groups and group_col in columns:
                rows = [r for r in rows if r[columns.index(group_col)] in groups]
            identity = keys.get(table)
            path_cols = [c for c in path_columns_by_table.get(table, ()) if c in columns]
            if identity and all(col in columns for col in identity):
                idx = [columns.index(col) for col in identity]
                where = " AND ".join(f'"{col}"=?' for col in identity)
                for row in rows:
                    key_vals = [row[i] for i in idx]
                    if path_cols:
                        old_rows = target.execute(
                            f'SELECT {",".join(path_cols)} FROM "{table}" WHERE {where}',
                            key_vals,
                        ).fetchall()
                        for old_row in old_rows:
                            for val in old_row:
                                if val:
                                    superseded_by_table.setdefault(table, set()).add(str(val).replace("\\", "/"))
                    target.execute(f'DELETE FROM "{table}" WHERE {where}', key_vals)
            placeholders = ",".join("?" for _ in columns)
            if rows:
                target.executemany(
                    f'INSERT OR REPLACE INTO "{table}" ({",".join(columns)}) VALUES ({placeholders})',
                    rows,
                )
            counts.append(f"{table}={len(rows)}")
        target.commit()

        # Remove superseded files on disk that are no longer referenced by any DB row.
        data_root = (dest_dir / "data").resolve()
        for table, candidate_paths in superseded_by_table.items():
            path_cols = [c for c in path_columns_by_table.get(table, ()) if c in _columns(target, table)]
            if not path_cols or not candidate_paths:
                continue
            still_referenced: set[str] = set()
            for ref_row in target.execute(f'SELECT {",".join(path_cols)} FROM "{table}"'):
                for val in ref_row:
                    if val:
                        still_referenced.add(str(val).replace("\\", "/"))
            for rel_p in sorted(candidate_paths - still_referenced):
                if not rel_p.startswith("data/") or ".." in rel_p.split("/"):
                    continue
                fp = (dest_dir / rel_p).resolve()
                if fp != data_root and data_root in fp.parents and fp.is_file() and not fp.is_symlink():
                    fp.unlink(missing_ok=True)
        return f"Merged delta DB -> {base_path.name} ({', '.join(counts)})"
    except Exception:
        if target is not None and target.in_transaction:
            target.rollback()
        raise
    finally:
        source.close()
        if target is not None:
            target.close()


def restore_single_release(
    *,
    repo: str,
    tag: str,
    work_dir: Path,
    dest_dir: Path,
    preset: str,
    groups: list[str] | None,
    modules: list[str] | None,
    tiers: list[str] | None,
    online: bool,
    skip_verify: bool,
    list_only: bool,
) -> RestoreResult:
    if groups and not set(groups).issubset(GROUPS):
        raise ValueError("Unknown creator group")
    dest_dir = Path(dest_dir).resolve()
    base_url = f"https://github.com/{repo}/releases/download/{tag}" if online else None

    if online:
        work_dir.mkdir(parents=True, exist_ok=True)
        print(f"Fetching manifest for {repo}@{tag}...")
        for meta_name in ("MANIFEST.json", "SHA256SUMS.txt"):
            meta_path = work_dir / meta_name
            if not meta_path.is_file():
                download_file(f"{base_url}/{meta_name}", meta_path)

    manifest_path = work_dir / "MANIFEST.json"
    sums_path = work_dir / "SHA256SUMS.txt"
    if not manifest_path.is_file():
        raise FileNotFoundError(f"Missing MANIFEST.json in {work_dir}")

    checksums = parse_checksums(sums_path) if sums_path.is_file() else {}
    if not skip_verify and "MANIFEST.json" in checksums:
        verify_file(manifest_path, checksums["MANIFEST.json"])

    manifest = validate_manifest(json.loads(manifest_path.read_text(encoding="utf-8")))
    actual_tag = manifest["tag"]
    if online and actual_tag != tag:
        raise ValueError(f"Manifest tag mismatch: {actual_tag} != {tag}")
    if tag in MANIFEST_PINS:
        verify_file(manifest_path, MANIFEST_PINS[tag])

    assets = select_assets(manifest, preset, groups, modules, tiers)
    if not assets:
        print(f"No assets matched in {tag} for preset='{preset}'.", file=sys.stderr)
        if list_only:
            return RestoreResult(0, 0, "listed")
        if manifest.get("assets") or manifest.get("release_type") != "delta":
            return RestoreResult(0, 0, "no_match")

    total_arch = sum(a["archive_bytes"] for a in assets)
    total_raw = sum(a["raw_bytes"] for a in assets)
    print(
        f"[{actual_tag}] Matched {len(assets)} asset(s) for preset='{preset}' "
        f"(archive={format_size(total_arch)}, extracted={format_size(total_raw)}):"
    )
    for a in assets:
        print(f"  - {a['name']} [{a['tier']}/{a['kind']}] ({format_size(a['archive_bytes'])}, {a['files']} files)")

    if list_only:
        return RestoreResult(len(assets), 0, "listed")

    dest_dir.mkdir(parents=True, exist_ok=True)
    state_path = dest_dir / ".weimingzi-restore.json"
    state = load_restore_state(state_path)

    entry = RELEASE_ENTRIES.get(tag, {})
    dependency = manifest.get("parent_tag") or entry.get("parent_tag") or manifest.get("base_tag")
    is_delta = manifest.get("release_type") == "delta"
    standalone = False
    if is_delta:
        parent_applied = dependency in state.get("releases", {}) if dependency else False
        if not parent_applied:
            if not online:
                standalone = True
            else:
                raise RuntimeError(
                    f"Delta {actual_tag} requires parent release {dependency} to be restored first"
                )

    changes: list[dict] | None = None
    if manifest.get("changes"):
        changes_name = manifest["changes"]["name"]
        changes_path = work_dir / changes_name
        if not changes_path.is_file() and base_url is not None:
            download_file(f"{base_url}/{changes_name}", changes_path)
        if changes_path.is_file():
            if not skip_verify:
                verify_file(changes_path, manifest["changes"]["sha256"])
            changes = [json.loads(line) for line in changes_path.read_text(encoding="utf-8").splitlines() if line.strip()]

    total_files = 0
    for asset in assets:
        name = asset["name"]
        arc_path = work_dir / name
        expected_hash = asset["sha256"]
        if checksums.get(name) and checksums[name] != expected_hash:
            raise ValueError(f"Manifest/checksum mismatch for {name}")
        if not arc_path.is_file():
            if base_url is None:
                raise FileNotFoundError(f"Missing local archive {arc_path}")
            download_file(f"{base_url}/{name}", arc_path)
        if not skip_verify:
            verify_file(arc_path, expected_hash)
        cnt, paths = safe_extract_tar_gz(arc_path, dest_dir)
        total_files += cnt
        if asset.get("kind") == "sqlite-db":
            db_schema_version = manifest.get("db_schema_version", 1)
            for rel in paths:
                validate_sqlite(dest_dir / rel, asset["module"], db_schema_version)
                if is_delta and not standalone:
                    print(
                        merge_delta_sqlite_db(
                            rel,
                            dest_dir,
                            asset["module"],
                            changes,
                            groups,
                            db_schema_version=db_schema_version,
                        )
                    )

    if not standalone:
        if not is_delta:
            # Replacing a stream's baseline clears older release records for that stream
            for mod in manifest.get("modules", []):
                for old_tag in [t for t in state["releases"] if t.startswith(mod + "-")]:
                    state["releases"].pop(old_tag, None)
        state["releases"][actual_tag] = {
            "manifest_sha256": sha256_file(manifest_path),
            "preset": preset,
            "groups": sorted(groups) if groups else sorted(GROUPS),
            "tiers": sorted(tiers) if tiers else sorted({a["tier"] for a in assets} | ({"db"} if any(a["kind"] == "sqlite-db" for a in assets) else set())),
            "base_tag": manifest.get("base_tag"),
            "parent_tag": dependency,
            "sequence": manifest.get("sequence", entry.get("sequence", 1 if dependency else 0)),
            "db_schema_version": manifest.get("db_schema_version", 1),
            "applied_at_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        }
        save_restore_state(state_path, state)

    return RestoreResult(len(assets), total_files, "saved_only" if standalone else "applied")


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Download, verify, and restore weimingzi_archive release assets."
    )
    parser.add_argument("--modules", nargs="+", choices=("all", "asr", "archive", "polished"), default=None)
    parser.add_argument("--tag", default="latest", help="Release tag or 'latest' (default: latest).")
    parser.add_argument("--repo", default=DEFAULT_REPO, help=f"GitHub repository (default: {DEFAULT_REPO})")
    parser.add_argument("--src-dir", type=Path, default=None, help="Restore offline from a local release directory.")
    parser.add_argument("--dest", type=Path, default=REPO_ROOT, help=f"Destination root directory (default: {REPO_ROOT})")
    parser.add_argument("--preset", choices=("light", "media", "raw", "full", "db"), default="light")
    parser.add_argument("--tiers", nargs="+", choices=("light", "images", "raw", "full"), default=None)
    parser.add_argument("--groups", nargs="+", help="Optional group filter, e.g. bili_23191782 yt_wujixuanshi")
    parser.add_argument("--cache-dir", type=Path, default=None, help="Keep downloaded release files in this directory.")
    parser.add_argument("--skip-verify", action="store_true", help="Skip SHA-256 verification (not recommended).")
    parser.add_argument("--no-deltas", action="store_true", help="In '--tag latest' mode, restore base snapshots only.")
    parser.add_argument("--list", action="store_true", help="List matching assets and sizes without downloading.")

    args = parser.parse_args()
    dest_dir: Path = args.dest.resolve()

    if args.modules is None or "all" in args.modules:
        requested_modules = list(KNOWN_MODULES)
        explicit_module_filter: list[str] | None = None
    else:
        requested_modules = [m for m in KNOWN_MODULES if m in args.modules]
        explicit_module_filter = requested_modules

    tmp_ctx = None
    try:
        if args.src_dir is not None:
            if not args.src_dir.is_dir():
                raise FileNotFoundError(f"Source directory not found: {args.src_dir}")
            result = restore_single_release(
                repo=args.repo,
                tag=args.tag,
                work_dir=args.src_dir,
                dest_dir=dest_dir,
                preset=args.preset,
                groups=args.groups,
                modules=explicit_module_filter,
                tiers=args.tiers,
                online=False,
                skip_verify=args.skip_verify,
                list_only=args.list,
            )
            if result.status in ("applied", "saved_only"):
                label = "Delta saved only (incomplete restore)" if result.status == "saved_only" else "Restore complete"
                print(
                    f"{label}: {result.archive_count} archive(s), {result.extracted_file_count:,} file(s) "
                    f"restored under {dest_dir / 'data'}"
                )
            return 1 if result.status == "no_match" else 0

        if args.tag == "latest":
            targets = resolve_latest_tags_by_module(args.repo, requested_modules, include_deltas=not args.no_deltas)
        else:
            targets = [(None, args.tag)]

        if args.cache_dir is not None:
            base_cache = args.cache_dir
            base_cache.mkdir(parents=True, exist_ok=True)
        else:
            tmp_ctx = tempfile.TemporaryDirectory(prefix="wmz_restore_")
            base_cache = Path(tmp_ctx.name)

        total_archives = 0
        total_files = 0
        applied = False
        for mod_hint, tag in targets:
            work_dir = base_cache / tag
            mod_filter = [mod_hint] if mod_hint else explicit_module_filter
            result = restore_single_release(
                repo=args.repo,
                tag=tag,
                work_dir=work_dir,
                dest_dir=dest_dir,
                preset=args.preset,
                groups=args.groups,
                modules=mod_filter,
                tiers=args.tiers,
                online=True,
                skip_verify=args.skip_verify,
                list_only=args.list,
            )
            total_archives += result.archive_count
            total_files += result.extracted_file_count
            applied = applied or result.status == "applied"

        if not args.list:
            if not applied:
                return 1
            print(
                f"Restore complete: {total_archives} archive(s), {total_files:,} file(s) "
                f"restored under {dest_dir / 'data'}"
            )
        return 0
    except urllib.error.HTTPError as e:
        print(f"HTTP error {e.code} while accessing GitHub Releases: {e.url}", file=sys.stderr)
        return 1
    except (ValueError, RuntimeError, OSError, sqlite3.Error) as exc:
        print(f"Restore failed: {exc}", file=sys.stderr)
        return 1
    finally:
        if tmp_ctx is not None:
            tmp_ctx.cleanup()


if __name__ == "__main__":
    raise SystemExit(main())
