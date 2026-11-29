#!/usr/bin/env python3
"""Automated immutable time-range delta packager & publisher for weimingzi_archive.

Pure Python 3.9+ standard library implementation.
Designed for unattended weekly (or on-demand) execution on ECS or local hosts:

1. Compares content and file fingerprints in catalog/items_*.jsonl; CSV remains
   the public browsing catalog. Uninitialized indexes require explicit replay.
2. Enforces a hardcoded creator whitelist (`bili_23191782`, `yt_wujixuanshi`).
3. Takes read-only SQLite backups of upstream `pipeline.db` and `biliyt.db`
   (optionally waiting for upstream lock files first).
4. Packages immutable time-range delta releases:
   - `asr-delta-YYYY.MM.DD-YYYY.MM.DD[-rN]`
   - `archive-delta-YYYY.MM.DD-YYYY.MM.DD[-rN]`
   with standalone sanitized delta DBs under `data/db/deltas/*.db` so base DBs
   are never overwritten and `scripts/restore.py` merges them automatically.
5. Enforces fail-closed sanitization checks + offline `restore.py` smoke tests
   before touching git or GitHub.
6. Publishes through the recoverable publish_state transaction; public verified
   assets precede committing the isolated metadata snapshot.
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
import re
import shutil
import sqlite3
import subprocess
import sys
import tarfile
import tempfile
import time
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable

from archive_common import atomic_write_json, update_release_index, validate_manifest

try:
    import fcntl
except ImportError:  # Windows
    fcntl = None  # type: ignore[assignment]

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_REPO = "chosenecho/weimingzi_archive"
DEFAULT_ASR_ROOT = Path("/opt/qwen3-asr-pipeline")
DEFAULT_BILIYT_ROOT = Path("/opt/biliyt")
DEFAULT_MAX_PART_RAW_MB = 450
GITHUB_ASSET_LIMIT_BYTES = 2 * 1024 * 1024 * 1024  # 2 GiB

# Hardcoded creator whitelist — NEVER derive dynamically from upstream configs!
ALLOWED_GROUPS: tuple[str, ...] = ("bili_23191782", "yt_wujixuanshi")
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
IMAGE_EXTENSIONS: frozenset[str] = frozenset(
    {".jpg", ".jpeg", ".png", ".webp", ".gif"}
)
FORBIDDEN_TOKENS: tuple[str, ...] = (
    "/opt/",
    "C:\\",
    "D:\\",
    "c:\\",
    "d:\\",
    "ChosenEcho",
    "SESSDATA",
    "bili_jct",
    "buvid3",
    "modal.run",
    "127.0.0.1",
    "localhost:",
    "182.92.",
    "ghp_",
    "github_pat_",
)

DATE_PREFIX_RE = re.compile(r"^(\d{4}-\d{2}-\d{2})\s*-\s*")
BILI_PART_RE = re.compile(r"^(BV[0-9A-Za-z]+)_p(\d+)$")
README_TABLE_START = "<!-- AUTO_SNAPSHOT_TABLE_START -->"
README_TABLE_END = "<!-- AUTO_SNAPSHOT_TABLE_END -->"

BILIYT_DDL: tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS schema_migrations (
        version INTEGER PRIMARY KEY,
        applied_at TEXT NOT NULL,
        description TEXT
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS profiles (
        target_id TEXT PRIMARY KEY,
        platform TEXT NOT NULL,
        uid TEXT,
        name TEXT,
        sign TEXT,
        level INTEGER,
        official_title TEXT,
        follower INTEGER,
        following INTEGER,
        archive_views INTEGER,
        likes INTEGER,
        avatar_relpath TEXT,
        banner_relpath TEXT,
        collections_json TEXT,
        raw_json TEXT,
        updated_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS profile_snapshots (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        target_id TEXT NOT NULL,
        fetched_at TEXT NOT NULL,
        follower INTEGER,
        following INTEGER,
        archive_views INTEGER,
        likes INTEGER
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS videos (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        target_id TEXT NOT NULL,
        platform TEXT NOT NULL,
        video_id TEXT NOT NULL,
        aid TEXT,
        title TEXT,
        description TEXT,
        uploader TEXT,
        upload_date TEXT,
        duration REAL,
        view_count INTEGER,
        like_count INTEGER,
        comment_count INTEGER,
        webpage_url TEXT,
        subtitle_text TEXT,
        video_relpath TEXT,
        info_json_relpath TEXT,
        subtitle_relpath TEXT,
        thumbnail_relpath TEXT,
        raw_json TEXT,
        archived_at TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        UNIQUE(target_id, video_id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS dynamics (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        target_id TEXT NOT NULL,
        dynamic_id TEXT NOT NULL,
        dynamic_type TEXT,
        published_at TEXT,
        pub_ts INTEGER,
        author_name TEXT,
        text_content TEXT,
        markdown_content TEXT,
        is_forward INTEGER NOT NULL DEFAULT 0,
        orig_dynamic_id TEXT,
        orig_text TEXT,
        like_count INTEGER,
        comment_count INTEGER,
        forward_count INTEGER,
        comment_oid TEXT,
        comment_type INTEGER,
        images_json TEXT,
        folder_relpath TEXT,
        raw_json TEXT,
        archived_at TEXT NOT NULL,
        UNIQUE(target_id, dynamic_id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS articles (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        target_id TEXT NOT NULL,
        cv_id TEXT NOT NULL,
        opus_id TEXT,
        title TEXT,
        category TEXT,
        published_at TEXT,
        pub_ts INTEGER,
        summary TEXT,
        text_content TEXT,
        markdown_content TEXT,
        words INTEGER,
        view_count INTEGER,
        like_count INTEGER,
        reply_count INTEGER,
        images_json TEXT,
        folder_relpath TEXT,
        raw_json TEXT,
        archived_at TEXT NOT NULL,
        UNIQUE(target_id, cv_id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS comments (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        target_id TEXT NOT NULL,
        carrier_kind TEXT NOT NULL,
        oid TEXT NOT NULL,
        rtype INTEGER NOT NULL,
        rpid TEXT NOT NULL,
        root_rpid TEXT,
        author_mid TEXT,
        author_name TEXT,
        is_up INTEGER NOT NULL DEFAULT 0,
        is_pinned INTEGER NOT NULL DEFAULT 0,
        has_up_reply INTEGER NOT NULL DEFAULT 0,
        content TEXT,
        like_count INTEGER,
        ctime INTEGER,
        published_at TEXT,
        fetched_at TEXT NOT NULL,
        UNIQUE(target_id, carrier_kind, oid, rpid)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS favorites (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        target_id TEXT NOT NULL,
        media_id TEXT NOT NULL,
        title TEXT,
        media_count INTEGER,
        updated_at TEXT NOT NULL,
        UNIQUE(target_id, media_id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS favorite_items (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        target_id TEXT NOT NULL,
        media_id TEXT NOT NULL,
        bvid TEXT NOT NULL,
        title TEXT,
        upper_name TEXT,
        duration INTEGER,
        fav_time TEXT,
        url TEXT,
        UNIQUE(target_id, media_id, bvid)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS sync_runs (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        mode TEXT NOT NULL,
        started_at TEXT NOT NULL,
        finished_at TEXT NOT NULL,
        summary_json TEXT NOT NULL
    )
    """,
    """
    CREATE VIRTUAL TABLE IF NOT EXISTS search_fts USING fts5(
        target_id UNINDEXED,
        kind UNINDEXED,
        item_id UNINDEXED,
        display_title UNINDEXED,
        title,
        body,
        published_at UNINDEXED,
        source_url UNINDEXED,
        tokenize = 'trigram'
    )
    """,
)


def log(msg: str) -> None:
    ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    print(f"[{ts}] {msg}", flush=True)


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


def clean_preview(text: str | None, max_len: int = 120) -> str:
    if not text:
        return ""
    s = " ".join(text.split())
    return s[:max_len] + ("..." if len(s) > max_len else "")


def make_source_url(group: str, video_id: str) -> str:
    if group == "bili_23191782":
        m = BILI_PART_RE.match(video_id)
        if m:
            return f"https://www.bilibili.com/video/{m.group(1)}?p={m.group(2)}"
        return f"https://www.bilibili.com/video/{video_id}"
    if group == "yt_wujixuanshi":
        return f"https://www.youtube.com/watch?v={video_id}"
    return ""


def extract_upload_date(video_rel_path: str | None, title: str | None) -> str:
    for text in (video_rel_path or "", title or ""):
        m = DATE_PREFIX_RE.match(Path(text.replace("\\", "/")).name)
        if m:
            return m.group(1)
    return ""


def backup_sqlite_readonly(src_db: Path, dst_db: Path) -> None:
    """Create a consistent WAL-merged read-only snapshot of a live SQLite DB."""
    src_con = sqlite3.connect(f"file:{src_db}?mode=ro", uri=True, timeout=30.0)
    dst_con = sqlite3.connect(str(dst_db))
    try:
        src_con.backup(dst_con)
        dst_con.commit()
    finally:
        dst_con.close()
        src_con.close()


def wait_for_upstream_locks(lock_paths: list[Path], timeout_sec: int) -> None:
    """Wait politely if upstream sync/ASR flock files are currently held."""
    if fcntl is None or not lock_paths:
        return
    deadline = time.time() + max(timeout_sec, 0)
    for lp in lock_paths:
        if not lp.exists():
            continue
        while True:
            try:
                with lp.open("r+") as f:
                    fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                    fcntl.flock(f.fileno(), fcntl.LOCK_UN)
                break
            except BlockingIOError:
                if time.time() >= deadline:
                    raise TimeoutError(
                        f"Timed out waiting for upstream lock {lp} after {timeout_sec}s"
                    )
                log(f"Upstream lock {lp} is busy; waiting 10s...")
                time.sleep(10)
            except OSError:
                break


def split_entries_by_raw_size(
    entries: list[tuple[Path, str]], max_part_raw_bytes: int
) -> list[list[tuple[Path, str]]]:
    if not entries:
        return []
    if max_part_raw_bytes <= 0:
        return [entries]
    parts: list[list[tuple[Path, str]]] = []
    cur: list[tuple[Path, str]] = []
    cur_bytes = 0
    for src, arcname in entries:
        sz = src.stat().st_size
        if cur and cur_bytes + sz > max_part_raw_bytes:
            parts.append(cur)
            cur = []
            cur_bytes = 0
        cur.append((src, arcname))
        cur_bytes += sz
    if cur:
        parts.append(cur)
    return parts


def build_tar_gz(
    archive_path: Path,
    entries: Iterable[tuple[Path, str]],
    compresslevel: int = 6,
) -> tuple[int, int]:
    archive_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = archive_path.with_suffix(archive_path.suffix + ".tmp")
    count = 0
    raw_bytes = 0
    try:
        with tarfile.open(
            tmp_path,
            mode="w:gz",
            format=tarfile.PAX_FORMAT,
            encoding="utf-8",
            compresslevel=compresslevel,
        ) as tf:
            for src, arcname in entries:
                if src.suffix.lower() in EXCLUDED_EXTENSIONS:
                    raise RuntimeError(f"Refusing to pack excluded media binary: {src}")
                if src.name.lower() in {"cookies.txt", "config.yaml"}:
                    raise RuntimeError(f"Refusing to pack sensitive file: {src}")
                arcname = arcname.replace("\\", "/").lstrip("/")
                info = tf.gettarinfo(str(src), arcname=arcname)
                info.uid = info.gid = 0
                info.uname = info.gname = ""
                info.mtime = 0
                info.mode = 0o644
                with src.open("rb") as stream:
                    tf.addfile(info, stream)
                count += 1
                raw_bytes += src.stat().st_size
        tmp_path.replace(archive_path)
    finally:
        if tmp_path.exists():
            tmp_path.unlink(missing_ok=True)
    return count, raw_bytes


def verify_text_file_sanitized(path: Path) -> None:
    if path.suffix.lower() in IMAGE_EXTENSIONS or path.suffix.lower() in (".db", ".gz"):
        return
    text = path.read_text(encoding="utf-8", errors="ignore")
    for tok in FORBIDDEN_TOKENS:
        if tok in text:
            idx = text.find(tok)
            snippet = text[max(0, idx - 30) : idx + 80].replace("\n", " ")
            raise RuntimeError(
                f"Sanitization check FAILED in {path}: found '{tok}' near '{snippet}'"
            )


def verify_db_sanitized(
    db_path: Path, tables: Iterable[str], group_col_by_table: dict[str, str]
) -> None:
    con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        existing = {
            r[0]
            for r in con.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }
        allowed = set(ALLOWED_GROUPS)
        for tbl in tables:
            if tbl not in existing:
                continue
            gcol = group_col_by_table.get(tbl)
            if gcol:
                found = {
                    r[0]
                    for r in con.execute(
                        f'SELECT DISTINCT "{gcol}" FROM "{tbl}" WHERE "{gcol}" IS NOT NULL'
                    ).fetchall()
                }
                if not found.issubset(allowed):
                    raise RuntimeError(
                        f"Whitelist check FAILED in {db_path.name}:{tbl}: {found - allowed}"
                    )
            for row in con.execute(f'SELECT * FROM "{tbl}"').fetchall():
                for val in row:
                    if isinstance(val, str):
                        for tok in FORBIDDEN_TOKENS:
                            if tok in val:
                                raise RuntimeError(
                                    f"Sanitization check FAILED in {db_path.name}:{tbl}: "
                                    f"found '{tok}' in '{val[:120]}'"
                                )
    finally:
        con.close()


