#!/usr/bin/env python3
"""Download, verify, and restore release assets for weimingzi_archive.

Pure Python 3.10+ standard library implementation.
Supports base + incremental delta releases across `asr`, `archive`, and `polished`,
automatic latest-tag chain resolution via `catalog/releases.json` (with Releases API
fallback), HTTP Range resume with retry/backoff, SHA-256 verification, safe tar
extraction, transactional SQLite delta merge, and offline `--src-dir` mode.
"""
from __future__ import annotations

import argparse
import base64
import hashlib
import http.client
import json
import os
import re
import sqlite3
import stat
import sys
import tarfile
import tempfile
import time
import urllib.error
import urllib.request
from contextlib import ExitStack, closing, nullcontext
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Literal

from archive_schema import COMMENT_FTS, PARENTS
from archive_common import (
    checked_schema, exclusive_lock, jsonl_records, GROUPS, GROUP_PLATFORMS, KNOWN_MODULES,
    atomic_write_json,
    format_size,
    load_release_index, parse_checksums,
    sha256_file, stream_fingerprint,
    validate_manifest, validate_release_chain,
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

MODULE_BASE_PREFIXES = {name: (f"{name}-base-", f"{name}-v") for name in KNOWN_MODULES}
MODULE_DELTA_PREFIX = {name: f"{name}-delta-" for name in KNOWN_MODULES}
STATE_VERSION = 2
PRESETS = {
    "light": {"light"}, "media": {"light", "images"}, "raw": {"light", "raw", "full"},
    "full": {"light", "images", "raw", "full"}, "db": {"db"},
}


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
    if not isinstance(state, dict) or not isinstance(state.get("releases"), dict) or not isinstance(state.get("payloads", {}), dict):
        raise ValueError(f"Invalid restore state file: {path}")
    version = state.get("schema_version", 1)
    if type(version) is not int or version not in (1, STATE_VERSION):
        raise ValueError(f"Unsupported restore state schema: {version}")
    plans = state.get("pending_cleanup", {})
    if not isinstance(plans, dict):
        raise ValueError("Invalid pending cleanup")
    for stream, plan in plans.items():
        if (stream not in KNOWN_MODULES or not isinstance(plan, dict)
                or not isinstance(plan.get("tag"), str) or not plan["tag"].startswith(stream + "-")
                or not isinstance(plan.get("manifest_sha256"), str)
                or not isinstance(plan.get("groups"), list) or not set(plan["groups"]).issubset(GROUPS)
                or not isinstance(plan.get("files"), dict)
                or not all(cleanup_owned(Path(name), stream, plan["groups"]) for name in plan["files"])):
            raise ValueError("Invalid pending cleanup plan")
    return state


def save_restore_state(path: Path, state: dict) -> None:
    state["schema_version"] = STATE_VERSION
    atomic_write_json(path, state)


def _github_token() -> str | None:
    token = (os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN") or "").strip()
    return token or None


def _retry(operation, label, retries, partial=None):
    def size():
        return partial.stat().st_size if partial and partial.exists() else 0

    high_water = failures = 0
    while True:
        offset = size()
        try:
            return operation(offset)
        except (OSError, http.client.HTTPException) as exc:
            code = getattr(exc, "code", None)
            headers = getattr(exc, "headers", None) or {}
            if partial is None and code == 403 and (
                headers.get("X-RateLimit-Remaining") == "0" or "rate limit" in str(exc.reason).lower()
            ):
                raise RuntimeError(f"GitHub API rate limit exceeded (HTTP 403) {label}. "
                                   "Set GH_TOKEN/GITHUB_TOKEN or pass --tag directly.") from exc
            restart = code == 416 and offset
            if restart:
                partial.unlink(missing_ok=True)
            elif code and 400 <= code < 500 and code != 429:
                raise
            # Count only new bytes, even across repeated 416 restarts.
            current = size()
            if current > max(high_water, offset):
                high_water, failures = current, 0
                time.sleep(DOWNLOAD_RESUME_DELAY_SEC)
                continue
            failures += 1
            if failures >= retries:
                raise
            if not restart:
                try:
                    wait = max(1, min(float(headers.get("Retry-After", "")), 60))
                except (ValueError, TypeError):
                    wait = min(2**failures, 15)
                print(f"    Retry {failures}/{retries - 1} {label} after {wait:g}s ({exc})", file=sys.stderr)
                time.sleep(wait)


def fetch_json_with_retry(url: str) -> object:
    headers = {"User-Agent": USER_AGENT, "Accept": "application/vnd.github+json"}
    token = _github_token()
    if token and url.startswith("https://api.github.com/"):
        headers["Authorization"] = f"Bearer {token}"

    def fetch(_):
        with urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=30) as resp:
            return json.loads(resp.read().decode("utf-8"))
    return _retry(fetch, f"fetching {url}", DOWNLOAD_RETRIES)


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
            if manifest["tag"] != tag:
                raise RuntimeError(f"Manifest tag mismatch for {tag}")
            if not manifest.get("base_tag"):
                raise RuntimeError(f"Legacy delta {tag} lacks base_tag; pass --tag explicitly")
            if manifest["base_tag"] != base:
                continue
            if not manifest.get("parent_tag"):
                # A single unsequenced v1 can start a chain only when every
                # successor explicitly confirms the preceding tag and sequence.
                if manifest.get("schema_version", 1) != 1 or "sequence" in manifest:
                    raise RuntimeError(f"Incomplete delta dependency at {tag}")
                manifest = dict(manifest, parent_tag=base, sequence=1)
            if type(manifest.get("sequence")) is not int:
                raise RuntimeError(f"Missing delta sequence at {tag}")
            candidates.append(manifest)
        previous = base
        for position, manifest in enumerate(sorted(candidates, key=lambda m: m["sequence"]), 1):
            if manifest["parent_tag"] != previous or manifest["sequence"] != position:
                raise RuntimeError(f"Broken delta dependency at {manifest['tag']}")
            previous = manifest["tag"]
            resolved.append((module, previous))
            RELEASE_ENTRIES[previous] = manifest
    return resolved


def download_file(url: str, dest: Path, retries: int = DOWNLOAD_RETRIES) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_suffix(dest.suffix + ".part")

    def download(offset):
        headers = {"User-Agent": USER_AGENT}
        if offset:
            headers["Range"] = f"bytes={offset}-"
        with urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=DOWNLOAD_TIMEOUT_SEC) as resp:
            length = resp.headers.get("Content-Length")
            if length is not None and not re.fullmatch("[0-9]{1,19}", length.strip()):
                raise OSError("Invalid Content-Length")
            total = limit = int(length) if length is not None else None
            if getattr(resp, "status", 200) == 206:
                span = resp.headers.get("Content-Range", "")
                match = re.fullmatch(r"bytes ([0-9]{1,19})-([0-9]{1,19})/([0-9]{1,19})", span.strip(), re.I)
                if not match:
                    raise OSError(f"Invalid Content-Range: {span}")
                start, end, total = map(int, match.groups())
                if start != offset or not start <= end < total or limit not in (None, end - start + 1):
                    raise OSError(f"Inconsistent Content-Range: {span}")
                limit = end + 1
            else:
                offset = 0
            with tmp.open("ab" if offset else "wb") as fh:
                while chunk := resp.read(DOWNLOAD_CHUNK_BYTES):
                    offset += len(chunk)
                    if limit is not None and offset > limit:
                        raise OSError("Download exceeds declared response length")
                    fh.write(chunk)
            if total is not None and offset != total:
                raise OSError(f"Incomplete download ({offset}/{total} bytes)")
        os.replace(tmp, dest)

    _retry(download, f"downloading {dest.name}", retries, tmp)


