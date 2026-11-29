#!/usr/bin/env python3
"""Download, verify, and restore release assets for weimingzi_archive.

Pure Python standard library implementation.
Supports independent pipeline release streams (`asr-vYYYY.MM.DD` and
`archive-vYYYY.MM.DD`) plus incremental time-range delta releases
(`<module>-delta-YYYY.MM.DD-YYYY.MM.DD`), automatic latest-tag resolution
per module, SQLite delta auto-merge, HTTP Range resume with retry/backoff,
SHA-256 verification, and offline `--src-dir` mode.
"""

from __future__ import annotations

import argparse
import hashlib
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
import urllib.parse
from contextlib import closing, contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from archive_common import GROUPS, atomic_write_json, validate_manifest, load_release_index

MANIFEST_PINS: dict[str, str] = {}
RELEASE_ENTRIES: dict[str, dict] = {}

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_REPO = "chosenecho/weimingzi_archive"
USER_AGENT = "weimingzi_archive-restore/2.2"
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
BASE_RANGE_TAG_RE = re.compile(
    r"^(?:asr|archive|polished)-base-(\d{4}\.\d{2}\.\d{2})-(\d{4}\.\d{2}\.\d{2})(?:-r(\d+))?$"
)
LEGACY_BASE_TAG_RE = re.compile(
    r"^(?:asr|archive|polished)-v(\d{4}\.\d{2}\.\d{2})(?:-r(\d+))?$"
)
DELTA_TAG_RE = re.compile(
    r"^(?:asr|archive|polished)-delta-(\d{4}\.\d{2}\.\d{2})-(\d{4}\.\d{2}\.\d{2})(?:-r(\d+))?$"
)


@dataclass(frozen=True)
class RestoreResult:
    """Successful execution kind; failures raise rather than returning a status.

    applied includes dependency-satisfying empty deltas; saved_only has no
    completion record; no_match applied nothing; listed inspected metadata only.
    """
    archive_count: int
    extracted_file_count: int
    status: Literal["applied", "saved_only", "no_match", "listed"]


@contextmanager
def restore_to_destination(dest_dir: Path, *, list_only: bool = False):
    """Hold a nonblocking OS lock for an entire restore, including state reads.

    A persistent empty lock file is intentional; process exit releases the lock.
    Listing does not acquire a lock or create the destination directory.
    """
    destination = Path(dest_dir).resolve()
    if list_only:
        yield destination
        return
    destination.mkdir(parents=True, exist_ok=True)
    handle = (destination / ".weimingzi-restore.lock").open("a+b")
    locked = False
    try:
        try:
            if os.name == "nt":
                import msvcrt
                handle.seek(0)
                # Windows permits locking bytes beyond EOF, keeping the file empty.
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            raise RuntimeError(
                f"Another restore is running for {destination}; retry after it exits"
            ) from exc
        locked = True
        yield destination
    finally:
        try:
            if locked:
                if os.name == "nt":
                    import msvcrt
                    handle.seek(0)
                    msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        finally:
            handle.close()


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def format_size(num_bytes: int) -> str:
    units = ("B", "KiB", "MiB", "GiB")
    val = float(num_bytes)
    for u in units:
        if val < 1024.0 or u == units[-1]:
            return f"{val:.2f} {u}" if u != "B" else f"{int(val)} B"
        val /= 1024.0
    return f"{num_bytes} B"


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
    headers = {
        "User-Agent": USER_AGENT,
        "Accept": "application/vnd.github+json",
    }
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
                hint = (
                    "Set GH_TOKEN or GITHUB_TOKEN for a higher API rate limit, "
                    "or pass --tag <release-tag> directly to bypass the Releases API."
                )
                raise RuntimeError(
                    f"GitHub API rate limit exceeded (HTTP 403) for {url}. {hint}"
                ) from e
            if 400 <= e.code < 500 and e.code != 429:
                raise
            last_err = e
            if attempt < DOWNLOAD_RETRIES:
                wait = _retry_after_seconds(e.headers, float(min(2**attempt, 15)))
                print(
                    f"    Retry {attempt}/{DOWNLOAD_RETRIES - 1} fetching {url} after {wait:g}s ({e})",
                    file=sys.stderr,
                )
                time.sleep(wait)
        except (
            urllib.error.URLError,
            TimeoutError,
            OSError,
            http.client.HTTPException,
        ) as e:
            last_err = e
            if attempt < DOWNLOAD_RETRIES:
                wait = min(2**attempt, 15)
                print(
                    f"    Retry {attempt}/{DOWNLOAD_RETRIES - 1} fetching {url} after {wait}s ({e})",
                    file=sys.stderr,
                )
                time.sleep(wait)
    assert last_err is not None
    raise last_err