def read_catalog_ids(csv_path: Path, key_col: str) -> set[str]:
    if not csv_path.is_file():
        return set()
    with csv_path.open("r", encoding="utf-8", newline="") as f:
        return {row[key_col] for row in csv.DictReader(f) if row.get(key_col)}


def pick_unique_delta_tag(
    prefix: str,
    start_date: str,
    end_date: str,
    repo_root: Path,
    existing_remote_tags: set[str],
) -> str:
    """Return an immutable delta tag, appending -r2/-r3 if the date range already exists."""
    base = f"{prefix}-delta-{start_date.replace('-', '.')}-{end_date.replace('-', '.')}"
    manifests_dir = repo_root / "manifests"
    candidate = base
    rev = 1
    while (manifests_dir / candidate).exists() or candidate in existing_remote_tags:
        rev += 1
        candidate = f"{base}-r{rev}"
    return candidate


def list_remote_release_tags(repo: str) -> set[str]:
    if not shutil.which("gh"):
        return set()
    proc = subprocess.run(
        ["gh", "release", "list", "-R", repo, "--limit", "200", "--json", "tagName"],
        capture_output=True,
        text=True,
    )
    if proc.returncode != 0:
        return set()
    try:
        items = json.loads(proc.stdout)
        return {str(x["tagName"]) for x in items if isinstance(x, dict) and x.get("tagName")}
    except Exception:
        return set()


def run_cmd_with_retry(
    cmd: list[str],
    *,
    cwd: Path | None = None,
    retries: int = 4,
    label: str = "",
) -> None:
    last_err: Exception | None = None
    for attempt in range(1, retries + 1):
        try:
            subprocess.run(cmd, cwd=str(cwd) if cwd else None, check=True)
            return
        except subprocess.CalledProcessError as exc:
            last_err = exc
            if attempt < retries:
                wait = 3 * attempt
                log(
                    f"[WARN] {label or cmd[0]} failed (attempt {attempt}/{retries}); "
                    f"retrying in {wait}s..."
                )
                time.sleep(wait)
    assert last_err is not None
    raise last_err


# ---------------------------------------------------------------------------
# ASR Delta Detection & Packaging
# ---------------------------------------------------------------------------


FINGERPRINT_VERSION = 1
# Operational timestamps and engagement counters do not represent archived content.
NOISE_FIELDS = frozenset({
    "fetched_at", "updated_at", "archived_at", "asr_finished_at",
    "created_at", "started_at", "finished_at", "last_checked_at", "downloaded_at",
    "view_count", "like_count", "comment_count", "reply_count", "forward_count",
    "follower", "following", "archive_views", "likes", "play", "view", "like",
    "reply", "favorite", "coin", "share", "danmaku", "stat", "stats",
    "video_path", "audio_path", "asr_server_url", "asr_task_id",
    "asr_attempts", "asr_error", "asr_message", "asr_mode", "asr_progress",
    "asr_started_at", "asr_updated_at", "audio_started_at", "audio_finished_at",
    "audio_status", "audio_error", "audio_format", "audio_preset", "audio_size_bytes",
    "video_mtime", "video_size_bytes",
})


def stable_content(value):
    if isinstance(value, dict):
        from export_policy import PRIVATE_KEYS
        return {k: stable_content(v) for k, v in sorted(value.items())
                if k not in NOISE_FIELDS and k.lower() not in PRIVATE_KEYS and not k.endswith("_relpath")
                and not k.endswith("_path")}
    if isinstance(value, list):
        return [stable_content(v) for v in value]
    if isinstance(value, str):
        try:
            decoded = json.loads(value)
        except (ValueError, TypeError):
            return value
        if isinstance(decoded, (dict, list)):
            return stable_content(decoded)
    return value


def content_digest(value) -> str:
    # SQLite surrogate row IDs may change across restores; JSON content IDs remain.
    if isinstance(value, dict):
        value = {key: val for key, val in value.items() if key != "id"}
    elif isinstance(value, list):
        value = [{key: val for key, val in row.items() if key != "id"}
                 if isinstance(row, dict) else row for row in value]
    return hashlib.sha256(json.dumps(stable_content(value), ensure_ascii=False,
                          sort_keys=True, separators=(",", ":")).encode("utf-8")).hexdigest()


def load_item_index(path: Path) -> dict[str, dict]:
    if not path.is_file():
        return {}
    records = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.strip():
            record = json.loads(line)
            if "entity_key" in record:
                key = record["entity_key"]
                if key in records:
                    raise ValueError(f"Duplicate entity key in {path.name}: {key}")
                if record.get("group") not in ALLOWED_GROUPS:
                    raise ValueError(f"Unexpected creator in {path.name}: {key}")
                records[key] = record
    return records


def item_index_initialized(path: Path) -> bool:
    if not path.is_file():
        return False
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.strip():
            record = json.loads(line)
            if "_meta" in record:
                return record["_meta"].get("initialized") is True
    return False


def write_item_index(path: Path, records) -> None:
    if isinstance(records, dict):
        records = records.values()
    rows = sorted(records, key=lambda r: r["entity_key"])
    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps({"_meta": {"schema_version": 1, "initialized": True}}, sort_keys=True)
    text += "\n" + "".join(json.dumps(r, ensure_ascii=False, sort_keys=True) + "\n" for r in rows)
    temp = path.with_suffix(path.suffix + ".tmp")
    temp.write_text(text, encoding="utf-8")
    temp.replace(path)


def entity_record(group: str, entity_type: str, item_id: str, content,
                  files: list[Path], root: Path, **extra) -> dict:
    prefix = extra.pop("file_prefix", "")
    file_hashes, file_sizes = {}, {}
    for fp in files:
        rel = prefix + fp.relative_to(root).as_posix()
        file_hashes[rel] = sha256_file(fp)
        file_sizes[rel] = fp.stat().st_size
    return {"entity_key": f"{group}:{entity_type}:{item_id}", "group": group,
            "entity_type": entity_type, "item_id": item_id,
            "fingerprint_version": FINGERPRINT_VERSION,
            "content_sha256": content_digest(content),
            "files": dict(sorted(file_hashes.items())), "file_sizes": file_sizes,
            "last_release_tag": "", **extra}


def record_changed(record: dict, previous: dict | None) -> bool:
    return previous is None or any(record.get(k) != previous.get(k) for k in
           ("fingerprint_version", "content_sha256", "files"))


def freeze_files(files: list[Path], root: Path, destination: Path, *, preserve_bytes=False) -> list[Path]:
    """Copy files once; fingerprint and package the exact sanitized bytes."""
    from export_policy import sanitize_file
    result = []
    for source in files:
        relative = source.relative_to(root)
        target = destination / relative
        if not target.exists():
            target.parent.mkdir(parents=True, exist_ok=True)
            if preserve_bytes:
                shutil.copy2(source, target)
                result.append(target)
                continue
            sanitize_file(source, target)
            if target.suffix.lower() == ".json":
                try:
                    payload = json.loads(target.read_text(encoding="utf-8"))
                except (ValueError, UnicodeError):
                    pass
                else:
                    target.write_text(json.dumps(stable_content(payload), ensure_ascii=False,
                                      sort_keys=True, indent=2) + "\n", encoding="utf-8")
        result.append(target)
    return result


def choose_changes(items: list[dict], previous: dict[str, dict]) -> list[dict]:
    selected = []
    for item in items:
        record = item["entity_record"]
        old = previous.get(record["entity_key"])
        if record_changed(record, old):
            item["operation"] = "update" if old else "add"
            selected.append(item)
    return selected


def release_dependency(repo_root: Path, stream: str) -> dict:
    path = repo_root / "catalog" / "releases.json"
    if not path.is_file():
        raise ValueError("catalog/releases.json is required before creating a v2 delta")
    from archive_common import load_release_index
    entry = load_release_index(path)["streams"][stream]
    base = entry["base"]["tag"]
    deltas = entry.get("deltas", [])
    return {"base_tag": base, "parent_tag": deltas[-1]["tag"] if deltas else base,
            "sequence": int(deltas[-1]["sequence"]) + 1 if deltas else 1}


def finalize_delta_manifest(manifest: dict, delta: dict, out_dir: Path) -> list[dict]:
    records = []
    for item in delta.get("items", []) + delta.get("videos", []) + delta.get("dynamics", []) + delta.get("articles", []) + delta.get("comments", []):
        record = dict(item["entity_record"])
        record.update(operation=item.get("operation", "add"), last_release_tag=manifest["tag"])
        records.append(record)
    records.sort(key=lambda r: r["entity_key"])
    changes_path = out_dir / "CHANGES.jsonl"
    changes_path.write_text("".join(json.dumps(r, ensure_ascii=False, sort_keys=True) + "\n" for r in records), encoding="utf-8")
    manifest.update(schema_version=2, db_schema_version=1,
                    changes={"name": changes_path.name, "sha256": sha256_file(changes_path)},
                    parent_tag=delta["dependency"]["parent_tag"],
                    sequence=delta["dependency"]["sequence"],
                    source_snapshot=delta.get("source_snapshot", {"export_policy_version": 1}))
    validate_manifest(manifest)
    return records