def verify_file(path: Path, expected_sha256: str, *, digest=None) -> None:
    actual = digest or sha256_file(path)
    if actual.lower() != expected_sha256.lower():
        raise RuntimeError(f"SHA-256 mismatch for {path.name}: expected {expected_sha256}, got {actual}")


def select_assets(
    manifest: dict,
    preset: str,
    groups: list[str] | None,
    modules: list[str] | None,
    tiers: list[str] | None = None,
) -> list[dict]:
    if tiers is None and preset not in PRESETS:
        raise ValueError(f"Unknown preset: {preset}")
    allowed = set(tiers) if tiers is not None else PRESETS[preset]
    return [a for a in manifest.get("assets", [])
            if (not modules or a.get("module") in modules)
            and (not groups or a.get("group") == "_meta" or a.get("group") in groups)
            and (a.get("tier", "light") in allowed or ("db" in allowed and a.get("kind") == "sqlite-db"))]


def restore_scope(preset, tiers=None):
    selected = PRESETS.get(preset, set()) if tiers is None else set(tiers)
    return selected | ({"db"} if "light" in selected else set())


def check_write_target(path: Path) -> bool:
    """Reject aliases and report whether a regular file already exists."""
    if path.resolve() != path:
        raise RuntimeError(f"Linked restore target: {path}")
    try:
        info = path.lstat()
    except FileNotFoundError:
        return False
    if stat.S_ISLNK(info.st_mode) or (stat.S_ISREG(info.st_mode) and info.st_nlink > 1):
        raise RuntimeError(f"Linked restore target: {path}")
    return stat.S_ISREG(info.st_mode)


def asset_owns_path(asset, name, delta):
    module, group = asset["module"], asset["group"]
    if asset["kind"] == "sqlite-db":
        if delta:
            return name.startswith("data/db/deltas/") and name.endswith(".db")
        return name == main_database_path(Path(), module).as_posix()
    if group not in GROUPS:
        return False
    folder = {"asr": "transcripts", "polished": "polished", "archive": "archive/" + GROUP_PLATFORMS[group]}
    return name.startswith(f"data/{folder[module]}/{group}/")