def fetch_remote_index(repo: str) -> dict | None:
    """Contents endpoint uses the repository default branch, never a stale checkout."""
    url = f"https://api.github.com/repos/{repo}/contents/catalog/releases.json"
    try:
        import base64
        result = fetch_json_with_retry(url)
        if isinstance(result, dict) and result.get("encoding") == "base64":
            result = json.loads(base64.b64decode(result["content"]).decode("utf-8"))
        return load_release_index(result)
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            return None
        raise


def fetch_release_manifest(repo: str, tag: str) -> dict:
    return validate_manifest(fetch_json_with_retry(
        f"https://github.com/{repo}/releases/download/{tag}/MANIFEST.json"))


def resolve_latest_tags_by_module(repo, requested_modules, include_deltas=True):
    MANIFEST_PINS.clear()
    RELEASE_ENTRIES.clear()
    index = fetch_remote_index(repo)
    if index is not None:
        resolved = []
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

    releases = []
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
                candidates.append((release, manifest))
            elif not manifest.get("base_tag"):
                raise RuntimeError(f"Legacy delta {tag} lacks dependency evidence; use --tag explicitly")
        explicit = [m for _, m in candidates if m.get("parent_tag")]
        if explicit and len(explicit) != len(candidates):
            raise RuntimeError("Mixed implicit and explicit delta dependencies; use a release index")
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
            # v1 base_tag proves base membership, but not ordering between multiple deltas.
            if len(candidates) > 1:
                raise RuntimeError("Multiple v1 deltas lack parent/sequence evidence; use --tag explicitly")
            for _, manifest in candidates:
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
                    written = existing
                    content_len = int(resp.headers.get("Content-Length") or 0)
                    total = (
                        existing + content_len
                        if content_len > 0
                        else _parse_content_range_total(resp.headers.get("Content-Range"))
                    )
                else:
                    mode = "wb"
                    written = 0
                    total = int(resp.headers.get("Content-Length") or 0)

                with tmp.open(mode) as f:
                    while True:
                        chunk = resp.read(DOWNLOAD_CHUNK_BYTES)
                        if not chunk:
                            break
                        f.write(chunk)
                        written += len(chunk)
                        if total > 0:
                            pct = written * 100.0 / total
                            print(
                                f"\r    {dest.name}: {format_size(written)} / {format_size(total)} ({pct:5.1f}%)",
                                end="",
                                flush=True,
                            )
                if total > 0:
                    print()
                if total > 0 and written < total:
                    raise http.client.IncompleteRead(b"", total - written)
            tmp.replace(dest)
            return
        except urllib.error.HTTPError as e:
            if e.code == 416 and tmp.exists():
                tmp.unlink(missing_ok=True)
                high_water = 0
                consecutive_failures += 1
                last_err = e
                continue
            if 400 <= e.code < 500 and e.code != 429:
                tmp.unlink(missing_ok=True)
                raise
            retry_after_headers = e.headers
            last_err = e
        except (
            urllib.error.URLError,
            TimeoutError,
            OSError,
            http.client.HTTPException,
        ) as e:
            last_err = e

        made_progress = written > high_water
        if made_progress:
            high_water = written
            consecutive_failures = 0
            wait: float = DOWNLOAD_RESUME_DELAY_SEC
        else:
            consecutive_failures += 1
            wait = _retry_after_seconds(
                retry_after_headers, float(min(2**consecutive_failures, 15))
            )

        if consecutive_failures < retries:
            pos_info = (
                f" at {format_size(written)} / {format_size(total)}"
                if total > 0 and written > 0
                else (f" at {format_size(written)}" if written > 0 else "")
            )
            print(
                f"\n    [WARN] Download interrupted{pos_info} ({last_err}); resuming in {wait:g}s...",
                file=sys.stderr,
            )
            time.sleep(wait)

    if tmp.exists() and tmp.stat().st_size == 0:
        tmp.unlink(missing_ok=True)
    assert last_err is not None
    raise last_err