def detect_asr_delta(
    asr_root: Path, repo_root: Path, tmp_dir: Path, *, source_db: Path | None = None,
    preserve_published_files: bool = False
) -> dict | None:
    src_db = source_db or (asr_root / "data" / "pipeline.db")
    transcripts_dir = asr_root / "data" / "transcripts"
    if not src_db.is_file() or not transcripts_dir.is_dir():
        log(f"[asr] Upstream data not found under {asr_root}; skipping.")
        return None

    snap_db = tmp_dir / "asr_snapshot.db"
    backup_sqlite_readonly(src_db, snap_db)

    new_items: list[dict] = []
    con = sqlite3.connect(f"file:{snap_db}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    try:
        ph = ",".join("?" for _ in ALLOWED_GROUPS)
        rows = con.execute(
            f"""
            SELECT id, source_group, video_id, title, video_rel_path, duration_sec,
                   txt_path, srt_path, json_path, asr_status, asr_finished_at
            FROM media_items
            WHERE source_group IN ({ph}) AND asr_status = 'done'
            ORDER BY source_group ASC, video_rel_path ASC, video_id ASC
            """,
            ALLOWED_GROUPS,
        ).fetchall()

        for r in rows:
            grp = str(r["source_group"])
            vid = str(r["video_id"])
            gdir = transcripts_dir / grp
            txt_name = Path(str(r["txt_path"] or "").replace("\\", "/")).name
            srt_name = Path(str(r["srt_path"] or "").replace("\\", "/")).name
            json_name = Path(str(r["json_path"] or "").replace("\\", "/")).name
            txt_file = gdir / txt_name if txt_name else None
            srt_file = gdir / srt_name if srt_name else None
            json_file = gdir / json_name if json_name else None

            if not (
                txt_file
                and txt_file.is_file()
                and txt_file.stat().st_size > 0
                and srt_file
                and srt_file.is_file()
                and srt_file.stat().st_size > 0
            ):
                log(
                    f"[asr] Skipping incomplete item {grp}/{vid}: missing non-empty .txt or .srt"
                )
                continue
            upload_date = extract_upload_date(r["video_rel_path"], r["title"])
            if not upload_date:
                upload_date = (r["asr_finished_at"] or "")[:10] or datetime.now(
                    timezone.utc
                ).strftime("%Y-%m-%d")

            new_items.append(
                {
                    "row_id": int(r["id"]),
                    "group": grp,
                    "video_id": vid,
                    "title": str(r["title"] or ""),
                    "video_rel_path": str(r["video_rel_path"] or ""),
                    "upload_date": upload_date,
                    "duration_sec": float(r["duration_sec"])
                    if r["duration_sec"] is not None
                    else 0.0,
                    "asr_status": str(r["asr_status"]),
                    "asr_finished_at": str(r["asr_finished_at"] or ""),
                    "txt_file": txt_file,
                    "srt_file": srt_file,
                    "json_file": json_file if (json_file and json_file.is_file() and json_file.stat().st_size > 0) else None,
                }
            )
    finally:
        con.close()

    frozen_root = tmp_dir / "asr_files"
    for item in new_items:
        files = [item[k] for k in ("txt_file", "srt_file", "json_file") if item[k]]
        frozen = freeze_files(files, transcripts_dir, frozen_root, preserve_bytes=preserve_published_files)
        mapping = dict(zip(files, frozen))
        for key in ("txt_file", "srt_file", "json_file"):
            if item[key]:
                item[key] = mapping[item[key]]
        item["entity_record"] = entity_record(item["group"], "asr", item["video_id"],
            {k: item[k] for k in ("video_id", "title", "duration_sec", "asr_status")},
            frozen, frozen_root, file_prefix="data/transcripts/",
            duration_sec=item["duration_sec"])
    new_items = choose_changes(new_items, load_item_index(repo_root / "catalog" / "items_asr.jsonl"))
    if not new_items:
        return None

    dates = sorted(x["upload_date"] for x in new_items if x["upload_date"])
    return {
        "snapshot_db": snap_db,
        "dependency": release_dependency(repo_root, "asr"),
        "items": new_items,
        "groups": sorted({x["group"] for x in new_items}),
        "date_start": dates[0],
        "date_end": dates[-1],
    }


def package_asr_delta(
    delta: dict,
    *,
    tag: str,
    base_tag: str,
    repo: str,
    out_dir: Path,
    max_part_raw_mb: int,
    compresslevel: int,
) -> dict:
    if out_dir.exists():
        shutil.rmtree(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    items: list[dict] = delta["items"]
    groups: list[str] = delta["groups"]
    date_start: str = delta["date_start"]
    date_end: str = delta["date_end"]
    max_raw_bytes = max_part_raw_mb * 1024 * 1024

    assets: list[dict] = []
    added_bytes_by_group: dict[str, dict[str, int]] = defaultdict(
        lambda: {"txt": 0, "srt": 0, "json": 0}
    )

    for grp in groups:
        g_items = [x for x in items if x["group"] == grp]
        text_entries: list[tuple[Path, str]] = []
        json_entries: list[tuple[Path, str]] = []
        seen_arc: set[str] = set()

        for it in g_items:
            for key, fpath in (("txt", it["txt_file"]), ("srt", it["srt_file"])):
                verify_text_file_sanitized(fpath)
                arc = f"data/transcripts/{grp}/{fpath.name}"
                if arc not in seen_arc:
                    seen_arc.add(arc)
                    text_entries.append((fpath, arc))
                    added_bytes_by_group[grp][key] += fpath.stat().st_size
            if it["json_file"] is not None:
                fpath = it["json_file"]
                verify_text_file_sanitized(fpath)
                arc = f"data/transcripts/{grp}/{fpath.name}"
                if arc not in seen_arc:
                    seen_arc.add(arc)
                    json_entries.append((fpath, arc))
                    added_bytes_by_group[grp]["json"] += fpath.stat().st_size

        text_parts = split_entries_by_raw_size(text_entries, max_raw_bytes)
        for idx, part in enumerate(text_parts, 1):
            suffix = "" if len(text_parts) == 1 else f"-part{idx:02d}"
            arc_path = out_dir / f"{tag}-{grp}-text{suffix}.tar.gz"
            fcnt, rbytes = build_tar_gz(arc_path, part, compresslevel=compresslevel)
            assets.append(
                {
                    "name": arc_path.name,
                    "module": "asr",
                    "group": grp,
                    "tier": "light",
                    "kind": "text+srt",
                    "files": fcnt,
                    "raw_bytes": rbytes,
                    "archive_bytes": arc_path.stat().st_size,
                    "sha256": sha256_file(arc_path),
                }
            )

        json_parts = split_entries_by_raw_size(json_entries, max_raw_bytes)
        for idx, part in enumerate(json_parts, 1):
            suffix = "" if len(json_parts) == 1 else f"-part{idx:02d}"
            arc_path = out_dir / f"{tag}-{grp}-json{suffix}.tar.gz"
            fcnt, rbytes = build_tar_gz(arc_path, part, compresslevel=compresslevel)
            assets.append(
                {
                    "name": arc_path.name,
                    "module": "asr",
                    "group": grp,
                    "tier": "full",
                    "kind": "word-json",
                    "files": fcnt,
                    "raw_bytes": rbytes,
                    "archive_bytes": arc_path.stat().st_size,
                    "sha256": sha256_file(arc_path),
                }
            )

    csv_rows_by_group: dict[str, list[dict]] = defaultdict(list)
    with tempfile.TemporaryDirectory(prefix="wmz_asr_db_") as td:
        db_suffix = tag.removeprefix("asr-delta-").replace(".", "-")
        delta_db = Path(td) / f"asr_pipeline-{db_suffix}.db"
        from export_policy import export_asr_db
        transcripts = items[0]["txt_file"].parent.parent
        export_asr_db(delta["snapshot_db"], delta_db, transcripts, ALLOWED_GROUPS)
        scon = sqlite3.connect(f"file:{delta['snapshot_db']}?mode=ro", uri=True)
        dcon = sqlite3.connect(str(delta_db))
        try:
            keep_ids = [it["row_id"] for it in items]
            ph = ",".join("?" for _ in keep_ids)
            dcon.execute(f"DELETE FROM media_items WHERE id NOT IN ({ph})", keep_ids)
            dcon.execute("DELETE FROM pipeline_runs")

            updates = []
            for it in items:
                grp = it["group"]
                vname = Path(it["video_rel_path"].replace("\\", "/")).name
                norm_video = f"videos/{grp}/{vname}"
                norm_txt = f"data/transcripts/{grp}/{it['txt_file'].name}"
                norm_srt = f"data/transcripts/{grp}/{it['srt_file'].name}"
                norm_json = (
                    f"data/transcripts/{grp}/{it['json_file'].name}"
                    if it["json_file"]
                    else None
                )
                updates.append(
                    (norm_video, vname, norm_txt, norm_srt, norm_json, it["row_id"])
                )
                csv_rows_by_group[grp].append(
                    {
                        "video_id": it["video_id"],
                        "upload_date": it["upload_date"],
                        "title": it["title"],
                        "duration_sec": round(it["duration_sec"], 2),
                        "source_url": make_source_url(grp, it["video_id"]),
                        "txt_rel_path": norm_txt,
                        "srt_rel_path": norm_srt,
                        "json_rel_path": norm_json or "",
                        "asr_status": it["asr_status"],
                        "asr_finished_at": it["asr_finished_at"],
                    }
                )

            dcon.executemany(
                "UPDATE media_items "
                "SET video_path = ?, video_rel_path = ?, audio_path = NULL, "
                "    asr_server_url = NULL, "
                "    txt_path = ?, srt_path = ?, json_path = ? "
                "WHERE id = ?",
                updates,
            )
            dcon.commit()
            dcon.execute("PRAGMA journal_mode = DELETE")
            dcon.execute("VACUUM")
        finally:
            dcon.close()
            scon.close()

        verify_db_sanitized(
            delta_db,
            ("media_items", "pipeline_runs"),
            {"media_items": "source_group", "pipeline_runs": "source_group"},
        )

        db_arc = out_dir / f"{tag}-pipeline-db.tar.gz"
        fcnt, rbytes = build_tar_gz(
            db_arc, [(delta_db, f"data/db/deltas/{delta_db.name}")], compresslevel=compresslevel
        )
        assets.append(
            {
                "name": db_arc.name,
                "module": "asr",
                "group": "_meta",
                "tier": "light",
                "kind": "sqlite-db",
                "files": fcnt,
                "raw_bytes": rbytes,
                "archive_bytes": db_arc.stat().st_size,
                "sha256": sha256_file(db_arc),
            }
        )

    oversized = [a for a in assets if a["archive_bytes"] >= GITHUB_ASSET_LIMIT_BYTES]
    if oversized:
        raise RuntimeError(f"ASR delta assets exceed 2 GiB cap: {oversized}")

    manifest = {
        "schema_version": 1,
        "release_type": "delta",
        "base_tag": delta["dependency"]["base_tag"],
        "date_range": {"start": date_start, "end": date_end},
        "tag": tag,
        "repo": repo,
        "created_at_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "modules": ["asr"],
        "groups": groups,
        "total_archive_bytes": sum(a["archive_bytes"] for a in assets),
        "total_raw_bytes": sum(a["raw_bytes"] for a in assets),
        "assets": assets,
    }
    change_records = finalize_delta_manifest(manifest, delta, out_dir)
    manifest_path = out_dir / "MANIFEST.json"
    manifest_path.write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    sums = [f"{a['sha256']}  {a['name']}" for a in assets]
    sums.append(f"{sha256_file(out_dir / 'CHANGES.jsonl')}  CHANGES.jsonl")
    sums.append(f"{sha256_file(manifest_path)}  {manifest_path.name}")
    (out_dir / "SHA256SUMS.txt").write_text("\n".join(sums) + "\n", encoding="utf-8")

    total_hours = sum(it["duration_sec"] for it in items) / 3600.0
    light_bytes = sum(a["archive_bytes"] for a in assets if a["tier"] == "light")
    full_bytes = manifest["total_archive_bytes"]
    notes = [
        f"## [ASR · 增量] {date_start} ~ {date_end}",
        "",
        f"- **Tag**：`{tag}`",
        "- **恢复器要求**：使用支持 manifest v2、CHANGES.jsonl 与发布依赖链的当前 scripts/restore.py。",
        f"- **类型**：增量补充（基线：[`{base_tag}`](https://github.com/{repo}/releases/tag/{base_tag})）",
        f"- **时间跨度**：`{date_start}` ~ `{date_end}`",
        f"- **内容说明**：覆盖本期新增的 **{len(items)} 条有声视频**（共 **{total_hours:.2f} 小时**）的 Qwen3-ASR 语音转录产物（`.txt` / `.srt` / 词级 `.json`）与脱敏增量库。",
        "",
        "### 覆盖统计",
        "",
        "| 日期 | 分组 | 视频 ID | 标题 | 时长（分钟） |",
        "| --- | --- | --- | --- | ---: |",
    ]
    for it in items:
        url = make_source_url(it["group"], it["video_id"])
        notes.append(
            f"| {it['upload_date']} | `{it['group']}` | [`{it['video_id']}`]({url}) | "
            f"{it['title']} | {it['duration_sec'] / 60.0:.1f} |"
        )
    notes.extend(
        [
            "",
            "### 快速下载与还原",
            "",
            "```bash",
            "# 一键还原最新基线 + 全部增量（自动合并 SQLite）",
            "python scripts/restore.py --modules asr --preset light",
            "",
            "# 仅拉取本期增量并合入已有 data/",
            f"python scripts/restore.py --tag {tag} --preset light  # {format_size(light_bytes)}",
            f"python scripts/restore.py --tag {tag} --preset full   # {format_size(full_bytes)}",
            "```",
            "",
            "### 资产清单",
            "",
            "| Asset | Group | Tier | Type | Files | Raw Size | Archive Size |",
            "|---|---|---|---|---:|---:|---:|",
        ]
    )
    for a in assets:
        notes.append(
            f"| `{a['name']}` | `{a['group']}` | `{a['tier']}` | {a['kind']} | "
            f"{a['files']:,} | {format_size(a['raw_bytes'])} | {format_size(a['archive_bytes'])} |"
        )
    notes.extend(
        [
            "",
            f"**总计**：{len(assets)} 个归档分包 | 原始体积 {format_size(manifest['total_raw_bytes'])} → 压缩体积 {format_size(full_bytes)}",
            "",
            "### 完整性校验",
            "",
            "```bash",
            "sha256sum -c SHA256SUMS.txt",
            "```",
            "",
            f"完整在线目录见仓库内 [`catalog/`](https://github.com/{repo}/tree/main/catalog)，内容权利声明见 [`CONTENT-RIGHTS.md`](https://github.com/{repo}/blob/main/CONTENT-RIGHTS.md)。",
        ]
    )
    (out_dir / "RELEASE_NOTES.md").write_text("\n".join(notes) + "\n", encoding="utf-8")

    return {
        "module": "asr",
        "change_records": change_records,
        "tag": tag,
        "title": f"[ASR · 增量] {date_start} ~ {date_end}",
        "out_dir": out_dir,
        "manifest": manifest,
        "date_start": date_start,
        "date_end": date_end,
        "item_count": len(items),
        "duration_hours": round(total_hours, 2),
        "csv_rows_by_group": dict(csv_rows_by_group),
        "added_bytes_by_group": dict(added_bytes_by_group),
    }


# ---------------------------------------------------------------------------
# Archive Delta Detection & Packaging
# ---------------------------------------------------------------------------


def export_archive_snapshot(source: Path, destination: Path) -> None:
    """Use the same explicit public SQL schema for detection and packaging."""
    from export_policy import sanitize_database
    source_conn = sqlite3.connect(f"file:{source}?mode=ro", uri=True)
    target_conn = sqlite3.connect(destination)
    try:
        for ddl in BILIYT_DDL:
            target_conn.execute(ddl)
        for table in ("videos", "dynamics", "articles", "comments"):
            available = {r[1] for r in source_conn.execute(f'PRAGMA table_info("{table}")')}
            columns = [r[1] for r in target_conn.execute(f'PRAGMA table_info("{table}")') if r[1] != "id" and r[1] in available]
            if "target_id" not in columns:
                continue
            names = ",".join('"'+col+'"' for col in columns)
            rows = source_conn.execute(f'SELECT {names} FROM "{table}" WHERE target_id IN (?,?)', ALLOWED_GROUPS)
            target_conn.executemany(f'INSERT INTO "{table}" ({names}) VALUES ({",".join("?" for _ in columns)})', rows)
        sanitize_database(target_conn)
        target_conn.commit()
    finally:
        target_conn.close()
        source_conn.close()


def detect_archive_delta(
    biliyt_root: Path, repo_root: Path, tmp_dir: Path, *,
    source_db: Path | None = None, downloads_root: Path | None = None,
    preserve_published_files: bool = False
) -> dict | None:
    src_db = source_db or (biliyt_root / "state" / "biliyt.db")
    dl_root = downloads_root or (biliyt_root / "downloads")
    if not src_db.is_file():
        log(f"[archive] Upstream database not found under {biliyt_root}; skipping.")
        return None

    raw_db = tmp_dir / "biliyt_raw_snapshot.db"
    backup_sqlite_readonly(src_db, raw_db)
    snap_db = tmp_dir / "biliyt_snapshot.db"
    export_archive_snapshot(raw_db, snap_db)

    con = sqlite3.connect(f"file:{snap_db}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    new_videos: list[dict] = []
    new_dynamics: list[dict] = []
    new_articles: list[dict] = []
    dates: list[str] = []

    try:
        ph = ",".join("?" for _ in ALLOWED_GROUPS)

        for r in con.execute(
            f"SELECT * FROM videos WHERE target_id IN ({ph}) ORDER BY upload_date ASC, video_id ASC",
            ALLOWED_GROUPS,
        ):
            grp = str(r["target_id"])
            vid = str(r["video_id"])
            gdir = dl_root / GROUP_PLATFORMS[grp] / grp
            matched = [
                p
                for p in (sorted(gdir.iterdir()) if gdir.is_dir() else [])
                if p.is_file()
                and p.suffix.lower() not in EXCLUDED_EXTENSIONS
                and not p.name.startswith(".")
                and f"[{vid}]" in p.name
            ]
            ud = str(r["upload_date"] or "")
            if len(ud) == 10 and ud != "unknown":
                dates.append(ud)
            new_videos.append({"row": dict(r), "group": grp, "files": matched})

        for r in con.execute(
            f"SELECT * FROM dynamics WHERE target_id IN ({ph}) ORDER BY published_at ASC, dynamic_id ASC",
            ALLOWED_GROUPS,
        ):
            grp = str(r["target_id"])
            did = str(r["dynamic_id"])
            gdir = dl_root / GROUP_PLATFORMS[grp] / grp
            folder_rel = str(r["folder_relpath"] or "").replace("\\", "/").lstrip("/")
            fdir = gdir / folder_rel if folder_rel else None
            if not (fdir and fdir.is_dir()):
                dyn_root = gdir / "dynamics"
                candidates = list(dyn_root.glob(f"*{did}")) if dyn_root.is_dir() else []
                fdir = candidates[0] if candidates else None
            matched = [
                p
                for p in (sorted(fdir.rglob("*")) if fdir and fdir.is_dir() else [])
                if p.is_file()
                and p.suffix.lower() not in EXCLUDED_EXTENSIONS
                and not p.name.startswith(".")
            ]
            pd = str(r["published_at"] or "")[:10]
            if len(pd) == 10:
                dates.append(pd)
            new_dynamics.append({"row": dict(r), "group": grp, "files": matched})

        for r in con.execute(
            f"SELECT * FROM articles WHERE target_id IN ({ph}) ORDER BY published_at ASC, cv_id ASC",
            ALLOWED_GROUPS,
        ):
            grp = str(r["target_id"])
            cv = str(r["cv_id"])
            gdir = dl_root / GROUP_PLATFORMS[grp] / grp
            folder_rel = str(r["folder_relpath"] or "").replace("\\", "/").lstrip("/")
            fdir = gdir / folder_rel if folder_rel else None
            if not (fdir and fdir.is_dir()):
                art_root = gdir / "articles"
                candidates = list(art_root.glob(f"*cv{cv}*")) if art_root.is_dir() else []
                fdir = candidates[0] if candidates else None
            matched = [
                p
                for p in (sorted(fdir.rglob("*")) if fdir and fdir.is_dir() else [])
                if p.is_file()
                and p.suffix.lower() not in EXCLUDED_EXTENSIONS
                and not p.name.startswith(".")
            ]
            pd = str(r["published_at"] or "")[:10]
            if len(pd) == 10:
                dates.append(pd)
            new_articles.append({"row": dict(r), "group": grp, "files": matched})
    finally:
        con.close()

    previous = load_item_index(repo_root / "catalog" / "items_archive.jsonl")
    comments = []
    frozen_root = tmp_dir / "archive_files/data/archive"
    carrier_files = {}
    for kind, entries, key_col in (("video", new_videos, "video_id"),
                                   ("dynamic", new_dynamics, "dynamic_id"),
                                   ("article", new_articles, "cv_id")):
        for item in entries:
            row, grp = item["row"], item["group"]
            oid = str(row.get("aid") or row[key_col]) if kind == "video" else str(row.get("comment_oid") or row[key_col])
            files = freeze_files(item["files"], dl_root, frozen_root, preserve_bytes=preserve_published_files)
            cfiles = [f for f in files if ".comments." in f.name.lower() or f.name.lower() in {"comments.md", "comments.json"}]
            carrier_files[(grp, kind, oid)] = cfiles
            item["files"] = [f for f in files if f not in cfiles]
            item["entity_record"] = entity_record(grp, kind, str(row[key_col]), row,
                item["files"], frozen_root, file_prefix="data/archive/", comment_oid=oid)
    if not preserve_published_files:
        from export_policy import synchronize_comment_files
        # Keep physical paths parallel to their full archive names for this seam.
        file_map = {"data/archive/" + path.relative_to(frozen_root).as_posix(): path
                    for path in frozen_root.rglob("*") if path.is_file()} if frozen_root.exists() else {}
        synchronize_comment_files(snap_db, file_map, staging_root=frozen_root.parents[1])
        for carrier, paths in list(carrier_files.items()):
            grp, kind, oid = carrier
            generated = frozen_root / GROUP_PLATFORMS[grp] / grp / "comments"
            carrier_files[carrier] = paths + [path for path in generated.glob(f"{kind}-{oid}.comments.*") if path.is_file()]
    con = sqlite3.connect(f"file:{snap_db}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    try:
        carriers = {(str(r[0]), str(r[1]), str(r[2])) for r in con.execute(
            "SELECT DISTINCT target_id,carrier_kind,oid FROM comments WHERE target_id IN (?,?)", ALLOWED_GROUPS)}
        carriers.update(carrier_files)
        for old in previous.values():
            if old.get("entity_type") == "comments":
                carriers.add((old["group"], old["carrier_kind"], old["oid"]))
        for grp, kind, oid in sorted(carriers):
            rows = [dict(r) for r in con.execute(
                "SELECT * FROM comments WHERE target_id=? AND carrier_kind=? AND oid=? ORDER BY rpid", (grp,kind,oid))]
            files = list(carrier_files.get((grp,kind,oid), []))
            generated = frozen_root / GROUP_PLATFORMS[grp] / grp / "comments"
            files = sorted(set(files) | {path for path in generated.glob(f"{kind}-{oid}.comments.*") if path.is_file()})
            record = entity_record(grp, "comments", f"{kind}:{oid}", rows, files,
                frozen_root, file_prefix="data/archive/", carrier_kind=kind, oid=oid,
                comment_stats={"comments":len(rows), "carriers":int(bool(rows)),
                    "pinned":sum(int(r.get("is_pinned") or 0) for r in rows),
                    "up_comments":sum(int(r.get("is_up") or 0) for r in rows),
                    "date_max":max((str(r.get("published_at") or "")[:10] for r in rows), default="")})
            comments.append({"group":grp, "carrier_kind":kind, "oid":oid,
                             "files":files, "entity_record":record})
    finally:
        con.close()
    new_videos = choose_changes(new_videos, previous)
    new_dynamics = choose_changes(new_dynamics, previous)
    new_articles = choose_changes(new_articles, previous)
    comments = choose_changes(comments, previous)
    if not (new_videos or new_dynamics or new_articles or comments):
        return None
    groups = sorted({x["group"] for entries in (new_videos,new_dynamics,new_articles,comments) for x in entries})
    if not dates:
        dates = [datetime.now(timezone.utc).strftime("%Y-%m-%d")]
    dates.sort()
    return {"snapshot_db":snap_db, "dl_root":frozen_root,
            "dependency":release_dependency(repo_root,"archive"),
            "videos":new_videos,"dynamics":new_dynamics,"articles":new_articles,
            "comments":comments,"groups":groups,"date_start":dates[0],"date_end":dates[-1]}


def classify_archive_file(group: str, rel: str) -> str:
    parts = rel.split("/")
    name_lower = parts[-1].lower()
    ext = Path(name_lower).suffix

    if group == "bili_23191782":
        if parts[0] == "comments":
            if name_lower.endswith(".json"):
                return "comments-json"
            if name_lower.endswith(".md"):
                return "md"
        if parts[0] == "profile":
            return "md"
        if parts[0] in ("dynamics", "articles"):
            if "images" in parts[1:-1] or ext in IMAGE_EXTENSIONS:
                return "images"
            if name_lower == "comments.json":
                return "comments-json"
            if name_lower in ("dynamic.json", "article.json"):
                return "meta-json"
            if name_lower in ("dynamic.md", "article.md", "comments.md"):
                return "md"
            raise RuntimeError(f"Unclassified file in {group}/{parts[0]}: {rel}")
        if len(parts) == 1:
            if name_lower.endswith(".comments.md"):
                return "md"
            if name_lower.endswith(".comments.json"):
                return "comments-json"
            if name_lower.endswith(".info.json"):
                return "meta-json"
            if ext == ".srt":
                return "platform-srt"
            if ext in IMAGE_EXTENSIONS:
                return "images"
            raise RuntimeError(f"Unclassified root file in {group}: {rel}")
        raise RuntimeError(f"Unexpected subdirectory in {group}: {rel}")

    if group == "yt_wujixuanshi":
        if name_lower.endswith(".md"):
            return "md"
        if ext in IMAGE_EXTENSIONS:
            return "images"
        if (
            name_lower.endswith(".info.json")
            or ext == ".srt"
            or name_lower.endswith(".comments.json")
        ):
            return "raw"
        raise RuntimeError(f"Unclassified file in {group}: {rel}")

    raise ValueError(f"Unsupported group: {group}")


def rebuild_delta_fts(conn: sqlite3.Connection) -> None:
    """Derive FTS from the exported rows, never from an upstream stale index."""
    conn.row_factory = sqlite3.Row
    conn.execute("DELETE FROM search_fts")
    def insert(group, kind, item_id, title, body, date, url):
        conn.execute("INSERT INTO search_fts(target_id,kind,item_id,display_title,title,body,published_at,source_url) VALUES(?,?,?,?,?,?,?,?)",
                     (group,kind,item_id,title or "",title or "",body or "",date or "",url or ""))
    for row in conn.execute("SELECT * FROM videos").fetchall():
        group, vid = row["target_id"], row["video_id"]
        url = row["webpage_url"] or make_source_url(group,vid)
        insert(group,"video",vid,row["title"],row["description"],row["upload_date"],url)
        if row["subtitle_text"]:
            insert(group,"subtitle",vid,row["title"],row["subtitle_text"],row["upload_date"],url)
    for row in conn.execute("SELECT * FROM dynamics").fetchall():
        insert(row["target_id"],"dynamic",row["dynamic_id"],row["author_name"],row["text_content"] or row["markdown_content"],row["published_at"],f"https://t.bilibili.com/{row['dynamic_id']}")
    for row in conn.execute("SELECT * FROM articles").fetchall():
        insert(row["target_id"],"article",row["cv_id"],row["title"],row["text_content"] or row["markdown_content"],row["published_at"],f"https://www.bilibili.com/read/cv{row['cv_id']}")
    for row in conn.execute("SELECT * FROM comments").fetchall():
        key = f"{row['carrier_kind']}:{row['oid']}:{row['rpid']}"
        insert(row["target_id"],"comment",key,row["author_name"],row["content"],row["published_at"],"")


def package_archive_delta(
    delta: dict,
    *,
    tag: str,
    base_tag: str,
    repo: str,
    out_dir: Path,
    max_part_raw_mb: int,
    compresslevel: int,
) -> dict:
    if out_dir.exists():
        shutil.rmtree(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    dl_root: Path = delta["dl_root"]
    groups: list[str] = delta["groups"]
    date_start: str = delta["date_start"]
    date_end: str = delta["date_end"]
    max_raw_bytes = max_part_raw_mb * 1024 * 1024

    buckets_by_group: dict[str, dict[str, list[tuple[Path, str]]]] = {
        g: defaultdict(list) for g in groups
    }
    seen_files: dict[str, set[str]] = {g: set() for g in groups}

    for entry_list in (delta["videos"], delta["dynamics"], delta["articles"], delta.get("comments", [])):
        for item in entry_list:
            grp = item["group"]
            platform = GROUP_PLATFORMS[grp]
            groot = dl_root / platform / grp
            prefix = f"data/archive/{platform}/{grp}"
            for fp in item["files"]:
                rel = fp.relative_to(groot).as_posix()
                if rel in seen_files[grp]:
                    continue
                seen_files[grp].add(rel)
                verify_text_file_sanitized(fp)
                bname = classify_archive_file(grp, rel)
                buckets_by_group[grp][bname].append((fp, f"{prefix}/{rel}"))

    tier_map = {
        "md": ("light", "markdown+profile"),
        "images": ("images", "images"),
        "meta-json": ("raw", "meta-json"),
        "platform-srt": ("raw", "platform-srt"),
        "comments-json": ("raw", "comments-json"),
        "raw": ("raw", "meta-json+platform-srt"),
    }

    assets: list[dict] = []
    for grp in groups:
        for bname in ("md", "images", "meta-json", "platform-srt", "comments-json", "raw"):
            entries = sorted(buckets_by_group[grp].get(bname, []), key=lambda x: x[1])
            if not entries:
                continue
            tier, kind = tier_map[bname]
            parts = split_entries_by_raw_size(entries, max_raw_bytes)
            for idx, part in enumerate(parts, 1):
                suffix = "" if len(parts) == 1 else f"-part{idx:02d}"
                arc_path = out_dir / f"{tag}-{grp}-{bname}{suffix}.tar.gz"
                fcnt, rbytes = build_tar_gz(arc_path, part, compresslevel=compresslevel)
                assets.append(
                    {
                        "name": arc_path.name,
                        "module": "archive",
                        "group": grp,
                        "tier": tier,
                        "kind": kind,
                        "files": fcnt,
                        "raw_bytes": rbytes,
                        "archive_bytes": arc_path.stat().st_size,
                        "sha256": sha256_file(arc_path),
                    }
                )

    video_csv_by_group: dict[str, list[dict]] = defaultdict(list)
    dyn_csv_by_group: dict[str, list[dict]] = defaultdict(list)
    art_csv_by_group: dict[str, list[dict]] = defaultdict(list)
    cmt_stats_by_group_kind: dict[tuple[str, str], dict] = defaultdict(
        lambda: {"comments": 0, "carriers": set(), "pinned": 0, "up_comments": 0, "date_max": ""}
    )
    db_counts = {"videos": 0, "dynamics": 0, "articles": 0, "comments": 0, "search_fts": 0}

    with tempfile.TemporaryDirectory(prefix="wmz_arc_db_") as td:
        db_suffix = tag.removeprefix("archive-delta-").replace(".", "-")
        delta_db = Path(td) / f"biliyt-{db_suffix}.db"
        scon = sqlite3.connect(f"file:{delta['snapshot_db']}?mode=ro", uri=True)
        scon.row_factory = sqlite3.Row
        dcon = sqlite3.connect(str(delta_db))
        try:
            for ddl in BILIYT_DDL:
                dcon.execute(ddl)
            dcon.execute(
                "INSERT INTO schema_migrations(version, applied_at, description) VALUES (?, ?, ?)",
                (
                    1,
                    datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                    f"Sanitized biliyt archive delta ({date_start} ~ {date_end})",
                ),
            )

            video_cols = [
                "target_id", "platform", "video_id", "aid", "title", "description",
                "uploader", "upload_date", "duration", "view_count", "like_count",
                "comment_count", "webpage_url", "subtitle_text", "video_relpath",
                "info_json_relpath", "subtitle_relpath", "thumbnail_relpath",
                "raw_json", "archived_at", "updated_at",
            ]
            dyn_cols = [
                "target_id", "dynamic_id", "dynamic_type", "published_at", "pub_ts",
                "author_name", "text_content", "markdown_content", "is_forward",
                "orig_dynamic_id", "orig_text", "like_count", "comment_count",
                "forward_count", "comment_oid", "comment_type", "images_json",
                "folder_relpath", "raw_json", "archived_at",
            ]
            art_cols = [
                "target_id", "cv_id", "opus_id", "title", "category", "published_at",
                "pub_ts", "summary", "text_content", "markdown_content", "words",
                "view_count", "like_count", "reply_count", "images_json",
                "folder_relpath", "raw_json", "archived_at",
            ]
            cmt_cols = [
                "target_id", "carrier_kind", "oid", "rtype", "rpid", "root_rpid",
                "author_mid", "author_name", "is_up", "is_pinned", "has_up_reply",
                "content", "like_count", "ctime", "published_at", "fetched_at",
            ]

            carrier_oids: list[tuple[str, str, str]] = []
            wanted_fts_direct: set[tuple[str, str]] = set()

            for item in delta["videos"]:
                r = item["row"]
                dcon.execute(
                    f"INSERT OR REPLACE INTO videos({','.join(video_cols)}) VALUES ({','.join('?' for _ in video_cols)})",
                    [r.get(c) for c in video_cols],
                )
                db_counts["videos"] += 1
                wanted_fts_direct.add((r["target_id"], str(r["video_id"])))
                if r.get("aid"):
                    carrier_oids.append((r["target_id"], "video", str(r["aid"])))

            for item in delta["dynamics"]:
                r = item["row"]
                dcon.execute(
                    f"INSERT OR REPLACE INTO dynamics({','.join(dyn_cols)}) VALUES ({','.join('?' for _ in dyn_cols)})",
                    [r.get(c) for c in dyn_cols],
                )
                db_counts["dynamics"] += 1
                did = str(r["dynamic_id"])
                wanted_fts_direct.add((r["target_id"], did))
                oid = str(r.get("comment_oid") or did)
                carrier_oids.append((r["target_id"], "dynamic", oid))

            for item in delta["articles"]:
                r = item["row"]
                dcon.execute(
                    f"INSERT OR REPLACE INTO articles({','.join(art_cols)}) VALUES ({','.join('?' for _ in art_cols)})",
                    [r.get(c) for c in art_cols],
                )
                db_counts["articles"] += 1
                cv = str(r["cv_id"])
                wanted_fts_direct.add((r["target_id"], cv))
                carrier_oids.append((r["target_id"], "article", cv))

            carrier_oids = sorted(set(carrier_oids) | {
                (item["group"], item["carrier_kind"], item["oid"])
                for item in delta.get("comments", [])})
            cmt_count_by_carrier: dict[tuple[str, str, str], int] = defaultdict(int)
            wanted_cmt_prefixes: set[tuple[str, str]] = set()
            for tid, ckind, oid in carrier_oids:
                wanted_cmt_prefixes.add((tid, f"{ckind}:{oid}:"))
                rows = scon.execute(
                    f"SELECT {','.join(cmt_cols)} FROM comments "
                    "WHERE target_id = ? AND carrier_kind = ? AND oid = ?",
                    (tid, ckind, oid),
                ).fetchall()
                for cr in rows:
                    dcon.execute(
                        f"INSERT OR REPLACE INTO comments({','.join(cmt_cols)}) VALUES ({','.join('?' for _ in cmt_cols)})",
                        [cr[c] for c in cmt_cols],
                    )
                    db_counts["comments"] += 1
                    cmt_count_by_carrier[(tid, ckind, oid)] += 1
                    st = cmt_stats_by_group_kind[(tid, ckind)]
                    st["comments"] += 1
                    st["carriers"].add(oid)
                    st["pinned"] += int(cr["is_pinned"] or 0)
                    st["up_comments"] += int(cr["is_up"] or 0)
                    pd = str(cr["published_at"] or "")[:10]
                    if pd > st["date_max"]:
                        st["date_max"] = pd

            rebuild_delta_fts(dcon)
            db_counts["search_fts"] = dcon.execute("SELECT COUNT(*) FROM search_fts").fetchone()[0]

            from export_policy import sanitize_database
            sanitize_database(dcon)
            dcon.commit()
            dcon.execute("PRAGMA journal_mode = DELETE")
            dcon.execute("PRAGMA optimize")
            dcon.execute("VACUUM")

            for item in delta["videos"]:
                r = item["row"]
                grp = item["group"]
                vid = str(r["video_id"])
                aid = str(r.get("aid") or "")
                has_srt = bool(r.get("subtitle_relpath")) or any(
                    f.suffix.lower() == ".srt" for f in item["files"]
                )
                row_dict = {
                    "video_id": vid,
                    "upload_date": r.get("upload_date") or "",
                    "title": r.get("title") or "",
                    "duration_sec": (
                        round(float(r["duration"]), 1)
                        if r.get("duration") is not None
                        else ""
                    ),
                    "view_count": r["view_count"] if r.get("view_count") is not None else "",
                    "like_count": r["like_count"] if r.get("like_count") is not None else "",
                    "comment_count": r["comment_count"] if r.get("comment_count") is not None else "",
                    "has_platform_srt": 1 if has_srt else 0,
                    "source_url": r.get("webpage_url") or make_source_url(grp, vid),
                }
                if grp == "bili_23191782":
                    row_dict["aid"] = aid
                    row_dict["archived_comments"] = cmt_count_by_carrier.get(
                        (grp, "video", aid), 0
                    )
                video_csv_by_group[grp].append(row_dict)

            for item in delta["dynamics"]:
                r = item["row"]
                grp = item["group"]
                did = str(r["dynamic_id"])
                oid = str(r.get("comment_oid") or did)
                try:
                    imgs = json.loads(r.get("images_json") or "[]")
                except Exception:
                    imgs = []
                dyn_csv_by_group[grp].append(
                    {
                        "dynamic_id": did,
                        "published_at": r.get("published_at") or "",
                        "dynamic_type": r.get("dynamic_type") or "",
                        "is_forward": int(r.get("is_forward") or 0),
                        "like_count": r["like_count"] if r.get("like_count") is not None else "",
                        "comment_count": r["comment_count"] if r.get("comment_count") is not None else "",
                        "forward_count": r["forward_count"] if r.get("forward_count") is not None else "",
                        "archived_comments": cmt_count_by_carrier.get((grp, "dynamic", oid), 0),
                        "image_count": len(imgs),
                        "text_preview": clean_preview(r.get("text_content"), 120),
                        "source_url": f"https://t.bilibili.com/{did}",
                    }
                )

            for item in delta["articles"]:
                r = item["row"]
                grp = item["group"]
                cv = str(r["cv_id"])
                try:
                    imgs = json.loads(r.get("images_json") or "[]")
                except Exception:
                    imgs = []
                art_csv_by_group[grp].append(
                    {
                        "cv_id": cv,
                        "opus_id": r.get("opus_id") or "",
                        "published_at": r.get("published_at") or "",
                        "title": r.get("title") or "",
                        "category": r.get("category") or "",
                        "words": r["words"] if r.get("words") is not None else "",
                        "view_count": r["view_count"] if r.get("view_count") is not None else "",
                        "like_count": r["like_count"] if r.get("like_count") is not None else "",
                        "reply_count": r["reply_count"] if r.get("reply_count") is not None else "",
                        "archived_comments": cmt_count_by_carrier.get((grp, "article", cv), 0),
                        "image_count": len(imgs),
                        "summary_preview": clean_preview(r.get("summary"), 120),
                        "source_url": f"https://www.bilibili.com/read/cv{cv}",
                    }
                )
        finally:
            dcon.close()
            scon.close()

        verify_db_sanitized(
            delta_db,
            ("videos", "dynamics", "articles", "comments", "search_fts", "sync_runs"),
            {
                "videos": "target_id",
                "dynamics": "target_id",
                "articles": "target_id",
                "comments": "target_id",
                "search_fts": "target_id",
            },
        )

        db_arc = out_dir / f"{tag}-biliyt-db.tar.gz"
        fcnt, rbytes = build_tar_gz(
            db_arc, [(delta_db, f"data/db/deltas/{delta_db.name}")], compresslevel=compresslevel
        )
        assets.append(
            {
                "name": db_arc.name,
                "module": "archive",
                "group": "_meta",
                "tier": "light",
                "kind": "sqlite-db",
                "files": fcnt,
                "raw_bytes": rbytes,
                "archive_bytes": db_arc.stat().st_size,
                "sha256": sha256_file(db_arc),
            }
        )

    oversized = [a for a in assets if a["archive_bytes"] >= GITHUB_ASSET_LIMIT_BYTES]
    if oversized:
        raise RuntimeError(f"Archive delta assets exceed 2 GiB cap: {oversized}")

    manifest = {
        "schema_version": 1,
        "release_type": "delta",
        "base_tag": delta["dependency"]["base_tag"],
        "date_range": {"start": date_start, "end": date_end},
        "tag": tag,
        "repo": repo,
        "created_at_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "modules": ["archive"],
        "groups": groups,
        "total_archive_bytes": sum(a["archive_bytes"] for a in assets),
        "total_raw_bytes": sum(a["raw_bytes"] for a in assets),
        "assets": assets,
    }
    change_records = finalize_delta_manifest(manifest, delta, out_dir)
    manifest_path = out_dir / "MANIFEST.json"
    manifest_path.write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    sums = [f"{a['sha256']}  {a['name']}" for a in assets]
    sums.append(f"{sha256_file(out_dir / 'CHANGES.jsonl')}  CHANGES.jsonl")
    sums.append(f"{sha256_file(manifest_path)}  {manifest_path.name}")
    (out_dir / "SHA256SUMS.txt").write_text("\n".join(sums) + "\n", encoding="utf-8")

    light_b = sum(a["archive_bytes"] for a in assets if a["tier"] == "light")
    full_b = manifest["total_archive_bytes"]
    notes = [
        f"## [归档 · 增量] {date_start} ~ {date_end}",
        "",
        f"- **Tag**：`{tag}`",
        "- **恢复器要求**：使用支持 manifest v2、CHANGES.jsonl 与发布依赖链的当前 scripts/restore.py。",
        f"- **类型**：增量补充（基线：[`{base_tag}`](https://github.com/{repo}/releases/tag/{base_tag})）",
        f"- **时间跨度**：`{date_start}` ~ `{date_end}`",
        "- **内容说明**：覆盖本期新增的视频元信息/封面/平台字幕、动态、专栏、精选评论及脱敏增量 SQLite（含 FTS5 索引行）。",
        "",
        "### 覆盖统计",
        "",
        "| 新增视频 | 新增动态 | 新增专栏 | 新增精选评论 | 新增 FTS5 行 |",
        "| ---: | ---: | ---: | ---: | ---: |",
        f"| {db_counts['videos']:,} | {db_counts['dynamics']:,} | {db_counts['articles']:,} | {db_counts['comments']:,} | {db_counts['search_fts']:,} |",
        "",
        "### 快速下载与还原",
        "",
        "```bash",
        "# 一键还原最新基线 + 全部增量（自动合并 biliyt.db 与 FTS5）",
        "python scripts/restore.py --modules archive --preset light",
        "",
        "# 仅拉取本期增量并合入已有 data/",
        f"python scripts/restore.py --tag {tag} --preset light  # {format_size(light_b)}",
        f"python scripts/restore.py --tag {tag} --preset full   # {format_size(full_b)}",
        "```",
        "",
        "### 资产清单",
        "",
        "| Asset | Group | Tier | Type | Files | Raw Size | Archive Size |",
        "|---|---|---|---|---:|---:|---:|",
    ]
    for a in assets:
        notes.append(
            f"| `{a['name']}` | `{a['group']}` | `{a['tier']}` | {a['kind']} | "
            f"{a['files']:,} | {format_size(a['raw_bytes'])} | {format_size(a['archive_bytes'])} |"
        )
    notes.extend(
        [
            "",
            f"**总计**：{len(assets)} 个归档分包 | 原始体积 {format_size(manifest['total_raw_bytes'])} → 压缩体积 {format_size(full_b)}",
            "",
            "### 完整性校验",
            "",
            "```bash",
            "sha256sum -c SHA256SUMS.txt",
            "```",
            "",
            f"完整在线目录见仓库内 [`catalog/`](https://github.com/{repo}/tree/main/catalog)，内容权利声明见 [`CONTENT-RIGHTS.md`](https://github.com/{repo}/blob/main/CONTENT-RIGHTS.md)。",
        ]
    )
    (out_dir / "RELEASE_NOTES.md").write_text("\n".join(notes) + "\n", encoding="utf-8")

    cmt_summary = {
        k: {
            "comments": v["comments"],
            "carriers": len(v["carriers"]),
            "pinned": v["pinned"],
            "up_comments": v["up_comments"],
            "date_max": v["date_max"],
        }
        for k, v in cmt_stats_by_group_kind.items()
    }
    bucket_file_counts = {
        grp: {b: len(v) for b, v in bmap.items()}
        for grp, bmap in buckets_by_group.items()
    }
    return {
        "module": "archive",
        "change_records": change_records,
        "tag": tag,
        "title": f"[归档 · 增量] {date_start} ~ {date_end}",
        "out_dir": out_dir,
        "manifest": manifest,
        "date_start": date_start,
        "date_end": date_end,
        "db_counts": db_counts,
        "video_csv_by_group": dict(video_csv_by_group),
        "dyn_csv_by_group": dict(dyn_csv_by_group),
        "art_csv_by_group": dict(art_csv_by_group),
        "cmt_summary": cmt_summary,
        "bucket_file_counts": bucket_file_counts,
    }


# ---------------------------------------------------------------------------
# Repo Metadata, Smoke Verification, and Atomic GitHub Publishing
# ---------------------------------------------------------------------------


def smoke_verify_release(out_dir: Path, repo_root: Path) -> None:
    """Run offline scripts/restore.py against staged assets before publishing."""
    restore_script = repo_root / "scripts" / "restore.py"
    with tempfile.TemporaryDirectory(prefix="wmz_smoke_") as td:
        cmd = [
            sys.executable,
            str(restore_script),
            "--src-dir",
            str(out_dir),
            "--preset",
            "full",
            "--dest",
            td,
        ]
        proc = subprocess.run(cmd, capture_output=True, text=True)
        if proc.returncode != 0:
            raise RuntimeError(
                f"Offline restore smoke test FAILED for {out_dir.name}:\n"
                f"{proc.stdout}\n{proc.stderr}"
            )


def merge_csv(
    csv_path: Path,
    new_rows: list[dict],
    key_col: str,
    sort_key,
    reverse: bool = False,
) -> list[dict]:
    if not csv_path.is_file():
        raise FileNotFoundError(f"Expected existing catalog CSV: {csv_path}")
    with csv_path.open("r", encoding="utf-8", newline="") as f:
        reader = csv.DictReader(f)
        fieldnames = list(reader.fieldnames or [])
        existing = list(reader)

    by_key = {r[key_col]: r for r in existing}
    for r in new_rows:
        by_key[r[key_col]] = {k: r.get(k, "") for k in fieldnames}
    merged = sorted(by_key.values(), key=sort_key, reverse=reverse)
    with csv_path.open("w", encoding="utf-8", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(merged)
    verify_text_file_sanitized(csv_path)
    return merged


def update_repo_metadata(
    repo_root: Path,
    asr_pkg: dict | None,
    arc_pkg: dict | None,
) -> None:
    stats_path = repo_root / "catalog" / "stats.json"
    stats = json.loads(stats_path.read_text(encoding="utf-8"))
    delta_tags = dict(stats.get("delta_tags") or {"asr": [], "archive": []})

    for stream, package in (("asr", asr_pkg), ("archive", arc_pkg)):
        if package is None:
            continue
        if package["tag"] in delta_tags.get(stream, []):
            # A recovered publication can replay this callback. Never count twice.
            if stream == "asr":
                asr_pkg = None
            else:
                arc_pkg = None
            continue
        index_path = repo_root / "catalog" / f"items_{stream}.jsonl"
        records = load_item_index(index_path)
        for record in package["change_records"]:
            records[record["entity_key"]] = {k: v for k,v in record.items() if k != "operation"}
        write_item_index(index_path, records)
        update_release_index(repo_root, package["manifest"], package["out_dir"] / "MANIFEST.json")
    if asr_pkg is None and arc_pkg is None:
        return

    if asr_pkg is not None:
        tag = asr_pkg["tag"]
        m_dest = repo_root / "manifests" / tag
        m_dest.mkdir(parents=True, exist_ok=True)
        for fn in ("MANIFEST.json", "SHA256SUMS.txt", "CHANGES.jsonl"):
            shutil.copy2(asr_pkg["out_dir"] / fn, m_dest / fn)
            verify_text_file_sanitized(m_dest / fn)

        asr_mod = stats["modules"]["asr"]
        for grp, new_rows in asr_pkg["csv_rows_by_group"].items():
            csv_path = repo_root / "catalog" / f"asr_{grp}.csv"
            merged = merge_csv(
                csv_path,
                new_rows,
                key_col="video_id",
                sort_key=lambda r: (
                    r.get("upload_date") or "",
                    r.get("txt_rel_path") or "",
                    r.get("video_id") or "",
                ),
            )
            gstat = asr_mod["groups"][grp]
            total_sec = sum(
                float(r["duration_sec"]) for r in merged if r.get("duration_sec")
            )
            dates = [r["upload_date"] for r in merged if r.get("upload_date")]
            gstat["db_records"] = len(merged)
            gstat["asr_done_records"] = sum(
                1 for r in merged if r.get("asr_status") == "done"
            )
            gstat["duration_hours"] = round(total_sec / 3600.0, 2)
            if dates:
                gstat["date_min"] = min(dates)
                gstat["date_max"] = max(dates)
            gstat["files"] = {
                "txt": len({r["txt_rel_path"] for r in merged if r.get("txt_rel_path")}),
                "srt": len({r["srt_rel_path"] for r in merged if r.get("srt_rel_path")}),
                "json": len({r["json_rel_path"] for r in merged if r.get("json_rel_path")}),
            }

        if tag not in delta_tags.setdefault("asr", []):
            delta_tags["asr"].append(tag)
        asr_mod["delta_tags"] = list(delta_tags["asr"])
        all_g = asr_mod["groups"].values()
        asr_mod["total_db_records"] = sum(g["db_records"] for g in all_g)
        asr_mod["total_txt_files"] = sum(g["files"]["txt"] for g in all_g)
        asr_mod["total_srt_files"] = sum(g["files"]["srt"] for g in all_g)
        asr_mod["total_json_files"] = sum(g["files"]["json"] for g in all_g)
        asr_mod["total_duration_hours"] = round(
            sum(g["duration_hours"] for g in all_g), 2
        )
        max_dates = [g["date_max"] for g in all_g if g.get("date_max")]
        if max_dates:
            asr_mod["content_date_max"] = max(max_dates)

    if arc_pkg is not None:
        tag = arc_pkg["tag"]
        m_dest = repo_root / "manifests" / tag
        m_dest.mkdir(parents=True, exist_ok=True)
        for fn in ("MANIFEST.json", "SHA256SUMS.txt", "CHANGES.jsonl"):
            shutil.copy2(arc_pkg["out_dir"] / fn, m_dest / fn)
            verify_text_file_sanitized(m_dest / fn)

        arc_mod = stats["modules"]["archive"]
        for grp, new_rows in arc_pkg["video_csv_by_group"].items():
            csv_path = repo_root / "catalog" / f"videos_{grp}.csv"
            merged = merge_csv(
                csv_path,
                new_rows,
                key_col="video_id",
                sort_key=lambda r: r.get("video_id") or "",
                reverse=False,
            )
            merged.sort(key=lambda r: r.get("upload_date") or "", reverse=True)
            with csv_path.open("w", encoding="utf-8", newline="") as f:
                writer = csv.DictWriter(f, fieldnames=list(merged[0].keys()))
                writer.writeheader()
                writer.writerows(merged)
            verify_text_file_sanitized(csv_path)

            gv = arc_mod["groups"][grp]["videos"]
            gv["count"] = len(merged)
            vdates = [r["upload_date"] for r in merged if len(r.get("upload_date") or "") == 10]
            if vdates:
                gv["date_max"] = max(vdates)
            gv["platform_srt_files"] = sum(str(r.get("has_platform_srt")) == "1" for r in merged)

        for grp, new_rows in arc_pkg["dyn_csv_by_group"].items():
            csv_path = repo_root / "catalog" / f"dynamics_{grp}.csv"
            merged = merge_csv(
                csv_path,
                new_rows,
                key_col="dynamic_id",
                sort_key=lambda r: (r.get("published_at") or "", r.get("dynamic_id") or ""),
                reverse=True,
            )
            gd = arc_mod["groups"][grp]["dynamics"]
            gd["count"] = len(merged)
            ddates = [r["published_at"][:10] for r in merged if len(r.get("published_at") or "") >= 10]
            if ddates:
                gd["date_max"] = max(ddates)

        for grp, new_rows in arc_pkg["art_csv_by_group"].items():
            csv_path = repo_root / "catalog" / f"articles_{grp}.csv"
            merged = merge_csv(
                csv_path,
                new_rows,
                key_col="cv_id",
                sort_key=lambda r: (r.get("published_at") or "", r.get("cv_id") or ""),
                reverse=True,
            )
            ga = arc_mod["groups"][grp]["articles"]
            ga["count"] = len(merged)
            adates = [r["published_at"][:10] for r in merged if len(r.get("published_at") or "") >= 10]
            if adates:
                ga["date_max"] = max(adates)


        if tag not in delta_tags.setdefault("archive", []):
            delta_tags["archive"].append(tag)
        arc_mod["delta_tags"] = list(delta_tags["archive"])
        all_g = arc_mod["groups"].values()
        arc_mod["total_videos"] = sum(g["videos"]["count"] for g in all_g)
        arc_mod["total_dynamics"] = sum(g.get("dynamics", {}).get("count", 0) for g in all_g)
        arc_mod["total_articles"] = sum(g.get("articles", {}).get("count", 0) for g in all_g)
        arc_mod["total_comments"] = sum(
            g["videos"]["comments"].get("comments", 0)
            + g.get("dynamics", {}).get("comments", {}).get("comments", 0)
            + g.get("articles", {}).get("comments", {}).get("comments", 0)
            for g in all_g
        )
        arc_mod["total_images"] = sum(g.get("images_files", 0) for g in all_g)
        arc_mod["total_platform_srt_files"] = sum(
            g["videos"].get("platform_srt_files", 0) for g in all_g
        )
        arc_mod["content_date_max"] = max(
            str(arc_mod.get("content_date_max") or ""), arc_pkg["date_end"]
        )

    recompute_index_stats(repo_root, stats)
    stats["delta_tags"] = delta_tags
    stats["updated_at_utc"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    stats_path.write_text(
        json.dumps(stats, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    verify_text_file_sanitized(stats_path)
    update_readme_snapshot_section(repo_root, stats)


def recompute_index_stats(repo_root: Path, stats: dict) -> None:
    """Count the union of published entity states; shared files count once."""
    for stream in ("asr", "archive"):
        records = load_item_index(repo_root / "catalog" / f"items_{stream}.jsonl")
        if not records:
            continue
        mod = stats["modules"][stream]
        for group, gstat in mod["groups"].items():
            selected = [r for r in records.values() if r["group"] == group]
            if not selected:
                continue
            files = {path:size for record in selected for path,size in record.get("file_sizes",{}).items()}
            if stream == "asr":
                gstat["raw_bytes"] = {ext:sum(size for path,size in files.items() if path.endswith("."+ext)) for ext in ("txt","srt","json")}
                continue
            gstat["total_files"] = len(files)
            gstat["images_files"] = sum(Path(path).suffix.lower() in IMAGE_EXTENSIONS for path in files)
            videos = gstat["videos"]
            videos["info_json_files"] = sum(path.endswith(".info.json") for path in files)
            videos["platform_srt_files"] = sum(path.endswith(".srt") for path in files)
            for kind, section in (("video","videos"),("dynamic","dynamics"),("article","articles")):
                carriers = [r for r in selected if r.get("entity_type") == "comments" and r.get("carrier_kind") == kind]
                if carriers:
                    cstat = gstat.setdefault(section, {}).setdefault("comments", {})
                    for key in ("comments","carriers","pinned","up_comments"):
                        cstat[key] = sum(r.get("comment_stats",{}).get(key,0) for r in carriers)
                    cstat["date_max"] = max((r.get("comment_stats",{}).get("date_max","") for r in carriers), default="")
        if stream == "archive":
            for kind, catalog_prefix, id_col in (("video","videos","video_id"),("dynamic","dynamics","dynamic_id"),("article","articles","cv_id")):
                for group in ALLOWED_GROUPS:
                    path = repo_root / "catalog" / f"{catalog_prefix}_{group}.csv"
                    if not path.is_file():
                        continue
                    with path.open(encoding="utf-8", newline="") as handle:
                        reader = csv.DictReader(handle)
                        fields, rows = list(reader.fieldnames or []), list(reader)
                    if "archived_comments" not in fields:
                        continue
                    for row in rows:
                        parent = records.get(f"{group}:{kind}:{row[id_col]}", {})
                        oid = str(parent.get("comment_oid") or (row.get("aid") if kind == "video" else row[id_col]) or "")
                        carrier = records.get(f"{group}:comments:{kind}:{oid}")
                        if carrier:
                            row["archived_comments"] = carrier.get("comment_stats",{}).get("comments",0)
                    with path.open("w", encoding="utf-8", newline="") as handle:
                        writer = csv.DictWriter(handle, fieldnames=fields)
                        writer.writeheader()
                        writer.writerows(rows)
        if stream == "archive":
            groups = mod["groups"].values()
            mod["total_comments"] = sum(g.get(section,{}).get("comments",{}).get("comments",0) for g in groups for section in ("videos","dynamics","articles"))
            mod["total_images"] = sum(g.get("images_files",0) for g in groups)
            mod["total_platform_srt_files"] = sum(g.get("videos",{}).get("platform_srt_files",0) for g in groups)


def update_readme_snapshot_section(repo_root: Path, stats: dict) -> None:
    """Update the bounded snapshot summary block in README.md if markers exist."""
    readme_path = repo_root / "README.md"
    if not readme_path.is_file():
        return
    content = readme_path.read_text(encoding="utf-8")
    if README_TABLE_START not in content or README_TABLE_END not in content:
        return

    repo = DEFAULT_REPO
    asr = stats["modules"]["asr"]
    arc = stats["modules"]["archive"]
    asr_base = asr["latest_tag"]
    arc_base = arc["latest_tag"]
    asr_deltas = asr.get("delta_tags") or []
    arc_deltas = arc.get("delta_tags") or []

    def manifest_range_and_size(tag: str) -> tuple[str, str]:
        mp = repo_root / "manifests" / tag / "MANIFEST.json"
        if not mp.is_file():
            return ("-", "-")
        m = json.loads(mp.read_text(encoding="utf-8"))
        dr = m.get("date_range") or {}
        span = f"{dr.get('start', '?')} ~ {dr.get('end', '?')}" if dr else "-"
        return span, format_size(int(m.get("total_archive_bytes", 0)))

    lines = [
        README_TABLE_START,
        "| 发布流 | 类型与版本 | 时间跨度 | 覆盖内容 | 在线目录与账本 |",
        "| --- | --- | --- | --- | --- |",
        f"| **ASR 转录** (`asr`) | 基线 [`{asr_base}`](https://github.com/{repo}/releases/tag/{asr_base}) | 2017-12-14 ~ 2026-07-17 | B 站 1,980 条 / 1,530.03h + YouTube 105 条 / 154.29h（共 2,084 组 `.txt`/`.srt`、1,979 份词级 `.json`、`asr_pipeline.db`） | [`asr_bili`](catalog/asr_bili_23191782.csv) · [`asr_yt`](catalog/asr_yt_wujixuanshi.csv) · [`MANIFEST`](manifests/{asr_base}/MANIFEST.json) |",
    ]
    for dtag in asr_deltas:
        span, sz = manifest_range_and_size(dtag)
        lines.append(
            f"| **ASR 转录** (`asr`) | 增量 [`{dtag}`](https://github.com/{repo}/releases/tag/{dtag}) | {span} | 时间段新增语音转录产物与脱敏增量库（压缩 {sz}） | [`MANIFEST`](manifests/{dtag}/MANIFEST.json) |"
        )
    lines.append(
        f"| **多平台归档** (`archive`) | 基线 [`{arc_base}`](https://github.com/{repo}/releases/tag/{arc_base}) | 2017-12-14 ~ 2026-11-27 | 视频元数据 1,797（B 站 1,691 + YT 106）、动态 2,773、专栏 71、精选评论 216,882、平台自带 `.srt` 1,905、图片/封面 4,525、`biliyt.db` | [`videos_bili`](catalog/videos_bili_23191782.csv) · [`videos_yt`](catalog/videos_yt_wujixuanshi.csv) · [`dynamics`](catalog/dynamics_bili_23191782.csv) · [`articles`](catalog/articles_bili_23191782.csv) · [`MANIFEST`](manifests/{arc_base}/MANIFEST.json) |"
    )
    for dtag in arc_deltas:
        span, sz = manifest_range_and_size(dtag)
        lines.append(
            f"| **多平台归档** (`archive`) | 增量 [`{dtag}`](https://github.com/{repo}/releases/tag/{dtag}) | {span} | 时间段新增视频/动态/专栏/评论与增量 FTS5 库（压缩 {sz}） | [`MANIFEST`](manifests/{dtag}/MANIFEST.json) |"
        )
    pol = stats.get("modules", {}).get("polished")
    if isinstance(pol, dict) and pol.get("latest_tag"):
        pol_base = pol["latest_tag"]
        pol_deltas = pol.get("delta_tags") or []
        pol_groups = pol.get("groups") or {}
        pb = pol_groups.get("bili_23191782", {})
        py = pol_groups.get("yt_wujixuanshi", {})
        pol_span = f"{pol.get('content_date_min', '2017-12-14')} ~ {pol.get('content_date_max', '?')}"
        lines.append(
            f"| **润色精校** (`polished`) | 基线 [`{pol_base}`](https://github.com/{repo}/releases/tag/{pol_base}) | {pol_span} | "
            f"B 站 {pb.get('md_files', 0):,} 篇 + YouTube {py.get('md_files', 0):,} 篇（共 {pol.get('total_md_files', 0):,} 份 `# 标题` Markdown 成稿 / {pol.get('total_output_chars', 0):,} 字、`polished.db`） | "
            f"[`polished_bili`](catalog/polished_bili_23191782.csv) · [`polished_yt`](catalog/polished_yt_wujixuanshi.csv) · [`MANIFEST`](manifests/{pol_base}/MANIFEST.json) |"
        )
        for dtag in pol_deltas:
            span, sz = manifest_range_and_size(dtag)
            lines.append(
                f"| **润色精校** (`polished`) | 增量 [`{dtag}`](https://github.com/{repo}/releases/tag/{dtag}) | {span} | 时间段新增或更新的润色成稿与增量索引库（压缩 {sz}） | [`MANIFEST`](manifests/{dtag}/MANIFEST.json) |"
            )
    lines.append("")
    pol_summary = ""
    if isinstance(pol, dict) and pol.get("latest_tag"):
        pol_summary = (
            f"；润色精校共 **{pol.get('total_md_files', 0):,} 份 Markdown（{pol.get('total_db_records', 0):,} 条记录 / "
            f"{pol.get('total_output_chars', 0):,} 字）**（`{pol.get('content_date_min', '2017-12-14')} ~ {pol.get('content_date_max', '?')}`）"
        )
    lines.append(
        f"> 累计覆盖（基线 + 增量）：ASR 共 **{asr['total_db_records']:,} 条 / {asr['total_duration_hours']:,.2f}h**（`2017-12-14 ~ {asr['content_date_max']}`）；"
        f"多平台归档共 **{arc['total_videos']:,} 条视频、{arc['total_dynamics']:,} 条动态、{arc['total_articles']:,} 篇专栏、{arc['total_comments']:,} 条精选评论**"
        f"{pol_summary}。完整统计见 [`catalog/stats.json`](catalog/stats.json)。"
    )
    lines.append(README_TABLE_END)

    start_idx = content.index(README_TABLE_START)
    end_idx = content.index(README_TABLE_END) + len(README_TABLE_END)
    updated = content[:start_idx] + "\n".join(lines) + content[end_idx:]
    readme_path.write_text(updated, encoding="utf-8")


def git_sync_main(repo_root: Path) -> None:
    status = subprocess.run(
        ["git", "status", "--porcelain"],
        cwd=str(repo_root),
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    if status:
        raise RuntimeError(
            f"Refusing to publish with dirty git working tree in {repo_root}:\n{status}"
        )
    run_cmd_with_retry(
        ["git", "pull", "--ff-only", "origin", "main"],
        cwd=repo_root,
        label="git pull --ff-only origin main",
    )


def bootstrap_indexes(published_root: Path, repo_root: Path, wanted: set[str]) -> None:
    """Seed fingerprints only from a completed, indexed offline restore chain.

    The caller must retain the restored files unchanged after restore. This checks
    restore provenance/scopes and manifest pins; it never reads live upstreams.
    """
    from archive_common import load_release_index
    published_root = Path(published_root).resolve()
    state_path = published_root / ".weimingzi-restore.json"
    if not state_path.is_file():
        raise ValueError("Bootstrap requires .weimingzi-restore.json from a full published restore")
    state = json.loads(state_path.read_text(encoding="utf-8"))
    if state.get("schema_version") != 1 or state.get("in_progress"):
        raise ValueError("Bootstrap requires a completed restore with a supported state version")
    release_path = repo_root / "catalog/releases.json"
    index = load_release_index(release_path)
    heads = {}
    for stream in wanted:
        entry = index["streams"][stream]
        chain = [entry["base"]] + entry.get("deltas", [])
        for release in chain:
            restored = state.get("releases", {}).get(release["tag"], {})
            if restored.get("manifest_sha256") != release["manifest_sha256"]:
                raise ValueError(f"Bootstrap restore is missing indexed release {release['tag']} or its manifest pin differs")
            required = {"light", "full", "db"} if stream == "asr" else {"light", "images", "raw", "db"}
            covered = any(scope.get("preset") == "full" and set(ALLOWED_GROUPS).issubset(scope.get("groups", []))
                          and required.issubset(scope.get("tiers", [])) for scope in restored.get("scopes", []))
            if not covered:
                raise ValueError(f"Bootstrap requires full preset and both creator groups for {release['tag']}")
            if any(not (published_root / relative).is_file() for relative in restored.get("files", [])):
                raise ValueError(f"Bootstrap restored files are missing for {release['tag']}")
        chain_tags = {release["tag"] for release in chain}
        extra_tags = {tag for tag in state.get("releases", {}) if tag.startswith(stream + "-")} - chain_tags
        if extra_tags:
            raise ValueError("Bootstrap restore contains releases outside the current indexed chain: " + ", ".join(sorted(extra_tags)))
        heads[stream] = chain[-1]["tag"]
    prepared = {}
    with tempfile.TemporaryDirectory(prefix="wmz_bootstrap_") as temporary:
        scratch = Path(temporary)
        shadow = scratch / "index"
        (shadow / "catalog").mkdir(parents=True)
        shutil.copy2(release_path, shadow / "catalog/releases.json")
        for stream in wanted:
            snap_dir = scratch / stream
            snap_dir.mkdir()
            if stream == "asr":
                db = published_root / "data/db/asr_pipeline.db"
                if not db.is_file():
                    raise ValueError("Bootstrap ASR database is missing")
                result = detect_asr_delta(published_root, shadow, snap_dir, source_db=db, preserve_published_files=True)
            else:
                db = published_root / "data/db/biliyt.db"
                if not db.is_file():
                    raise ValueError("Bootstrap archive database is missing")
                result = detect_archive_delta(published_root, shadow, snap_dir, source_db=db,
                                               downloads_root=published_root / "data/archive", preserve_published_files=True)
            records = []
            if result:
                for key in ("items","videos","dynamics","articles","comments"):
                    for item in result.get(key, []):
                        record = dict(item["entity_record"])
                        record["last_release_tag"] = heads[stream]
                        records.append(record)
            prepared[stream] = records
    for stream, records in prepared.items():
        write_item_index(repo_root / "catalog" / f"items_{stream}.jsonl", records)
        log(f"Bootstrapped {len(records)} {stream} entity fingerprints from verified offline restore at {heads[stream]}")


def prepare_delta_inputs(asr_root: Path, archive_root: Path, wanted: set[str], dest: Path):
    from source_snapshot import create_snapshot
    from export_policy import ALLOWED_EXTENSIONS
    databases = {}
    if "asr" in wanted and (asr_root / "data/pipeline.db").is_file():
        databases["asr"] = asr_root / "data/pipeline.db"
    if "archive" in wanted and (archive_root / "state/biliyt.db").is_file():
        databases["archive"] = archive_root / "state/biliyt.db"
    def discover():
        files = {}
        for stream in databases:
            for group in ALLOWED_GROUPS:
                if stream == "asr":
                    root = asr_root / "data/transcripts" / group
                    prefix = f"asr/data/transcripts/{group}"
                else:
                    root = archive_root / "downloads" / GROUP_PLATFORMS[group] / group
                    prefix = f"archive/downloads/{GROUP_PLATFORMS[group]}/{group}"
                if root.is_dir():
                    for fp in root.rglob("*"):
                        relative = fp.relative_to(root)
                        if fp.is_file() and fp.suffix.lower() in ALLOWED_EXTENSIONS and not any(part.startswith(".") for part in relative.parts):
                            files[f"{prefix}/{relative.as_posix()}"] = fp
        return files
    snapshot = create_snapshot(databases, discover, dest)
    roots = {"asr": dest / "files/asr", "archive": dest / "files/archive"}
    for stream, db in snapshot.databases.items():
        relative = "data/pipeline.db" if stream == "asr" else "state/biliyt.db"
        target = roots[stream] / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(db, target)
    metadata = dict(snapshot.metadata)
    inventory = metadata.pop("files", {})
    metadata["file_count"] = len(inventory)
    metadata["file_inventory_sha256"] = content_digest(inventory)
    return roots["asr"], roots["archive"], metadata


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Automatically detect, package, and publish immutable time-range delta releases."
    )
    parser.add_argument(
        "--module",
        "--modules",
        dest="modules",
        nargs="+",
        choices=("all", "asr", "archive"),
        default=["all"],
        help="Streams to check/package (default: all).",
    )
    parser.add_argument(
        "--asr-root",
        type=Path,
        default=DEFAULT_ASR_ROOT,
        help=f"Upstream qwen3-asr-pipeline root (default: {DEFAULT_ASR_ROOT}).",
    )
    parser.add_argument(
        "--biliyt-root",
        type=Path,
        default=DEFAULT_BILIYT_ROOT,
        help=f"Upstream biliyt-archiver root (default: {DEFAULT_BILIYT_ROOT}).",
    )
    parser.add_argument(
        "--repo-root",
        type=Path,
        default=REPO_ROOT,
        help=f"Local weimingzi_archive clone root (default: {REPO_ROOT}).",
    )
    parser.add_argument(
        "--repo",
        default=DEFAULT_REPO,
        help=f"GitHub repository slug (default: {DEFAULT_REPO}).",
    )
    parser.add_argument(
        "--dist-root",
        type=Path,
        default=None,
        help="Staging directory for .tar.gz assets (default: <repo-root>/release_dist).",
    )
    parser.add_argument(
        "--max-part-raw-mb",
        type=int,
        default=DEFAULT_MAX_PART_RAW_MB,
        help=f"Split archive parts above this raw MB (default: {DEFAULT_MAX_PART_RAW_MB}).",
    )
    parser.add_argument("--level", type=int, default=6, choices=range(1, 10))
    parser.add_argument(
        "--wait-lock-sec",
        type=int,
        default=600,
        help="Max seconds to wait for upstream biliyt/asr locks (default: 600).",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Preview changes without publishing or changing repository metadata; temporary snapshots are created.",
    )
    parser.add_argument(
        "--publish",
        action="store_true",
        help="Publish verified assets, then commit isolated metadata through a recoverable transaction.",
    )
    parser.add_argument(
        "--skip-git-pull",
        action="store_true",
        help="Skip initial `git pull --ff-only origin main` (useful for local tests).",
    )
    parser.add_argument(
        "--keep-dist",
        action="store_true",
        help="Keep release_dist/ staging artifacts after publishing.",
    )

    parser.add_argument("--bootstrap-from", type=Path, metavar="PUBLISHED_RESTORE_ROOT",
        help="Initialize entity indexes from a completed full offline restore matching catalog/releases.json; writes only catalog/items_*.jsonl.")
    parser.add_argument("--resume", metavar="TAG", help="Resume an existing publish transaction without packaging.")
    parser.add_argument("--allow-uninitialized-index", action="store_true",
        help="Explicitly replay all currently available entities when published fingerprint indexes are not initialized; never assumes live upstream was published.")
    args = parser.parse_args()
    if args.dry_run and (args.publish or args.resume or args.bootstrap_from):
        parser.error("--dry-run cannot be combined with --publish, --resume or --bootstrap-from")
    if args.bootstrap_from and (args.publish or args.resume):
        parser.error("--bootstrap-from is a separate offline metadata operation")
    repo_root: Path = args.repo_root.resolve()
    dist_root: Path = (args.dist_root or (repo_root / "release_dist")).resolve()
    wanted = {"asr", "archive"} if "all" in args.modules else set(args.modules)

    pub_lock_fh = None
    if fcntl is not None and not args.dry_run:
        lock_file = Path(tempfile.gettempdir()) / "weimingzi_archive_publish.lock"
        pub_lock_fh = lock_file.open("w")
        try:
            fcntl.flock(pub_lock_fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            log("Another package_delta.py publish process is already running; exiting.")
            return 0

    try:
        if args.bootstrap_from:
            bootstrap_indexes(args.bootstrap_from, repo_root, wanted)
            return 0
        if args.resume or args.publish:
            from publish_state import recover_pending
            recovered = recover_pending(repo_root, args.repo, tag=args.resume, keep_dist=args.keep_dist)
            if args.resume:
                if not recovered:
                    raise ValueError(f"No pending publish transaction for {args.resume}")
                return 0
        if args.publish and not args.skip_git_pull:
            git_sync_main(repo_root)
        uninitialized = [stream for stream in sorted(wanted) if not item_index_initialized(repo_root / "catalog" / f"items_{stream}.jsonl")]
        if uninitialized:
            log("Fingerprint indexes uninitialized: " + ", ".join(uninitialized) + "; first run would replay all available content.")
            if not args.dry_run and not args.allow_uninitialized_index:
                raise ValueError("Initialize fingerprints from published offline assets or explicitly pass --allow-uninitialized-index to replay available content.")

        if not args.dry_run:
            wait_for_upstream_locks(
                [
                    args.biliyt_root / "state" / ".sync.lock",
                    Path("/opt/biliyt-asr-job/runtime/.job.lock"),
                ],
                timeout_sec=args.wait_lock_sec,
            )

        stats = json.loads(
            (repo_root / "catalog" / "stats.json").read_text(encoding="utf-8")
        )
        remote_tags = list_remote_release_tags(args.repo) if args.publish else set()

        with tempfile.TemporaryDirectory(prefix="wmz_delta_snap_") as snap_td:
            snap_dir = Path(snap_td)
            frozen_asr, frozen_archive, snapshot_meta = prepare_delta_inputs(args.asr_root, args.biliyt_root, wanted, snap_dir / "inputs")
            asr_delta = (
                detect_asr_delta(frozen_asr, repo_root, snap_dir)
                if "asr" in wanted
                else None
            )
            arc_delta = (
                detect_archive_delta(frozen_archive, repo_root, snap_dir)
                if "archive" in wanted
                else None
            )

            for delta in (asr_delta, arc_delta):
                if delta is not None:
                    delta["source_snapshot"] = snapshot_meta
            if asr_delta is None and arc_delta is None:
                log("No changed ASR or archive entities detected. Nothing to publish.")
                return 0

            asr_tag = (
                pick_unique_delta_tag(
                    "asr",
                    asr_delta["date_start"],
                    asr_delta["date_end"],
                    repo_root,
                    remote_tags,
                )
                if asr_delta
                else None
            )
            arc_tag = (
                pick_unique_delta_tag(
                    "archive",
                    arc_delta["date_start"],
                    arc_delta["date_end"],
                    repo_root,
                    remote_tags,
                )
                if arc_delta
                else None
            )

            if asr_delta:
                log(
                    f"[asr] Detected {len(asr_delta['items'])} new transcript(s) "
                    f"({asr_delta['date_start']} ~ {asr_delta['date_end']}) -> tag {asr_tag}"
                )
            if arc_delta:
                log(
                    f"[archive] Detected {len(arc_delta['videos'])} video(s), "
                    f"{len(arc_delta['dynamics'])} dynamic(s), "
                    f"{len(arc_delta['articles'])} article(s) "
                    f"({arc_delta['date_start']} ~ {arc_delta['date_end']}) -> tag {arc_tag}"
                )

            if args.dry_run:
                log("Dry-run complete; temporary snapshots discarded, repository metadata and publication untouched.")
                return 0

            from publish_state import assert_staging_available
            for pending_tag in (asr_tag, arc_tag):
                if pending_tag:
                    assert_staging_available(repo_root, dist_root / pending_tag)
            asr_pkg = (
                package_asr_delta(
                    asr_delta,
                    tag=asr_tag,
                    base_tag=asr_delta["dependency"]["base_tag"],
                    repo=args.repo,
                    out_dir=dist_root / asr_tag,
                    max_part_raw_mb=args.max_part_raw_mb,
                    compresslevel=args.level,
                )
                if asr_delta and asr_tag
                else None
            )
            arc_pkg = (
                package_archive_delta(
                    arc_delta,
                    tag=arc_tag,
                    base_tag=arc_delta["dependency"]["base_tag"],
                    repo=args.repo,
                    out_dir=dist_root / arc_tag,
                    max_part_raw_mb=args.max_part_raw_mb,
                    compresslevel=args.level,
                )
                if arc_delta and arc_tag
                else None
            )

        packages = [p for p in (asr_pkg, arc_pkg) if p is not None]
        for pkg in packages:
            log(
                f"Staged {pkg['tag']}: {len(pkg['manifest']['assets'])} asset(s), "
                f"{format_size(pkg['manifest']['total_raw_bytes'])} -> "
                f"{format_size(pkg['manifest']['total_archive_bytes'])}"
            )
            smoke_verify_release(pkg["out_dir"], repo_root)
            log(f"[OK] Offline restore smoke verification passed for {pkg['tag']}")

        if not args.publish:
            log("Package-only mode complete (pass --publish to commit, push, and publish Releases).")
            return 0

        if not shutil.which("gh"):
            raise RuntimeError("GitHub CLI `gh` not found in PATH.")

        from publish_state import publish_packages
        publish_packages(packages, repo_root, args.repo,
                         lambda shadow_root: update_repo_metadata(shadow_root, asr_pkg, arc_pkg),
                         keep_dist=args.keep_dist)
        return 0
    finally:
        if pub_lock_fh is not None:
            try:
                fcntl.flock(pub_lock_fh.fileno(), fcntl.LOCK_UN)
                pub_lock_fh.close()
            except OSError:
                pass


if __name__ == "__main__":
    raise SystemExit(main())