def checked_members(tf, root, asset=None, delta=False):
    paths = []
    for member in tf.getmembers():
        name = member.name.replace("\\", "/")
        if not (member.isfile() or member.isdir()):
            raise RuntimeError(f"Unsafe link/device member '{name}' in {tf.name}")
        if name.startswith("/") or ":" in name or ".." in name.split("/"):
            raise RuntimeError(f"Path traversal detected for member '{name}' in {tf.name}")
        check_write_target(root / name)
        if member.isfile():
            if asset and not asset_owns_path(asset, name, delta):
                raise ValueError(f"Asset {asset['name']} does not own path {name}")
            paths.append(name)
    return paths


def safe_extract_tar_gz(archive_path: Path, dest_dir: Path, *, prepared=None) -> tuple[int, list[str]]:
    root = dest_dir.resolve()
    with ExitStack() as resources:
        if prepared is None:
            tf = resources.enter_context(tarfile.open(archive_path, "r:gz"))
            paths = checked_members(tf, root)
        else:
            tf, paths = prepared
        options = {"filter": "data"} if sys.version_info >= (3, 12) else {}
        tf.extractall(path=root, **options)
        return len(paths), paths


def _columns(connection: sqlite3.Connection, table: str, schema="main") -> list[str]:
    return [row[1] for row in connection.execute(f'PRAGMA {schema}.table_info("{table}")')]


def validate_sqlite(path: Path, module: str, db_schema_version: int = 1) -> None:
    if db_schema_version not in ((1, 2, 3) if module == "archive" else (1, 2)):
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
        schema = checked_schema(con)
        for table, columns in required.items():
            if not columns.issubset(schema.get(table, ())):
                raise ValueError(f"Unsupported database schema: {table}")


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
    path = main_database_path(dest_dir.resolve(), module)
    if not check_write_target(path):
        raise RuntimeError(f"Required main database missing: {path}; restore the matching baseline first")
    validate_sqlite(path, module, db_schema_version)
    return path


MERGE_TABLES = {
    "asr": {"media_items": "source_group,video_id"},
    "polished": {"polished_documents": "source_group,video_id"},
    "archive": {
        "profiles": "target_id", "profile_snapshots": "target_id,fetched_at",
        **{table: f"target_id,{key}" for table, (_, key, _) in PARENTS.items()},
        "comments": "target_id,carrier_kind,oid,rpid", "favorites": "target_id,media_id",
        "favorite_items": "target_id,media_id,bvid", "search_fts": None,
    },
}
FILE_COLUMNS = {"media_items": ("txt_path", "srt_path", "json_path"),
                "polished_documents": ("polished_md_path",)}


def clear_archive_carriers(db, changes, groups):
    carriers = _comment_carriers(changes) or set(
        db.execute("SELECT DISTINCT target_id,carrier_kind,oid FROM incoming.comments"))
    if groups:
        carriers = {key for key in carriers if key[0] in groups}
    db.executemany("DELETE FROM main.comments WHERE target_id=? AND carrier_kind=? AND oid=?", carriers)
    if not _columns(db, "search_fts"):
        return

    # Include incoming exact keys in the same scan that removes stale subtitles
    # and emptied comment threads. Identity columns are unindexed in FTS5.
    documents, ambiguous = set(), set()
    if _columns(db, "search_fts", "incoming"):
        documents.update(row for row in db.execute("SELECT target_id,kind,item_id FROM incoming.search_fts")
                         if not groups or row[0] in groups)
    for table, (kind, column, _) in PARENTS.items():
        if _columns(db, table, "incoming"):
            for group, key in db.execute(f"SELECT target_id,{column} FROM incoming.{table}"):
                if not groups or group in groups:
                    documents.add((group, kind, key))
                    if kind == "video":
                        documents.add((group, "subtitle", key))
    prefixes = {(group, f"{kind}:{oid}") for group, kind, oid in carriers}

    def replaced(group, kind, item):
        exact = (group, kind, item) in documents
        if kind not in ("comment", "comments") or not isinstance(item, str):
            return exact
        if item.count(":") == 2:
            return exact or (group, item.rpartition(":")[0]) in prefixes
        if exact or any((group, item[:i]) in prefixes for i, ch in enumerate(item) if ch == ":"):
            ambiguous.add((group, item))
            return True
        return False

    if documents or prefixes:
        db.create_function("replaced", 3, replaced)
        db.execute("DELETE FROM main.search_fts WHERE replaced(target_id,kind,item_id)")
    return ambiguous