def parse_checksums(sums_path: Path) -> dict[str, str]:
    mapping: dict[str, str] = {}
    for raw_line in sums_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line:
            continue
        parts = line.split(None, 1)
        if len(parts) == 2:
            digest, fname = parts[0].strip().lower(), parts[1].strip().lstrip("*")
            mapping[fname] = digest
    return mapping


def select_assets(
    manifest: dict,
    preset: str,
    groups: list[str] | None,
    modules: list[str] | None,
    tiers: list[str] | None = None,
) -> list[dict]:
    selected: list[dict] = []
    for asset in manifest.get("assets", []):
        tier = asset.get("tier", "full")
        kind = asset.get("kind", "")
        grp = asset.get("group", "")
        mod = asset.get("module", "asr")

        if modules and mod not in modules:
            continue

        if tiers:
            if tier not in tiers:
                continue
        else:
            if preset == "light" and tier != "light":
                continue
            elif preset == "media" and tier not in ("light", "images"):
                continue
            elif preset == "raw" and tier not in ("light", "raw", "full"):
                continue
            elif preset == "db" and kind != "sqlite-db":
                continue
            # preset == "full" includes all tiers

        if groups and grp != "_meta" and grp not in groups:
            continue

        selected.append(asset)
    return selected


def safe_extract_tar_gz(archive_path: Path, dest_dir: Path) -> tuple[int, list[str]]:
    """Safely extract a .tar.gz archive preventing path traversal or link escape."""
    dest_resolved = dest_dir.resolve()
    extracted = 0
    extracted_paths: list[str] = []
    with tarfile.open(archive_path, mode="r:gz") as tf:
        members = tf.getmembers()
        for m in members:
            if '\\' in m.name or ':' in m.name or any(ord(c) < 32 for c in m.name):
                raise RuntimeError(f"Invalid portable archive path: {m.name!r}")
            if m.islnk() or m.issym() or m.isdev():
                raise RuntimeError(
                    f"Refusing unsafe link/device member '{m.name}' in {archive_path.name}"
                )
            target = (dest_resolved / m.name).resolve()
            if target != dest_resolved and dest_resolved not in target.parents:
                raise RuntimeError(
                    f"Path traversal detected for member '{m.name}' in {archive_path.name}"
                )
            if m.isfile():
                extracted += 1
                extracted_paths.append(m.name.replace("\\", "/"))

        if sys.version_info >= (3, 12):
            tf.extractall(path=dest_resolved, filter="data")
        else:
            tf.extractall(path=dest_resolved, members=members)
    return extracted, extracted_paths


def _columns(connection, table):
    return [row[1] for row in connection.execute(f'PRAGMA table_info("{table}")')]


def validate_sqlite(path, module, db_schema_version=1):
    if db_schema_version != 1:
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
                # Legacy v1 ASR base includes multi-group pipeline_runs rows with NULL source_group.
                if table == "pipeline_runs" and group_column == "source_group":
                    query = f'SELECT 1 FROM "{escaped}" WHERE "{group_column}" IS NOT NULL AND "{group_column}" NOT IN (?,?) LIMIT 1'
                else:
                    query = f'SELECT 1 FROM "{escaped}" WHERE "{group_column}" IS NULL OR "{group_column}" NOT IN (?,?) LIMIT 1'
                if con.execute(query, tuple(sorted(GROUPS))).fetchone():
                    raise ValueError(f"Unexpected creator in database table: {table}")


def _comment_carriers(changes):
    carriers = set()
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
        raise RuntimeError(
            f"Required main database missing: {path}; restore the matching baseline "
            "and replay its delta chain in order"
        )
    validate_sqlite(path, module, db_schema_version)
    return path