def repair_comment_keys(db, keys):
    # Distinct (oid, rpid) pairs can encode the same item_id. Derive every hit
    # for those keys from the merged rows, including duplicate bodies.
    db.execute("CREATE TEMP TABLE affected(g TEXT, item TEXT, PRIMARY KEY(g,item)) WITHOUT ROWID")
    db.executemany("INSERT INTO affected VALUES (?,?)", keys)
    db.execute("""DELETE FROM main.search_fts WHERE kind IN ('comment','comments')
                  AND (target_id,item_id) IN (SELECT * FROM affected)""")
    projection = ",".join(COMMENT_FTS[c] for c in _columns(db, "search_fts"))
    db.execute(f"""INSERT INTO main.search_fts SELECT {projection} FROM main.comments
                   WHERE (target_id,{COMMENT_FTS['item_id']}) IN (SELECT * FROM affected)""")


def file_references(db, table, columns, where="", params=()):
    for row in db.execute(f'SELECT {columns} FROM main."{table}" {where}', params):
        for value in row:
            if value:
                yield Path(str(value).replace("\\", "/"))


def cleanup_owned(relative, stream, groups):
    folder = {"asr": "transcripts", "polished": "polished"}.get(stream)
    parts = relative.parts
    if stream == "archive":
        return (len(parts) >= 5 and parts[:2] == ("data", "archive")
                and parts[3] in groups and GROUP_PLATFORMS.get(parts[3]) == parts[2]
                and ".." not in parts and ":" not in str(relative))
    return (folder and len(parts) >= 4 and parts[:2] == ("data", folder)
            and parts[2] in GROUPS and parts[2] in groups
            and ".." not in parts and ":" not in str(relative)
            and relative.suffix.lower() in {".txt", ".srt", ".json", ".md"})


def restrict_database(path, module, groups):
    if not groups or set(groups) == set(GROUPS):
        return
    if not set(groups).issubset(GROUPS):
        raise ValueError("Unknown group")
    with closing(sqlite3.connect(path)) as db, db:
        for table in MERGE_TABLES[module]:
            key = "target_id" if module == "archive" else "source_group"
            if key in _columns(db, table):
                db.execute(f'DELETE FROM "{table}" WHERE {key} IS NULL OR {key} NOT IN ({",".join("?" for _ in groups)})', groups)


def finish_cleanup(state_path, state, stream):
    """A published restore state no longer requires these files. Deletion is retryable."""
    pending = state["pending_cleanup"][stream]
    release = state["releases"][pending["tag"]]
    if (release["manifest_sha256"] != pending["manifest_sha256"]
            or release["groups"] != pending["groups"]):
        raise ValueError("Invalid cleanup release")
    root = state_path.parent
    files = pending["files"]
    targets = {Path(name) for name in files}
    for parts in state["payloads"].values():
        for _, _, names in parts:
            if not targets.isdisjoint(map(Path, names)):
                raise RuntimeError("Cleanup target still referenced by restore inventory")
    if stream == "archive":
        # Archive attachments can also be referenced in JSON or Markdown.
        # Only retire files absent from the complete incoming inventory.
        if not pending.get("rebuild"):
            raise ValueError("Invalid archive cleanup")
    db_path = require_main_database(root, stream, release.get("db_schema_version", 1))
    table = next(iter(MERGE_TABLES[stream]))
    with closing(sqlite3.connect(db_path.as_uri() + "?mode=ro", uri=True)) as db:
        available = _columns(db, table)
        columns = ",".join(c for c in FILE_COLUMNS[table] if c in available)
        if columns and not targets.isdisjoint(file_references(db, table, columns)):
            raise RuntimeError("Cleanup target still referenced by database")
    for name, expected in files.items():
        path = root / name
        if check_write_target(path):
            if sha256_file(path) != expected:
                raise RuntimeError(f"Modified cleanup target: {name}")
            path.unlink(missing_ok=True)
        state.get("file_digests", {}).pop(name, None)
    del state["pending_cleanup"][stream]
    if not state["pending_cleanup"]:
        del state["pending_cleanup"]
    save_restore_state(state_path, state)