def merge_delta_sqlite_db(delta_rel, dest_dir, module, changes=None, groups=None):
    """Apply an entire DB delta in one transaction; errors leave the base unchanged."""
    delta_path = dest_dir / delta_rel
    validate_sqlite(delta_path, module)
    base_path = require_main_database(dest_dir, module)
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
                "profiles", "profile_snapshots", "videos", "dynamics", "articles", "comments", "favorites", "favorite_items", "search_fts")
        if module == "archive":
            if _columns(target, "search_fts"):
                for entity_table, item_column, entity_kinds in (
                    ("videos", "video_id", ("video", "subtitle")),
                    ("dynamics", "dynamic_id", ("dynamic",)),
                    ("articles", "cv_id", ("article",)),
                ):
                    if not _columns(source, entity_table):
                        continue
                    for group, item_id in source.execute(f'SELECT target_id,{item_column} FROM {entity_table}'):
                        if groups and group not in groups:
                            continue
                        for entity_kind in entity_kinds:
                            target.execute("DELETE FROM search_fts WHERE target_id=? AND kind=? AND item_id=?", (group, entity_kind, item_id))
            carriers = _comment_carriers(changes)
            if not carriers:
                carriers = set(source.execute("SELECT DISTINCT target_id,carrier_kind,oid FROM comments"))
            for group, kind, oid in carriers:
                if groups and group not in groups:
                    continue
                # Remove comment search rows by their old comment IDs, including removed comments.
                if _columns(target, "search_fts"):
                    prefix = f"{kind}:{oid}:"
                    target.execute("DELETE FROM search_fts WHERE target_id=? AND kind IN ('comment','comments') AND substr(item_id,1,?)=?", (group, len(prefix), prefix))
                target.execute("DELETE FROM comments WHERE target_id=? AND carrier_kind=? AND oid=?", (group, kind, oid))
        keys = {"media_items": ("source_group", "video_id"),
                "polished_documents": ("source_group", "video_id"),
                "videos": ("target_id", "video_id"),
                "dynamics": ("target_id", "dynamic_id"), "articles": ("target_id", "cv_id"),
                "comments": ("target_id", "carrier_kind", "oid", "rpid"), "profiles": ("target_id",),
                "favorites": ("target_id", "media_id"), "favorite_items": ("target_id", "media_id", "bvid"),
                "search_fts": ("target_id", "kind", "item_id")}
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
            identity = keys.get(table, tuple(columns))
            for row in rows:
                where = " AND ".join(f'"{c}" IS ?' for c in identity)
                target.execute(f'DELETE FROM "{table}" WHERE {where}', tuple(row[columns.index(c)] for c in identity))
                target.execute(f'INSERT INTO "{table}"({",".join(columns)}) VALUES ({",".join("?" for _ in columns)})', row)
            counts.append(f"{table}={len(rows)}")
        target.commit()
        return f"Merged delta DB -> {base_path.name} ({', '.join(counts)})"
    except BaseException:
        if target is not None:
            target.rollback()
        raise
    finally:
        if target is not None:
            target.close()
        source.close()


def validate_asset_paths(paths, asset, release_type):
    module, group = asset["module"], asset["group"]
    if asset.get("kind") == "sqlite-db":
        expected = main_database_path(Path(), module).as_posix()
        if release_type == "delta":
            good = lambda p: p.startswith("data/db/deltas/") and p.endswith(".db")
        else:
            good = lambda p: p == expected
    elif module == "asr":
        good = lambda p: p.startswith(f"data/transcripts/{group}/")
    elif module == "polished":
        good = lambda p: p.startswith(f"data/polished/{group}/")
    else:
        platform = "bilibili" if group == "bili_23191782" else "youtube"
        good = lambda p: p.startswith(f"data/archive/{platform}/{group}/")
    for path in paths:
        if not good(path):
            raise ValueError(f"Asset {asset['name']} does not own path {path}")


def verify_file(path: Path, expected_sha256: str) -> None:
    actual = sha256_file(path)
    if actual.lower() != expected_sha256.lower():
        raise RuntimeError(
            f"SHA-256 mismatch for {path.name}: expected {expected_sha256}, got {actual}"
        )