def merge_delta_sqlite_db(
    delta_rel: str,
    dest_dir: Path,
    module: str,
    changes: list[dict] | None = None,
    groups: list[str] | None = None,
    db_schema_version: int = 1,
    *, prepare_cleanup=None,
) -> str:
    """Apply an entire DB delta in one transaction; errors roll back cleanly."""
    delta_path = dest_dir / delta_rel
    validate_sqlite(delta_path, module, db_schema_version)
    base_path = require_main_database(dest_dir, module, db_schema_version)
    counts = []
    obsolete = set()
    with closing(sqlite3.connect(base_path.as_uri() + "?mode=rw", uri=True)) as db:
        db.execute("ATTACH DATABASE ? AS incoming", (delta_path.resolve().as_uri() + "?mode=ro",))
        db.execute("BEGIN IMMEDIATE")
        preserve_likes = False
        if module == "archive":
            columns = set(_columns(db, "comments", "incoming"))
            if "like_count" in columns and columns == set(_columns(db, "comments")):
                comparable = columns - {"id", "like_count", "fetched_at"}
                same = " AND ".join(f'a."{k}" IS b."{k}"' for k in sorted(comparable))
                db.execute(f"""CREATE TEMP TABLE saved_likes AS
                    SELECT b.target_id,b.carrier_kind,b.oid,b.rpid,a.like_count
                    FROM incoming.comments b JOIN main.comments a ON {same}""")
                db.execute("CREATE INDEX temp.likes_key ON saved_likes(target_id,carrier_kind,oid,rpid)")
                preserve_likes = True
            for change in changes or ():
                if change.get("operation") != "remove":
                    continue
                group = change["group"]
                if groups and group not in groups:
                    continue
                if group not in GROUPS or change["entity_type"] not in ("favorite", "favorite_item"):
                    raise ValueError("Invalid removal")
                media = change["media_id"]
                if change["entity_type"] == "favorite":
                    db.execute("DELETE FROM favorites WHERE target_id=? AND media_id=?", (group, media))
                    db.execute("DELETE FROM favorite_items WHERE target_id=? AND media_id=?", (group, media))
                else:
                    db.execute("DELETE FROM favorite_items WHERE target_id=? AND media_id=? AND bvid=?",
                               (group, media, change["bvid"]))
        ambiguous = clear_archive_carriers(db, changes, groups) if module == "archive" else None
        for table, identity in MERGE_TABLES[module].items():
            columns = _columns(db, table, "incoming")
            if not columns:
                continue
            if set(columns) != set(_columns(db, table)):
                raise ValueError(f"Incompatible delta/base columns: {table}")
            names = ",".join('"' + c.replace('"', '""') + '"' for c in columns if c != "id")
            source = f'FROM incoming."{table}" NOT INDEXED'
            params = ()
            if groups:
                group_col = "source_group" if table in FILE_COLUMNS else "target_id"
                source += f" WHERE {group_col} IN ({','.join('?' for _ in groups)})"
                params = tuple(groups)
            # Even an empty INSERT ... SELECT can add a sqlite_sequence row.
            if not db.execute(f"SELECT 1 {source} LIMIT 1", params).fetchone():
                counts.append(f"{table}=0")
                continue
            paths = None
            if identity and set(identity.split(",")).issubset(columns):
                where = f"WHERE ({identity}) IN (SELECT {identity} {source})"
                paths = ",".join(c for c in FILE_COLUMNS.get(table, ()) if c in columns)
                if paths:
                    obsolete.update(file_references(db, table, paths, where, params))
                db.execute(f'DELETE FROM main."{table}" {where}', params)
            inserted = db.execute(f'INSERT OR REPLACE INTO main."{table}" ({names}) SELECT {names} {source}', params)
            counts.append(f"{table}={inserted.rowcount}")
            if paths and obsolete:
                obsolete.difference_update(file_references(db, table, paths))
        if preserve_likes:
            db.execute("""UPDATE main.comments AS c SET like_count=s.like_count FROM saved_likes s
                WHERE (c.target_id,c.carrier_kind,c.oid,c.rpid)=(s.target_id,s.carrier_kind,s.oid,s.rpid)""")
        if ambiguous:
            repair_comment_keys(db, ambiguous)
        # Once committed, replaying the SQL cannot recover the former paths.
        if obsolete and prepare_cleanup:
            prepare_cleanup(obsolete)
        db.commit()  # Closing an uncommitted connection rolls back the complete batch.

    summary = f"Merged delta DB -> {base_path.name} ({', '.join(counts)})"
    if prepare_cleanup:
        return summary
    # Direct SQL callers have no restore inventory or journal.
    root = dest_dir.resolve()
    owned = Path("data", "transcripts" if module == "asr" else "polished")
    for relative in sorted(obsolete):
        if relative.parent != Path("data") and owned not in relative.parents:
            continue
        path = root / relative
        if ".." not in relative.parts and path.resolve() == path and path.is_file():
            path.unlink(missing_ok=True)
    return summary


def restore_to_destination(dest_dir: Path):
    return exclusive_lock(Path(dest_dir).resolve() / ".weimingzi-restore.lock", "restore")


def restore_single_release(*, dest_dir: Path, list_only: bool, **options) -> RestoreResult:
    with nullcontext() if list_only else restore_to_destination(dest_dir):
        return _restore_single_release_locked(dest_dir=dest_dir, list_only=list_only, **options)