def load_restore_state(path):
    state = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {"schema_version": 1, "releases": {}}
    if not isinstance(state, dict) or state.get("schema_version") != 1 or not isinstance(state.get("releases"), dict):
        raise ValueError("Unsupported restore state schema")
    def scope_valid(scope):
        return (isinstance(scope, dict) and scope.get("preset") in ("light", "media", "raw", "full", "db")
                and isinstance(scope.get("groups"), list) and all(isinstance(g, str) for g in scope["groups"]) and set(scope["groups"]).issubset({"bili_23191782", "yt_wujixuanshi"})
                and isinstance(scope.get("tiers"), list) and all(isinstance(t, str) for t in scope["tiers"]) and set(scope["tiers"]).issubset({"light", "images", "raw", "full", "db"}))
    for tag, record in state["releases"].items():
        if not isinstance(record, dict) or not re.fullmatch(r"[a-zA-Z0-9._-]+", tag):
            raise ValueError("Invalid restore state release")
        if not re.fullmatch(r"[a-f0-9]{64}", str(record.get("manifest_sha256", ""))):
            raise ValueError("Invalid restore state manifest digest")
        if record.get("db_schema_version") != 1 or not isinstance(record.get("scopes"), list) or not all(scope_valid(scope) for scope in record["scopes"]):
            raise ValueError("Invalid restore state scope/schema")
        if not isinstance(record.get("assets"), dict) or not all(re.fullmatch(r"[a-f0-9]{64}", str(v)) for v in record["assets"].values()):
            raise ValueError("Invalid restore state assets")
        files = record.get("files", [])
        if not isinstance(files, list) or any(not isinstance(rel, str) or not rel.startswith("data/") or '\\' in rel or ':' in rel or '..' in rel.split('/') for rel in files):
            raise ValueError("Invalid restore state file paths")
    pending = state.get("in_progress")
    if pending is not None and (not isinstance(pending, dict) or pending.get("step") not in ("prepare", "apply")
        or not re.fullmatch(r"[a-zA-Z0-9._-]+", str(pending.get("tag", "")))
        or not re.fullmatch(r"[a-f0-9]{64}", str(pending.get("manifest_sha256", ""))) or not scope_valid(pending.get("scope"))):
        raise ValueError("Invalid in-progress restore state")
    return state


def invalidate_descendants(state, tag):
    invalidated = {tag}
    while True:
        descendants = {t for t, record in state["releases"].items() if record.get("parent_tag") in invalidated}
        if descendants.issubset(invalidated):
            break
        invalidated.update(descendants)
    for stale in invalidated:
        state["releases"].pop(stale, None)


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
    """Restore one version while serializing all destination state and content access."""
    with restore_to_destination(dest_dir, list_only=list_only) as destination:
        return _restore_single_release_locked(
            repo=repo, tag=tag, work_dir=work_dir, dest_dir=destination,
            preset=preset, groups=groups, modules=modules, tiers=tiers,
            online=online, skip_verify=skip_verify, list_only=list_only,
        )