def _restore_single_release_locked(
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
    staged: bool = False, check_rows=None,
) -> RestoreResult:
    if groups and not set(groups).issubset(GROUPS):
        raise ValueError("Unknown creator group")
    dest_dir = Path(dest_dir).resolve()

    def local(name):
        path = work_dir / name
        if online and not path.is_file():
            download_file(f"https://github.com/{repo}/releases/download/{tag}/{name}", path)
        return path

    if online:
        work_dir.mkdir(parents=True, exist_ok=True)
        print(f"Fetching manifest for {repo}@{tag}...")
    manifest_path, sums_path = local("MANIFEST.json"), local("SHA256SUMS.txt")
    checksums = parse_checksums(sums_path) if sums_path.is_file() else {}
    raw_manifest = manifest_path.read_bytes()
    digest = hashlib.sha256(raw_manifest).hexdigest()
    if not skip_verify and "MANIFEST.json" in checksums:
        verify_file(manifest_path, checksums["MANIFEST.json"], digest=digest)

    manifest = validate_manifest(json.loads(raw_manifest.decode("utf-8")))
    actual_tag = manifest["tag"]
    if online and actual_tag != tag:
        raise ValueError(f"Manifest tag mismatch: {actual_tag} != {tag}")
    # A local staging directory is independent of any earlier online lookup.
    staged = staged and not online
    if not staged and actual_tag in MANIFEST_PINS:
        verify_file(manifest_path, MANIFEST_PINS[actual_tag], digest=digest)

    assets = select_assets(manifest, preset, groups, modules, tiers)
    if not assets:
        print(f"No assets matched in {tag} for preset='{preset}'.", file=sys.stderr)
        if list_only:
            return RestoreResult(0, 0, "listed")
        if manifest.get("assets") or manifest.get("release_type") != "delta":
            return RestoreResult(0, 0, "no_match")

    if not staged:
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

    entry = {} if staged else RELEASE_ENTRIES.get(actual_tag, {})
    dependency = manifest.get("parent_tag") or entry.get("parent_tag") or manifest.get("base_tag")
    is_delta = manifest.get("release_type") == "delta"
    db_schema_version = manifest.get("db_schema_version", 1)
    releases = state["releases"]
    payloads = state.setdefault("payloads", {})
    if releases.get(actual_tag, {}).get("manifest_sha256", digest) != digest:
        raise ValueError(f"Cannot replace immutable release {actual_tag}")
    if tiers is not None:
        requested = set(tiers)
        preset = next((name for name, values in PRESETS.items() if values == requested), "custom")
    stream = actual_tag.split("-", 1)[0]
    pending = state.get("pending_cleanup", {}).get(stream)
    selected_groups = sorted(groups or GROUPS)
    if not set(selected_groups).issubset(GROUPS):
        raise ValueError("Unknown restore group")
    if pending and pending["tag"] in releases:
        finish_cleanup(state_path, state, stream)
        pending = None
    if pending and pending.get("rebuild"):
        if sorted(restore_scope(preset, tiers)) != pending.get("scope"):
            raise RuntimeError("Retry interrupted base with original tiers")
        if (pending["tag"], pending["manifest_sha256"], pending["groups"]) != (actual_tag, digest, selected_groups):
            raise RuntimeError("Retry interrupted base with original scope")
    elif pending:
        if not is_delta and any(a["kind"] == "sqlite-db" for a in assets):
            # A complete base replay replaces the interrupted SQL merge.
            del state["pending_cleanup"][stream]
            if not state["pending_cleanup"]:
                del state["pending_cleanup"]
        elif (pending["tag"] != actual_tag or pending["manifest_sha256"] != digest
              or pending["groups"] != selected_groups or not any(a["kind"] == "sqlite-db" for a in assets)):
            raise RuntimeError(f"Retry interrupted delta {pending['tag']} with its original groups and database")

    def prepare_cleanup(obsolete):
        inventory_paths = {Path(name) for tag, parts in payloads.items() if tag.startswith(stream + "-")
                           for group, _, names in parts if group in selected_groups for name in names}
        files = {}
        for relative in sorted(obsolete & inventory_paths):
            if cleanup_owned(relative, stream, selected_groups) and check_write_target(dest_dir / relative):
                name = relative.as_posix()
                expected = state.get("file_digests", {}).get(name)
                if expected and sha256_file(dest_dir / relative) != expected:
                    raise RuntimeError(f"Modified cleanup target: {name}")
                files[name] = expected or sha256_file(dest_dir / relative)
        if files:
            plan = state.setdefault("pending_cleanup", {}).setdefault(stream, dict(
                tag=actual_tag, manifest_sha256=digest, groups=selected_groups, files={}))
            for name, fingerprint in files.items():
                plan["files"].setdefault(name, fingerprint)
            save_restore_state(state_path, state)

    sequence = manifest.get("sequence", entry.get("sequence", 1 if dependency else 0))
    current = dict(manifest_sha256=digest, base_tag=manifest.get("base_tag"),
                   parent_tag=dependency, sequence=sequence, db_schema_version=db_schema_version)
    standalone = is_delta and dependency not in releases
    if standalone and (online or any(t.startswith(stream + "-") for t in releases)):
        raise RuntimeError(f"Delta {actual_tag} requires parent release {dependency} to be restored first")
    if is_delta and not standalone:
        chain = [dict(record, tag=tag) for tag, record in releases.items() if tag.startswith(stream + "-")]
        if type(sequence) is not int or any(type(r.get("sequence", 0)) is not int for r in chain):
            raise ValueError("Invalid restore dependency sequence")
        chain.sort(key=lambda r: r.get("sequence", 0))
        validate_release_chain(stream, chain)
        if any(r.get("sequence", 0) > sequence for r in chain):
            raise ValueError("Cannot apply older delta. Restore from base in a separate directory.")
        ancestors = chain[:sequence]
        validate_release_chain(stream, [*ancestors, dict(current, tag=actual_tag)])
        scope = restore_scope(preset, tiers)
        for record in ancestors:
            mode = record.get("preset")
            inherited = restore_scope(mode, record.get("tiers") if mode == "custom" else None)
            if not set(groups or GROUPS).issubset(record.get("groups", [])) or not scope.issubset(inherited):
                raise ValueError(f"Ancestor restore scope is insufficient for {actual_tag}")
            # Older states may lack inventories. Include files absent from SQL when recorded.
            for group, tier, names in payloads.get(record["tag"], ()):
                if tier in scope and (not groups or group in groups):
                    for name in names:
                        if not name.startswith("data/") or ".." in Path(name).parts or ":" in name:
                            raise ValueError("Invalid restore inventory path")
                        if not check_write_target(dest_dir / name):
                            raise RuntimeError(f"Missing restored file: {name}")

    def payload(item):
        name, expected = item["name"], item["sha256"].lower()
        if checksums.get(name, expected) != expected:
            raise ValueError(f"Manifest/checksum mismatch for {name}")
        return local(name)

    changes = None
    if manifest.get("changes"):
        changes_path = payload(manifest["changes"])
        raw_changes = changes_path.read_bytes()
        if not skip_verify:
            verify_file(changes_path, manifest["changes"]["sha256"], digest=hashlib.sha256(raw_changes).hexdigest())
        changes = list(jsonl_records(raw_changes))
        del raw_changes

    # Use the same open file for hashing, member checks and extraction.
    with ExitStack() as resources:
        archives = []
        for asset in assets:
            path = payload(asset)
            if not path.is_file():
                raise FileNotFoundError(f"Missing local archive {path}")
            handle = resources.enter_context(path.open("rb"))
            if not skip_verify:
                verify_file(path, asset["sha256"], digest=stream_fingerprint(handle)[0])
                handle.seek(0)
            tf = resources.enter_context(tarfile.open(path, "r:gz", fileobj=handle))
            archives.append((tf, checked_members(tf, dest_dir, asset, is_delta)))

        if not standalone:
            if is_delta and (not assets or any(a["kind"] == "sqlite-db" for a in assets)):
                require_main_database(dest_dir, stream, db_schema_version)
            # A replay overwrites shared files. Revoke this step and its successors
            # before extraction so interruption cannot leave a false completion.
            affected = (stream,) if is_delta else manifest.get("modules", [stream])
            obsolete = [t for t, r in releases.items() if t.split("-", 1)[0] in affected
                        and (not is_delta or r.get("sequence", 0) >= sequence)]
            if not is_delta and obsolete:
                if any(set(releases[t].get("groups", ())) - set(selected_groups) for t in obsolete):
                    raise ValueError("Narrower account scope requires a separate directory")
                incoming = {Path(name) for _, names in archives for name in names}
                old = {Path(name): tier for t in obsolete for group, tier, names in payloads.get(t, [])
                       if group in selected_groups for name in names}
                digests = state.get("file_digests", {})
                retired = {}
                for rel in old.keys() & incoming:
                    name = rel.as_posix()
                    if name in digests and check_write_target(dest_dir / rel) and sha256_file(dest_dir / rel) != digests[name]:
                        raise RuntimeError(f"Modified restore target: {name}. Use a separate directory.")
                for rel in old.keys() - incoming:
                    name = rel.as_posix()
                    if not cleanup_owned(rel, stream, selected_groups) or not check_write_target(dest_dir / rel):
                        continue
                    if name not in digests or sha256_file(dest_dir / rel) != digests[name]:
                        print(f"Preserving modified or unverified file: {name}", file=sys.stderr)
                    elif (any(a["kind"] == "sqlite-db" for a in assets)
                          and old[rel] in restore_scope(preset, tiers)):
                        retired[name] = digests[name]
                if retired:
                    state.setdefault("pending_cleanup", {})[stream] = dict(
                        tag=actual_tag, manifest_sha256=digest, groups=selected_groups, files=retired, rebuild=True,
                        scope=sorted(restore_scope(preset, tiers)))
            if obsolete:
                for t in obsolete:
                    del releases[t]
                    payloads.pop(t, None)
                save_restore_state(state_path, state)

        total_files = 0
        inventory = []
        for asset, prepared in zip(assets, archives):
            cnt, paths = safe_extract_tar_gz(work_dir / asset["name"], dest_dir, prepared=prepared)
            total_files += cnt
            if asset.get("kind") == "sqlite-db":
                for rel in paths:
                    if is_delta and not standalone:
                        print(merge_delta_sqlite_db(rel, dest_dir, asset["module"], changes, groups,
                                                    db_schema_version=db_schema_version, prepare_cleanup=prepare_cleanup))
                    else:
                        validate_sqlite(dest_dir / rel, asset["module"], db_schema_version)
                        if not is_delta and groups:
                            restrict_database(dest_dir / rel, asset["module"], groups)
            else:
                inventory.append([asset["group"], asset["tier"], paths])

    if staged and standalone and check_rows:
        check_rows(dest_dir, manifest, changes)
    if not standalone:
        pending = state.get("pending_cleanup", {}).get(stream)
        if pending:
            removed = {Path(name) for name in pending["files"]}
            for tag, prior in payloads.items():
                if tag.startswith(stream + "-"):
                    for part in prior:
                        part[2] = [name for name in part[2] if Path(name) not in removed]
        if inventory:
            state.setdefault("file_digests", {}).update(
                (name, sha256_file(dest_dir / name)) for _, _, names in inventory for name in names)
        payloads[actual_tag] = inventory
        releases[actual_tag] = {
            **current,
            "preset": preset,
            "groups": sorted(groups or GROUPS),
            "tiers": sorted(tiers) if tiers else sorted({a["tier"] for a in assets} | ({"db"} if any(a["kind"] == "sqlite-db" for a in assets) else set())),
            "applied_at_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        }
        save_restore_state(state_path, state)
        if pending:
            finish_cleanup(state_path, state, stream)

    return RestoreResult(len(assets), total_files, "saved_only" if standalone else "applied")


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Download, verify, and restore weimingzi_archive release assets."
    )
    parser.add_argument("--modules", nargs="+", choices=("all", *KNOWN_MODULES), default=None)
    parser.add_argument("--tag", default="latest", help="Release tag or 'latest' (default: latest).")
    parser.add_argument("--repo", default=DEFAULT_REPO, help=f"GitHub repository (default: {DEFAULT_REPO})")
    parser.add_argument("--src-dir", type=Path, default=None, help="Restore offline from a local release directory.")
    parser.add_argument("--dest", type=Path, default=REPO_ROOT, help=f"Destination root directory (default: {REPO_ROOT})")
    parser.add_argument("--preset", choices=tuple(PRESETS), default="light")
    parser.add_argument("--tiers", nargs="+", choices=("light", "images", "raw", "full"), default=None)
    parser.add_argument("--groups", nargs="+", help="Optional group filter, e.g. bili_23191782 yt_wujixuanshi")
    parser.add_argument("--cache-dir", type=Path, default=None, help="Keep downloaded release files in this directory.")
    parser.add_argument("--skip-verify", action="store_true", help="Skip SHA-256 verification (not recommended).")
    parser.add_argument("--no-deltas", action="store_true", help="In '--tag latest' mode, restore base snapshots only.")
    parser.add_argument("--list", action="store_true", help="List matching assets and sizes without downloading.")

    args = parser.parse_args()
    dest_dir: Path = args.dest.resolve()

    modules = None if not args.modules or "all" in args.modules else [m for m in KNOWN_MODULES if m in args.modules]
    online = args.src_dir is None
    try:
        with ExitStack() as resources:
            if not online and not args.src_dir.is_dir():
                raise FileNotFoundError(f"Source directory not found: {args.src_dir}")
            if not args.list:
                resources.enter_context(restore_to_destination(dest_dir))
            targets = [(None, args.tag)]
            if online:
                if args.tag == "latest":
                    targets = resolve_latest_tags_by_module(args.repo, modules or list(KNOWN_MODULES),
                                                            include_deltas=not args.no_deltas)
                cache = args.cache_dir or Path(resources.enter_context(tempfile.TemporaryDirectory(prefix="wmz_restore_")))
                cache.mkdir(parents=True, exist_ok=True)
            results = [
                _restore_single_release_locked(
                    repo=args.repo, tag=tag, work_dir=cache / tag if online else args.src_dir,
                    dest_dir=dest_dir, preset=args.preset, groups=args.groups, modules=[hint] if hint else modules,
                    tiers=args.tiers, online=online, skip_verify=args.skip_verify, list_only=args.list,
                )
                for hint, tag in targets
            ]
            if args.list:
                return 0
            saved_only = not online and results[0].status == "saved_only"
            if not saved_only and not any(r.status == "applied" for r in results):
                return 1
            label = "Delta saved only (incomplete restore)" if saved_only else "Restore complete"
            archives = sum(r.archive_count for r in results)
            files = sum(r.extracted_file_count for r in results)
            print(f"{label}: {archives} archive(s), {files:,} file(s) restored under {dest_dir / 'data'}")
            return 0
    except urllib.error.HTTPError as e:
        print(f"HTTP error {e.code} while accessing GitHub Releases: {e.url}", file=sys.stderr)
        return 1
    except (ValueError, RuntimeError, OSError, sqlite3.Error) as exc:
        print(f"Restore failed: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