def _restore_single_release_locked(
    *, repo: str, tag: str, work_dir: Path, dest_dir: Path, preset: str,
    groups: list[str] | None, modules: list[str] | None, tiers: list[str] | None,
    online: bool, skip_verify: bool, list_only: bool,
) -> RestoreResult:
    """Internal implementation; callers must hold the destination lock unless listing."""
    if groups and not set(groups).issubset({"bili_23191782", "yt_wujixuanshi"}):
        raise ValueError("Unknown creator group")
    base_url = (
        f"https://github.com/{repo}/releases/download/{tag}" if online else None
    )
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
    entry = RELEASE_ENTRIES.get(tag, {})
    if manifest.get("schema_version") == 2:
        for key in ("base_tag", "parent_tag", "sequence"):
            if key in entry and manifest.get(key) != entry[key]:
                raise ValueError(f"Manifest/index mismatch: {key}")
    assets = select_assets(manifest, preset, groups, modules, tiers)
    if not assets:
        print(
            f"No assets matched in {tag} for preset='{preset}'"
            + (f", tiers={tiers}" if tiers else "")
            + ".",
            file=sys.stderr,
        )
        if list_only:
            return RestoreResult(0, 0, "listed")
        # Truly empty deltas still advance a dependency scope. A selection that
        # merely filtered out existing assets has applied nothing.
        if manifest.get("assets") or manifest.get("release_type") != "delta":
            return RestoreResult(0, 0, "no_match")

    total_dl = sum(a["archive_bytes"] for a in assets)
    total_raw = sum(a["raw_bytes"] for a in assets)
    print(
        f"[{manifest.get('tag', tag)}] Matched {len(assets)} asset(s) for "
        f"preset='{preset}' (archive={format_size(total_dl)}, extracted={format_size(total_raw)}):"
    )
    for a in assets:
        print(
            f"  - {a['name']} [{a.get('tier', '-')}/{a.get('kind', '-')}] "
            f"({format_size(a['archive_bytes'])}, {a['files']:,} files)"
        )

    if list_only:
        dependency = manifest.get("parent_tag") or entry.get("parent_tag") or manifest.get("base_tag")
        print(f"    dependency={dependency or '-'}; manifest_sha256={sha256_file(manifest_path)}")
        return RestoreResult(len(assets), 0, "listed")

    state_path = dest_dir / ".weimingzi-restore.json"
    state = load_restore_state(state_path)
    scope = {"preset": preset, "groups": sorted(groups or ["bili_23191782", "yt_wujixuanshi"]),
             "tiers": sorted(tiers or {"light": ["light"], "media": ["light", "images"], "raw": ["light", "raw", "full"], "full": ["light", "images", "raw", "full"], "db": ["db"]}[preset])}
    if (any(a.get("kind") == "sqlite-db" for a in assets) or "light" in scope["tiers"]) and "db" not in scope["tiers"]:
        scope["tiers"].append("db")
        scope["tiers"].sort()
    digest = sha256_file(manifest_path)
    prior = state["releases"].get(actual_tag, {})
    if prior and prior.get("manifest_sha256") != digest:
        raise ValueError("Restore manifest differs from recorded immutable release")
    pending = state.get("in_progress")
    if pending and (pending["tag"] != actual_tag or pending["scope"] != scope or pending["manifest_sha256"] != digest):
        raise RuntimeError(f"Resume interrupted release {pending['tag']} with the same preset/groups/tiers before another restore")
    dependency = manifest.get("parent_tag") or entry.get("parent_tag") or manifest.get("base_tag")
    standalone = False
    if manifest.get("release_type") == "delta":
        parent = state["releases"].get(dependency, {})
        if parent:
            expected_base = manifest.get("base_tag") or entry.get("base_tag")
            parent_base = parent.get("base_tag") or dependency
            if expected_base and parent_base != expected_base:
                raise ValueError("Delta parent belongs to another base")
            expected_sequence = manifest.get("sequence") or entry.get("sequence")
            if expected_sequence is not None and expected_sequence != parent.get("sequence", 0) + 1:
                raise ValueError("Delta sequence does not follow local parent")
        pin = MANIFEST_PINS.get(dependency)
        if pin and parent and parent.get("manifest_sha256") != pin:
            raise ValueError("Parent state manifest digest differs from release index")
        if parent and any(not (dest_dir / rel).is_file() for rel in parent.get("files", [])):
            raise RuntimeError("Parent restore files missing; restore the matching baseline and replay its delta chain in order")
        covered = any(set(scope["groups"]).issubset(prior["groups"]) and set(scope["tiers"]).issubset(prior["tiers"])
                      for prior in parent.get("scopes", []))
        if not dependency or not covered:
            plan = f"Required restore plan: base={manifest.get('base_tag', 'unknown')}, parent={dependency or 'unknown'}; use matching preset/groups"
            if online:
                raise RuntimeError(plan)
            standalone = True
            print(f"[WARN] {plan}. Only saving delta; incomplete restore.", file=sys.stderr)
    changes = []
    if manifest.get("changes"):
        meta = manifest["changes"]
        change_path = work_dir / meta["name"]
        if online and not change_path.is_file():
            download_file(f"{base_url}/{meta['name']}", change_path)
        verify_file(change_path, meta["sha256"])
        changes = [json.loads(line) for line in change_path.read_text(encoding="utf-8").splitlines() if line.strip()]
    state["in_progress"] = {"tag": actual_tag, "manifest_sha256": sha256_file(manifest_path), "scope": scope, "step": "prepare"}
    atomic_write_json(state_path, state)
    total_files = 0
    # Every archive is checked and staged before any content is promoted.
    with tempfile.TemporaryDirectory(prefix=".wmz-stage-", dir=dest_dir) as staging:
        stage_root = Path(staging)
        staged = []
        for idx, asset in enumerate(assets, 1):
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
            asset_stage = stage_root / str(idx)
            asset_stage.mkdir()
            cnt, paths = safe_extract_tar_gz(arc_path, asset_stage)
            validate_asset_paths(paths, asset, manifest.get("release_type", "base"))
            if asset.get("kind") == "sqlite-db":
                for rel in paths:
                    validate_sqlite(asset_stage / rel, asset["module"], manifest.get("db_schema_version", 1))
            staged.append((asset, asset_stage, paths))
            total_files += cnt
        if manifest.get("release_type") == "delta" and not standalone:
            for module in {asset["module"] for asset, _, paths in staged
                           if asset.get("kind") == "sqlite-db" and paths}:
                require_main_database(dest_dir, module, manifest.get("db_schema_version", 1))
        state["in_progress"]["step"] = "apply"
        # Persist invalidation before the first file replacement, including interrupted replays.
        invalidate_descendants(state, actual_tag)
        atomic_write_json(state_path, state)
        for asset, asset_stage, paths in staged:
            for rel in paths:
                destination = dest_dir / rel
                # Reject existing destination symlink escapes as well as archive traversal.
                if dest_dir.resolve() not in destination.resolve().parents:
                    raise ValueError(f"Destination escapes root: {rel}")
                resolved_rel = destination.resolve().relative_to(dest_dir.resolve()).as_posix()
                validate_asset_paths([resolved_rel], asset, manifest.get("release_type", "base"))
                destination.parent.mkdir(parents=True, exist_ok=True)
                os.replace(asset_stage / rel, destination)
                if manifest.get("release_type") == "delta" and asset.get("kind") == "sqlite-db" and not standalone:
                    print(merge_delta_sqlite_db(rel, dest_dir, asset["module"], changes, groups))
    if not standalone:
        previous = prior
        scopes = previous.get("scopes", [])
        if scope not in scopes:
            scopes.append(scope)
        state["releases"][actual_tag] = {"manifest_sha256": sha256_file(manifest_path), "scopes": scopes,
            "assets": {**previous.get("assets", {}), **{a["name"]: a["sha256"] for a in assets}},
            "files": sorted(set(previous.get("files", [])) | {rel for _, _, paths in staged for rel in paths}),
            "sequence": manifest.get("sequence", entry.get("sequence", 1 if dependency else 0)),
            "db_schema_version": manifest.get("db_schema_version", 1), "base_tag": manifest.get("base_tag"), "parent_tag": dependency}
    state.pop("in_progress", None)
    atomic_write_json(state_path, state)

    return RestoreResult(len(assets), total_files, "saved_only" if standalone else "applied")


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Download, verify, and restore weimingzi_archive release assets."
    )
    parser.add_argument(
        "--module",
        "--modules",
        dest="modules",
        nargs="+",
        choices=("all", "asr", "archive", "polished"),
        default=None,
        help="Pipeline module(s) to restore: all (default), asr, archive, polished.",
    )
    parser.add_argument(
        "--tag",
        default="latest",
        help=(
            "Specific release tag (e.g. asr-base-2017.12.14-2026.07.17, "
            "archive-delta-2026.11.24-2026.11.27) or 'latest' "
            "(uses GH_TOKEN/GITHUB_TOKEN if set). Ignored if --src-dir is set."
        ),
    )
    parser.add_argument(
        "--repo",
        default=DEFAULT_REPO,
        help=f"GitHub repository (default: {DEFAULT_REPO})",
    )
    parser.add_argument(
        "--src-dir",
        type=Path,
        default=None,
        help="Restore offline from a local directory containing downloaded release files.",
    )
    parser.add_argument(
        "--dest",
        type=Path,
        default=REPO_ROOT,
        help=f"Destination root directory (default: {REPO_ROOT})",
    )
    parser.add_argument(
        "--preset",
        choices=("light", "media", "raw", "full", "db"),
        default="light",
        help=(
            "light: core text/md + db (default); "
            "media: light + images/covers; "
            "raw: light + raw JSON & platform .srt / word-level JSON; "
            "full: all assets; "
            "db: SQLite database(s) only"
        ),
    )
    parser.add_argument(
        "--tiers",
        nargs="+",
        choices=("light", "images", "raw", "full"),
        default=None,
        help="Optional explicit tier filter (overrides --preset tier selection, e.g. --tiers images).",
    )
    parser.add_argument(
        "--groups",
        nargs="+",
        help="Optional group filter, e.g. bili_23191782 yt_wujixuanshi",
    )
    parser.add_argument(
        "--cache-dir",
        type=Path,
        default=None,
        help="Keep downloaded release files in this directory instead of a temporary directory.",
    )
    parser.add_argument(
        "--skip-verify",
        action="store_true",
        help="Skip SHA-256 checksum verification (not recommended).",
    )
    parser.add_argument(
        "--no-deltas",
        action="store_true",
        help="In '--tag latest' mode, restore only base full snapshots and skip incremental delta releases.",
    )
    parser.add_argument(
        "--list",
        action="store_true",
        help="Only list matching assets and sizes without downloading/extracting archives.",
    )

    args = parser.parse_args()
    dest_dir: Path = args.dest.resolve()

    # Normalize requested modules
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

        # Online mode: resolve release tag(s)
        if args.tag == "latest":
            targets = resolve_latest_tags_by_module(
                args.repo,
                requested_modules,
                include_deltas=not args.no_deltas,
            )
        else:
            targets = [(None, args.tag)]

        if args.cache_dir is not None:
            base_cache = args.cache_dir
            base_cache.mkdir(parents=True, exist_ok=True)
        else:
            tmp_ctx = tempfile.TemporaryDirectory(prefix="wmz_restore_")
            base_cache = Path(tmp_ctx.name)

        with restore_to_destination(dest_dir, list_only=args.list) as dest_dir:
            if args.tag == "latest" and not args.list:
                pending = load_restore_state(dest_dir / ".weimingzi-restore.json").get("in_progress")
                if pending:
                    positions = [i for i, (_, t) in enumerate(targets) if t == pending["tag"]]
                    if not positions:
                        raise RuntimeError(f"Interrupted release {pending['tag']} is outside current index; resume it with --tag")
                    targets = targets[positions[0]:]

            # Resolve and validate all control metadata before modifying destination data.
            for _, target_tag in targets:
                control_dir = base_cache / target_tag
                control_dir.mkdir(parents=True, exist_ok=True)
                control_path = control_dir / "MANIFEST.json"
                if not control_path.is_file():
                    download_file(f"https://github.com/{args.repo}/releases/download/{target_tag}/MANIFEST.json", control_path)
                if target_tag in MANIFEST_PINS:
                    verify_file(control_path, MANIFEST_PINS[target_tag])
                control = validate_manifest(json.loads(control_path.read_text(encoding="utf-8")))
                if control["tag"] != target_tag:
                    raise ValueError("Manifest tag mismatch")
                for key in ("base_tag", "parent_tag", "sequence"):
                    expected = RELEASE_ENTRIES.get(target_tag, {}).get(key)
                    if control.get("schema_version") == 2 and expected is not None and control.get(key) != expected:
                        raise ValueError(f"Manifest/index mismatch for {target_tag}: {key}")

            total_archives = 0
            total_files = 0
            applied = False
            for mod_hint, tag in targets:
                work_dir = base_cache / tag
                mod_filter = [mod_hint] if mod_hint else explicit_module_filter
                result = _restore_single_release_locked(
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
        print(
            f"HTTP error {e.code} while accessing GitHub Releases: {e.url}",
            file=sys.stderr,
        )
        return 1
    except (ValueError, RuntimeError, OSError, sqlite3.Error) as exc:
        print(f"Restore failed: {exc}", file=sys.stderr)
        return 1
    finally:
        if tmp_ctx is not None:
            tmp_ctx.cleanup()


if __name__ == "__main__":
    raise SystemExit(main())
