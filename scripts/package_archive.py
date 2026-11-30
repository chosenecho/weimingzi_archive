#!/usr/bin/env python3
"""Package and publish multi-platform biliyt archive snapshots for weimingzi_archive.

Pure Python standard library implementation.
Enforces strict creator whitelist (bili_23191782, yt_wujixuanshi), excludes raw
video/audio binaries (.mp4 etc.), merges & sanitizes biliyt.db (filtering out
non-whitelisted creators and local run history), splits large tiers (< 2 GiB
each) into UTF-8 PAX .tar.gz release bundles, generates online catalog CSVs and
stats, and publishes independent `archive-vYYYY.MM.DD` GitHub Releases via `gh`.
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tarfile
import tempfile
import time
from collections import Counter, defaultdict
from datetime import datetime, timezone
from package_staging import allocate, isolated_package
from pathlib import Path
from typing import Iterable

from export_policy import ALLOWED_EXTENSIONS, validate_file_path, sanitize_database, assert_public
from source_snapshot import create_snapshot
from release_metadata import capture_baseline_context, promote_baseline_metadata, recover_before_package
from entity_index import build_baseline_records, write_item_index
from export_policy import synchronize_comment_files
from archive_common import atomic_write_json, validate_manifest, update_release_index

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_REPO = "chosenecho/weimingzi_archive"
DEFAULT_BILIYT_ROOT = Path(r"C:\WorkSpace\bli-youtube")
DEFAULT_VIDEOS_ROOT = Path(r"D:\bili_yt_dl")
DEFAULT_DIST_ROOT = REPO_ROOT / "release_dist"
DEFAULT_MAX_PART_RAW_MB = 450
GITHUB_ASSET_LIMIT_BYTES = 2 * 1024 * 1024 * 1024  # 2 GiB hard GitHub limit

ALLOWED_GROUPS: tuple[str, ...] = ("bili_23191782", "yt_wujixuanshi")
GROUP_PLATFORMS: dict[str, str] = {
    "bili_23191782": "bilibili",
    "yt_wujixuanshi": "youtube",
}

TAG_RE = re.compile(
    r"^archive-(?:base-\d{4}\.\d{2}\.\d{2}-\d{4}\.\d{2}\.\d{2}|v\d{4}\.\d{2}\.\d{2})(-r\d+)?$"
)
DATE_PREFIX_RE = re.compile(r"^(\d{4}-\d{2}-\d{2})\s*-\s*")
BV_RE = re.compile(r"\[(BV[0-9A-Za-z]+)(?:_p(\d+))?\]")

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
FORBIDDEN_PATH_TOKENS: tuple[str, ...] = (
    "C:\\",
    "D:\\",
    "c:\\",
    "d:\\",
    "ChosenEcho",
    "SESSDATA",
    "bili_jct",
    "modal.run",
)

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
    CREATE INDEX IF NOT EXISTS idx_profile_snapshots_target
    ON profile_snapshots(target_id, fetched_at)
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
    CREATE INDEX IF NOT EXISTS idx_videos_target_date
    ON videos(target_id, upload_date DESC)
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
    CREATE INDEX IF NOT EXISTS idx_dynamics_target_ts
    ON dynamics(target_id, pub_ts DESC)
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
    CREATE INDEX IF NOT EXISTS idx_articles_target_ts
    ON articles(target_id, pub_ts DESC)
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
    CREATE INDEX IF NOT EXISTS idx_comments_carrier
    ON comments(target_id, carrier_kind, oid)
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_comments_up
    ON comments(target_id, is_up, is_pinned)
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


def sha256_file(path: Path) -> str:
    from archive_common import sha256_file as hash_file
    return hash_file(path)


def format_size(num_bytes: int) -> str:
    units = ("B", "KiB", "MiB", "GiB")
    val = float(num_bytes)
    for u in units:
        if val < 1024.0 or u == units[-1]:
            return f"{val:.2f} {u}" if u != "B" else f"{int(val)} B"
        val /= 1024.0
    return f"{num_bytes} B"


def validate_groups(requested: list[str] | None) -> list[str]:
    if not requested:
        return list(ALLOWED_GROUPS)
    invalid = [g for g in requested if g not in ALLOWED_GROUPS]
    if invalid:
        raise ValueError(
            f"Disallowed groups: {invalid}. Allowed whitelist: {list(ALLOWED_GROUPS)}"
        )
    return [g for g in ALLOWED_GROUPS if g in requested]


def validate_tag(tag: str, allow_custom: bool = False) -> str:
    if not allow_custom and not TAG_RE.match(tag):
        raise ValueError(
            f"Tag '{tag}' must follow archive-base-YYYY.MM.DD-YYYY.MM.DD "
            "(or legacy archive-vYYYY.MM.DD). Pass --allow-custom-tag to override."
        )
    return tag


def detect_latest_dynamic_tag(biliyt_root: Path) -> str:
    """Detect archive-base-YYYY.MM.DD-YYYY.MM.DD from bili_23191782 content date span."""
    earliest = ""
    latest = ""
    dyn_dir = biliyt_root / "downloads" / "bilibili" / "bili_23191782" / "dynamics"
    if dyn_dir.is_dir():
        for entry in dyn_dir.iterdir():
            if entry.is_dir():
                m = DATE_PREFIX_RE.match(entry.name)
                if m:
                    dt = m.group(1)
                    if not earliest or dt < earliest:
                        earliest = dt
                    if dt > latest:
                        latest = dt
    biliyt_db = biliyt_root / "state" / "biliyt.db"
    if biliyt_db.is_file():
        con = sqlite3.connect(f"file:{biliyt_db}?mode=ro", uri=True)
        try:
            row = con.execute(
                "SELECT min(substr(published_at, 1, 10)), max(substr(published_at, 1, 10)) FROM dynamics "
                "WHERE target_id = 'bili_23191782' AND published_at IS NOT NULL"
            ).fetchone()
            if row:
                if row[0] and len(row[0]) == 10 and (not earliest or row[0] < earliest):
                    earliest = row[0]
                if row[1] and len(row[1]) == 10 and row[1] > latest:
                    latest = row[1]
        finally:
            con.close()
    if not earliest or not latest:
        raise RuntimeError(
            f"Could not detect dynamic date range under {biliyt_root}"
        )
    return f"archive-base-{earliest.replace('-', '.')}-{latest.replace('-', '.')}"


def clean_preview(text: str | None, max_len: int = 120) -> str:
    if not text:
        return ""
    collapsed = re.sub(r"\s+", " ", text).strip()
    if len(collapsed) > max_len:
        return collapsed[: max_len - 1] + "…"
    return collapsed


def collect_group_files(
    group: str, biliyt_root: Path, videos_root: Path
) -> dict[str, Path]:
    """Collect deduplicated rel_posix -> local Path for an allowed group.

    Excludes video/audio binaries and non-whitelisted directories.
    If the same relative path exists in both videos_root and biliyt_root,
    biliyt_root takes precedence (newer incremental sync).
    """
    platform = GROUP_PLATFORMS[group]
    roots = [
        videos_root / platform / group,
        biliyt_root / "downloads" / platform / group,
    ]
    merged: dict[str, Path] = {}
    for root in roots:
        if not root.is_dir():
            continue
        for dirpath, _, filenames in os.walk(root):
            dp = Path(dirpath)
            for fn in filenames:
                fp = dp / fn
                ext = fp.suffix.lower()
                if ext not in ALLOWED_EXTENSIONS:
                    continue
                if fn.startswith(".") or fn.lower() in {"cookies.txt", "config.yaml"}:
                    continue
                rel = fp.relative_to(root).as_posix()
                validate_file_path(rel)
                if fp.is_symlink():
                    raise ValueError(f"Symlink export input: {rel}")
                merged[rel] = fp
    return merged


def classify_group_files(
    group: str, files_map: dict[str, Path]
) -> dict[str, list[tuple[Path, str]]]:
    """Classify collected files into package buckets returning (src_path, arcname)."""
    platform = GROUP_PLATFORMS[group]
    prefix = f"data/archive/{platform}/{group}"
    buckets: dict[str, list[tuple[Path, str]]] = defaultdict(list)

    for rel in sorted(files_map.keys()):
        src = files_map[rel]
        arcname = f"{prefix}/{rel}"
        parts = rel.split("/")
        name_lower = parts[-1].lower()
        ext = Path(name_lower).suffix

        if group == "bili_23191782":
            if parts[0] == "profile":
                buckets["md"].append((src, arcname))
            elif parts[0] in ("dynamics", "articles"):
                if "images" in parts[1:-1] or ext in IMAGE_EXTENSIONS:
                    buckets["images"].append((src, arcname))
                elif name_lower == "comments.json":
                    buckets["comments-json"].append((src, arcname))
                elif name_lower in ("dynamic.json", "article.json"):
                    buckets["meta-json"].append((src, arcname))
                elif name_lower in ("dynamic.md", "article.md", "comments.md"):
                    buckets["md"].append((src, arcname))
                else:
                    raise RuntimeError(
                        f"Unclassified file in {group}/{parts[0]}: {rel}"
                    )
            elif parts[0] == "comments" and name_lower.endswith((".comments.json", ".comments.md")):
                buckets["comments-json" if ext == ".json" else "md"].append((src, arcname))
            elif len(parts) == 1:
                if name_lower.endswith(".comments.md"):
                    buckets["md"].append((src, arcname))
                elif name_lower.endswith(".comments.json"):
                    buckets["comments-json"].append((src, arcname))
                elif name_lower.endswith(".info.json"):
                    buckets["meta-json"].append((src, arcname))
                elif ext == ".srt":
                    buckets["platform-srt"].append((src, arcname))
                elif ext in IMAGE_EXTENSIONS:
                    buckets["images"].append((src, arcname))
                else:
                    raise RuntimeError(f"Unclassified root file in {group}: {rel}")
            else:
                raise RuntimeError(f"Unexpected subdirectory in {group}: {rel}")
        elif group == "yt_wujixuanshi":
            if name_lower.endswith(".md"):
                buckets["md"].append((src, arcname))
            elif ext in IMAGE_EXTENSIONS:
                buckets["images"].append((src, arcname))
            elif name_lower.endswith(".info.json") or ext == ".srt" or name_lower.endswith(".comments.json"):
                buckets["raw"].append((src, arcname))
            else:
                raise RuntimeError(f"Unclassified file in {group}: {rel}")
        else:
            raise ValueError(f"Unsupported group: {group}")

    return buckets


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


def build_tar_gz(archive_path: Path, entries: Iterable[tuple[Path, str]], compresslevel: int = 6) -> tuple[int, int]:
    from archive_common import build_tar_gz as build_normalized_tar
    return build_normalized_tar(archive_path, entries, compresslevel)


def build_bv_date_lookup(files_map: dict[str, Path]) -> dict[str, str]:
    """Map BV id -> earliest YYYY-MM-DD from disk filenames (fixes multi-P 'unknown' dates)."""
    bv_dates: dict[str, str] = {}
    for rel in files_map:
        if "/" in rel:
            continue
        m_date = DATE_PREFIX_RE.match(rel)
        m_bv = BV_RE.search(rel)
        if m_date and m_bv:
            bv = m_bv.group(1)
            dt = m_date.group(1)
            if bv not in bv_dates or dt < bv_dates[bv]:
                bv_dates[bv] = dt
    return bv_dates


def build_merged_sanitized_db(
    biliyt_db: Path,
    videos_db: Path,
    dest_db: Path,
    groups: list[str],
    collected_files: dict[str, dict[str, Path]],
) -> dict:
    """Archive source wins; rebuild FTS from the same exported entity rows."""
    if not groups or not set(groups).issubset(ALLOWED_GROUPS):
        raise ValueError("Invalid creator whitelist")
    if dest_db.exists():
        dest_db.unlink()
    dest_db.parent.mkdir(parents=True, exist_ok=True)
    dst = sqlite3.connect(dest_db)
    dst.row_factory = sqlite3.Row
    try:
        for ddl in BILIYT_DDL:
            dst.execute(ddl)
        tables = ("profiles", "profile_snapshots", "videos", "dynamics", "articles", "comments", "favorites", "favorite_items")
        dates = build_bv_date_lookup(collected_files.get("bili_23191782", {}))
        for path in (videos_db, biliyt_db):
            if not path.is_file():
                continue
            src = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)
            src.row_factory = sqlite3.Row
            try:
                existing = {r[0] for r in src.execute("SELECT name FROM sqlite_master WHERE type='table'")}
                for table in tables:
                    if table not in existing:
                        continue
                    public_cols = [r[1] for r in dst.execute(f'PRAGMA table_info("{table}")') if r[1] != "id"]
                    upstream_cols = {r[1] for r in src.execute(f'PRAGMA table_info("{table}")')}
                    cols = [c for c in public_cols if c in upstream_cols]
                    if "target_id" not in cols:
                        continue
                    sql = ','.join('"' + c + '"' for c in cols)
                    ph = ','.join('?' for _ in groups)
                    rows = src.execute(f'SELECT {sql} FROM "{table}" WHERE target_id IN ({ph})', groups).fetchall()
                    # Presence in the current source replaces the entire carrier,
                    # including an empty comment set. Absent entities keep history.
                    if path == biliyt_db:
                        carriers = set()
                        entity_keys = {"videos": ("video", "video_id", "aid"),
                                       "dynamics": ("dynamic", "dynamic_id", "comment_oid"),
                                       "articles": ("article", "cv_id", None)}
                        if table in entity_keys:
                            kind, key, comment_key = entity_keys[table]
                            for record in rows:
                                row = dict(record)
                                oid = row.get(comment_key) or row.get(key)
                                if oid is not None:
                                    carriers.add((row["target_id"], kind, str(oid)))
                        elif table == "comments":
                            carriers = {(r["target_id"], r["carrier_kind"], str(r["oid"])) for r in rows}
                        for carrier in carriers:
                            dst.execute("DELETE FROM comments WHERE target_id=? AND carrier_kind=? AND oid=?", carrier)
                    for record in rows:
                        row = dict(record)
                        if table == "videos" and row.get("target_id") == "bili_23191782" and row.get("upload_date") in (None, "", "unknown"):
                            row["upload_date"] = dates.get(row.get("video_id"), row.get("upload_date"))
                        dst.execute(f'INSERT OR REPLACE INTO "{table}" ({sql}) VALUES (' + ','.join('?' for _ in cols) + ')', [row[c] for c in cols])
            finally:
                src.close()
        # Never import upstream FTS or local synchronization rows.
        sanitize_database(dst)
        def fts(group, kind, key, title, body, published, url):
            dst.execute("INSERT INTO search_fts VALUES (?,?,?,?,?,?,?,?)", (group, kind, str(key), title or "", title or "", body or "", published or "", url or ""))
        for r in dst.execute("SELECT * FROM videos").fetchall():
            fts(r["target_id"], "video", r["video_id"], r["title"], r["description"], r["upload_date"], r["webpage_url"])
            if r["subtitle_text"]:
                fts(r["target_id"], "subtitle", r["video_id"], r["title"], r["subtitle_text"], r["upload_date"], r["webpage_url"])
        for table, key, kind in (("dynamics", "dynamic_id", "dynamic"), ("articles", "cv_id", "article")):
            for r in dst.execute(f'SELECT * FROM "{table}"').fetchall():
                title = r["title"] if table == "articles" else r["text_content"][:120] if r["text_content"] else ""
                url = "https://t.bilibili.com/" + str(r[key]) if table == "dynamics" else "https://www.bilibili.com/read/cv" + str(r[key])
                fts(r["target_id"], kind, r[key], title, r["text_content"], r["published_at"], url)
        for r in dst.execute("SELECT * FROM comments").fetchall():
            fts(r["target_id"], "comment", f'{r["carrier_kind"]}:{r["oid"]}:{r["rpid"]}', r["author_name"], r["content"], r["published_at"], "")
        sanitize_database(dst)
        dst.commit()
        summary = {table: dst.execute(f'SELECT count(*) FROM "{table}"').fetchone()[0] for table in tables + ("search_fts",)}
        dst.execute("VACUUM")
        return summary
    finally:
        dst.close()


def build_catalogs_and_stats(
    merged_db: Path,
    groups: list[str],
    collected_files: dict[str, dict[str, Path]],
    buckets_by_group: dict[str, dict[str, list[tuple[Path, str]]]],
    tag: str,
) -> tuple[dict[str, tuple[list[str], list[dict]]], dict]:
    """Generate online CSV catalogs and merged stats.json dict from sanitized DB."""
    con = sqlite3.connect(f"file:{merged_db}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row

    catalogs: dict[str, tuple[list[str], list[dict]]] = {}
    group_stats: dict[str, dict] = {}

    try:
        # Precompute archived comment counts by (target_id, carrier_kind, oid)
        cmt_counts: dict[tuple[str, str, str], int] = {}
        cmt_totals: dict[tuple[str, str], dict] = {}
        for row in con.execute(
            "SELECT target_id, carrier_kind, oid, count(*) AS cnt "
            "FROM comments GROUP BY target_id, carrier_kind, oid"
        ):
            cmt_counts[(row["target_id"], row["carrier_kind"], str(row["oid"]))] = row[
                "cnt"
            ]
        for row in con.execute(
            "SELECT target_id, carrier_kind, count(*) AS cnt, "
            "count(DISTINCT oid) AS carriers, sum(is_pinned) AS pinned, "
            "sum(is_up) AS up_cnt, min(substr(published_at, 1, 10)) AS dmin, "
            "max(substr(published_at, 1, 10)) AS dmax "
            "FROM comments GROUP BY target_id, carrier_kind"
        ):
            cmt_totals[(row["target_id"], row["carrier_kind"])] = {
                "comments": row["cnt"],
                "carriers": row["carriers"],
                "pinned": row["pinned"] or 0,
                "up_comments": row["up_cnt"] or 0,
                "date_min": row["dmin"],
                "date_max": row["dmax"],
            }

        # Map which video_ids have platform .srt on disk
        srt_video_ids: dict[str, set[str]] = defaultdict(set)
        for grp, files_map in collected_files.items():
            for rel in files_map:
                if "/" not in rel and rel.lower().endswith(".srt"):
                    m_bv = BV_RE.search(rel)
                    if m_bv:
                        srt_video_ids[grp].add(m_bv.group(1))
                    else:
                        m_yt = re.search(r"\[([A-Za-z0-9_-]{11})\]", rel)
                        if m_yt:
                            srt_video_ids[grp].add(m_yt.group(1))

        for grp in groups:
            gstats: dict = {}
            gbuckets = buckets_by_group.get(grp, {})

            # Videos CSV
            v_rows = con.execute(
                "SELECT video_id, aid, upload_date, title, duration, view_count, "
                "like_count, comment_count, webpage_url, subtitle_relpath "
                "FROM videos WHERE target_id = ? "
                "ORDER BY upload_date DESC, video_id ASC",
                (grp,),
            ).fetchall()

            v_csv_rows: list[dict] = []
            v_dates: list[str] = []
            for r in v_rows:
                vid = r["video_id"]
                aid = str(r["aid"] or "")
                ud = r["upload_date"] or ""
                if len(ud) == 10 and ud != "unknown":
                    v_dates.append(ud)
                has_srt = bool(r["subtitle_relpath"]) or (vid in srt_video_ids[grp])
                if grp == "bili_23191782":
                    url = r["webpage_url"] or f"https://www.bilibili.com/video/{vid}"
                    arch_cmts = cmt_counts.get((grp, "video", aid), 0)
                    v_csv_rows.append(
                        {
                            "video_id": vid,
                            "aid": aid,
                            "upload_date": ud,
                            "title": r["title"] or "",
                            "duration_sec": (
                                round(float(r["duration"]), 1)
                                if r["duration"] is not None
                                else ""
                            ),
                            "view_count": r["view_count"] if r["view_count"] is not None else "",
                            "like_count": r["like_count"] if r["like_count"] is not None else "",
                            "comment_count": r["comment_count"] if r["comment_count"] is not None else "",
                            "archived_comments": arch_cmts,
                            "has_platform_srt": 1 if has_srt else 0,
                            "source_url": url,
                        }
                    )
                else:
                    url = r["webpage_url"] or f"https://www.youtube.com/watch?v={vid}"
                    v_csv_rows.append(
                        {
                            "video_id": vid,
                            "upload_date": ud,
                            "title": r["title"] or "",
                            "duration_sec": (
                                round(float(r["duration"]), 1)
                                if r["duration"] is not None
                                else ""
                            ),
                            "view_count": r["view_count"] if r["view_count"] is not None else "",
                            "like_count": r["like_count"] if r["like_count"] is not None else "",
                            "comment_count": r["comment_count"] if r["comment_count"] is not None else "",
                            "has_platform_srt": 1 if has_srt else 0,
                            "source_url": url,
                        }
                    )

            if grp == "bili_23191782":
                v_fields = [
                    "video_id",
                    "aid",
                    "upload_date",
                    "title",
                    "duration_sec",
                    "view_count",
                    "like_count",
                    "comment_count",
                    "archived_comments",
                    "has_platform_srt",
                    "source_url",
                ]
            else:
                v_fields = [
                    "video_id",
                    "upload_date",
                    "title",
                    "duration_sec",
                    "view_count",
                    "like_count",
                    "comment_count",
                    "has_platform_srt",
                    "source_url",
                ]
            catalogs[f"videos_{grp}.csv"] = (v_fields, v_csv_rows)

            gstats["videos"] = {
                "count": len(v_rows),
                "date_min": min(v_dates) if v_dates else None,
                "date_max": max(v_dates) if v_dates else None,
                "info_json_files": sum(
                    1
                    for rel in collected_files.get(grp, {})
                    if "/" not in rel and rel.lower().endswith(".info.json")
                ),
                "platform_srt_files": sum(
                    1
                    for rel in collected_files.get(grp, {})
                    if "/" not in rel and rel.lower().endswith(".srt")
                ),
                "comments": cmt_totals.get((grp, "video"), {"comments": 0, "carriers": 0}),
            }

            # Dynamics CSV (if present)
            d_rows = con.execute(
                "SELECT dynamic_id, published_at, dynamic_type, is_forward, "
                "like_count, comment_count, forward_count, comment_oid, "
                "images_json, text_content "
                "FROM dynamics WHERE target_id = ? "
                "ORDER BY published_at DESC, dynamic_id DESC",
                (grp,),
            ).fetchall()
            if d_rows:
                d_fields = [
                    "dynamic_id",
                    "published_at",
                    "dynamic_type",
                    "is_forward",
                    "like_count",
                    "comment_count",
                    "forward_count",
                    "archived_comments",
                    "image_count",
                    "text_preview",
                    "source_url",
                ]
                d_csv_rows: list[dict] = []
                d_dates: list[str] = []
                for r in d_rows:
                    did = str(r["dynamic_id"])
                    pub = r["published_at"] or ""
                    if len(pub) >= 10:
                        d_dates.append(pub[:10])
                    oid = str(r["comment_oid"] or did)
                    try:
                        imgs = json.loads(r["images_json"] or "[]")
                    except Exception:
                        imgs = []
                    d_csv_rows.append(
                        {
                            "dynamic_id": did,
                            "published_at": pub,
                            "dynamic_type": r["dynamic_type"] or "",
                            "is_forward": r["is_forward"] or 0,
                            "like_count": r["like_count"] if r["like_count"] is not None else "",
                            "comment_count": r["comment_count"] if r["comment_count"] is not None else "",
                            "forward_count": r["forward_count"] if r["forward_count"] is not None else "",
                            "archived_comments": cmt_counts.get((grp, "dynamic", oid), 0),
                            "image_count": len(imgs),
                            "text_preview": clean_preview(r["text_content"], 120),
                            "source_url": f"https://t.bilibili.com/{did}",
                        }
                    )
                catalogs[f"dynamics_{grp}.csv"] = (d_fields, d_csv_rows)
                gstats["dynamics"] = {
                    "count": len(d_rows),
                    "date_min": min(d_dates) if d_dates else None,
                    "date_max": max(d_dates) if d_dates else None,
                    "comments": cmt_totals.get((grp, "dynamic"), {"comments": 0, "carriers": 0}),
                }

            # Articles CSV (if present)
            a_rows = con.execute(
                "SELECT cv_id, opus_id, published_at, title, category, words, "
                "view_count, like_count, reply_count, images_json, summary "
                "FROM articles WHERE target_id = ? "
                "ORDER BY published_at DESC, cv_id DESC",
                (grp,),
            ).fetchall()
            if a_rows:
                a_fields = [
                    "cv_id",
                    "opus_id",
                    "published_at",
                    "title",
                    "category",
                    "words",
                    "view_count",
                    "like_count",
                    "reply_count",
                    "archived_comments",
                    "image_count",
                    "summary_preview",
                    "source_url",
                ]
                a_csv_rows: list[dict] = []
                a_dates: list[str] = []
                for r in a_rows:
                    cv = str(r["cv_id"])
                    pub = r["published_at"] or ""
                    if len(pub) >= 10:
                        a_dates.append(pub[:10])
                    try:
                        imgs = json.loads(r["images_json"] or "[]")
                    except Exception:
                        imgs = []
                    a_csv_rows.append(
                        {
                            "cv_id": cv,
                            "opus_id": r["opus_id"] or "",
                            "published_at": pub,
                            "title": r["title"] or "",
                            "category": r["category"] or "",
                            "words": r["words"] if r["words"] is not None else "",
                            "view_count": r["view_count"] if r["view_count"] is not None else "",
                            "like_count": r["like_count"] if r["like_count"] is not None else "",
                            "reply_count": r["reply_count"] if r["reply_count"] is not None else "",
                            "archived_comments": cmt_counts.get((grp, "article", cv), 0),
                            "image_count": len(imgs),
                            "summary_preview": clean_preview(r["summary"], 120),
                            "source_url": f"https://www.bilibili.com/read/cv{cv}",
                        }
                    )
                catalogs[f"articles_{grp}.csv"] = (a_fields, a_csv_rows)
                gstats["articles"] = {
                    "count": len(a_rows),
                    "date_min": min(a_dates) if a_dates else None,
                    "date_max": max(a_dates) if a_dates else None,
                    "comments": cmt_totals.get((grp, "article"), {"comments": 0, "carriers": 0}),
                }

            gstats["images_files"] = len(gbuckets.get("images", []))
            gstats["total_files"] = sum(len(v) for v in gbuckets.values())
            group_stats[grp] = gstats
    finally:
        con.close()

    dyn_max = (
        group_stats.get("bili_23191782", {}).get("dynamics", {}).get("date_max")
    )
    total_videos = sum(g["videos"]["count"] for g in group_stats.values())
    total_dynamics = sum(
        g.get("dynamics", {}).get("count", 0) for g in group_stats.values()
    )
    total_articles = sum(
        g.get("articles", {}).get("count", 0) for g in group_stats.values()
    )
    total_comments = sum(
        g["videos"]["comments"].get("comments", 0)
        + g.get("dynamics", {}).get("comments", {}).get("comments", 0)
        + g.get("articles", {}).get("comments", {}).get("comments", 0)
        for g in group_stats.values()
    )
    total_images = sum(g["images_files"] for g in group_stats.values())
    total_platform_srt = sum(
        g["videos"]["platform_srt_files"] for g in group_stats.values()
    )

    archive_module_stats = {
        "status": "published",
        "latest_tag": tag,
        "content_date_max": dyn_max,
        "upstream_tool": "https://github.com/chosenecho/biliyt-archiver",
        "total_videos": total_videos,
        "total_dynamics": total_dynamics,
        "total_articles": total_articles,
        "total_comments": total_comments,
        "total_images": total_images,
        "total_platform_srt_files": total_platform_srt,
        "groups": group_stats,
    }

    stats_path = REPO_ROOT / "catalog" / "stats.json"
    existing_stats: dict = {}
    if stats_path.is_file():
        try:
            existing_stats = json.loads(stats_path.read_text(encoding="utf-8"))
        except Exception:
            existing_stats = {}

    latest_tags = dict(existing_stats.get("latest_tags") or {})
    if "asr" not in latest_tags and existing_stats.get("latest_tag"):
        latest_tags["asr"] = existing_stats["latest_tag"]
    latest_tags["archive"] = tag

    modules = dict(existing_stats.get("modules") or {})
    modules["archive"] = archive_module_stats

    stats = {
        "latest_tags": latest_tags,
        "updated_at_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "creator": {
            "name": "未明子 / wujixuanshi",
            "bilibili": {
                "uid": "23191782",
                "url": "https://space.bilibili.com/23191782",
            },
            "youtube": {
                "handle": "@wujixuanshi",
                "url": "https://www.youtube.com/@wujixuanshi",
            },
        },
        "modules": modules,
    }
    return catalogs, stats


def write_repo_metadata(
    tag: str,
    catalogs: dict[str, tuple[list[str], list[dict]]],
    stats: dict,
    out_dir: Path,
    repo_root: Path | None = None,
) -> None:
    repo_root = repo_root or REPO_ROOT
    catalog_dir = repo_root / "catalog"
    catalog_dir.mkdir(parents=True, exist_ok=True)

    for filename, (fieldnames, rows) in catalogs.items():
        csv_path = catalog_dir / filename
        with csv_path.open("w", encoding="utf-8", newline="") as f:
            writer = csv.DictWriter(f, fieldnames=fieldnames)
            writer.writeheader()
            writer.writerows(rows)

    (catalog_dir / "stats.json").write_text(
        json.dumps(stats, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )

    manifest_dest = repo_root / "manifests" / tag
    manifest_dest.mkdir(parents=True, exist_ok=True)
    for fn in ("MANIFEST.json", "SHA256SUMS.txt", "CHANGES.jsonl"):
        shutil.copy2(out_dir / fn, manifest_dest / fn)

    update_release_index(repo_root, json.loads((out_dir / "MANIFEST.json").read_text(encoding="utf-8")), out_dir / "MANIFEST.json")


def render_release_notes(
    tag: str, manifest: dict, stats: dict | None = None
) -> str:
    arc_meta = (stats or {}).get("modules", {}).get("archive", {})
    groups_meta = arc_meta.get("groups", {})
    bili = groups_meta.get("bili_23191782", {})
    yt = groups_meta.get("yt_wujixuanshi", {})

    def tier_bytes(tiers: set[str]) -> int:
        return sum(
            a["archive_bytes"] for a in manifest["assets"] if a.get("tier") in tiers
        )

    light_bytes = tier_bytes({"light"})
    media_bytes = tier_bytes({"light", "images"})
    raw_bytes = tier_bytes({"light", "raw"})
    full_bytes = manifest["total_archive_bytes"]

    m_range = re.match(r"^archive-base-(\d{4}\.\d{2}\.\d{2})-(\d{4}\.\d{2}\.\d{2})", tag)
    span = (
        f"{m_range.group(1).replace('.', '-')} ~ {m_range.group(2).replace('.', '-')}"
        if m_range
        else tag
    )
    lines = [
        f"## [归档 · 全量] {span}",
        "",
        f"- **Tag**：`{tag}`",
        "- **类型**：全量基线",
        f"- **时间跨度**：`{span}`",
        "- **内容说明**：创作者双平台（Bilibili [`UID 23191782`](https://space.bilibili.com/23191782) 与 YouTube [`@wujixuanshi`](https://www.youtube.com/@wujixuanshi)）的 UP 主档案、动态、专栏、视频元数据、精选评论区、平台自带字幕、原图与封面，以及合并脱敏的 `biliyt.db`（含 FTS5 全文检索索引，由 [`biliyt-archiver`](https://github.com/chosenecho/biliyt-archiver) 生成）。",
        "",
        "> 增量归档在 `archive-delta-*` 发布流维护；Qwen3-ASR 语音转录在 `asr-base-*` / `asr-delta-*` 发布流维护；原始 `.mp4` 视频不托管于 GitHub。",
        "",
    ]

    if bili or yt:
        lines.extend(
            [
                "### 覆盖统计",
                "",
                "| 平台分组 | 视频元数据 | 平台自带 `.srt` | 动态 | 专栏 | 精选评论 | 图片/封面 |",
                "|---|---:|---:|---:|---:|---:|---:|",
            ]
        )
        if bili:
            b_cmts = (
                bili["videos"]["comments"].get("comments", 0)
                + bili.get("dynamics", {}).get("comments", {}).get("comments", 0)
                + bili.get("articles", {}).get("comments", {}).get("comments", 0)
            )
            lines.append(
                f"| `bili_23191782` (Bilibili) | {bili['videos']['count']:,} | "
                f"{bili['videos']['platform_srt_files']:,} | "
                f"{bili.get('dynamics', {}).get('count', 0):,} | "
                f"{bili.get('articles', {}).get('count', 0):,} | "
                f"{b_cmts:,} | {bili['images_files']:,} |"
            )
        if yt:
            lines.append(
                f"| `yt_wujixuanshi` (YouTube) | {yt['videos']['count']:,} | "
                f"{yt['videos']['platform_srt_files']:,} | 0 | 0 | 0 | "
                f"{yt['images_files']:,} |"
            )
        lines.append("")

    lines.extend(
        [
            "### 快速下载与还原",
            "",
            "```bash",
            f"# 1. 轻量阅读与检索包：Markdown 可读稿 + 档案 + 脱敏 SQLite FTS5 库（约 {format_size(light_bytes)}）",
            f"python scripts/restore.py --tag {tag} --preset light",
            "",
            f"# 2. 图文完整包：在轻量包基础上额外包含动态/专栏原图与视频封面（约 {format_size(media_bytes)}）",
            f"python scripts/restore.py --tag {tag} --preset media",
            "",
            f"# 3. 原始数据与平台字幕包：在轻量包基础上包含原始 .json 与平台自带 .srt（约 {format_size(raw_bytes)}）",
            f"python scripts/restore.py --tag {tag} --preset raw",
            "",
            f"# 4. 全量归档包：含全部文本、数据库、图片、原始 JSON 与平台字幕（约 {format_size(full_bytes)}）",
            f"python scripts/restore.py --tag {tag} --preset full",
            "```",
            "",
            "### 资产清单",
            "",
            "| Asset | Group | Tier | Type | Files | Raw Size | Archive Size |",
            "|---|---|---|---|---:|---:|---:|",
        ]
    )

    for a in manifest["assets"]:
        lines.append(
            f"| `{a['name']}` | `{a['group']}` | `{a['tier']}` | {a['kind']} | "
            f"{a['files']:,} | {format_size(a['raw_bytes'])} | {format_size(a['archive_bytes'])} |"
        )

    lines.extend(
        [
            "",
            f"**总计**：{len(manifest['assets'])} 个归档分包 | "
            f"原始体积 {format_size(manifest['total_raw_bytes'])} → "
            f"压缩体积 {format_size(manifest['total_archive_bytes'])}",
            "",
            "### 完整性校验",
            "",
            "```bash",
            "sha256sum -c SHA256SUMS.txt",
            "```",
            "",
            "完整在线目录索引见仓库内 [`catalog/`](https://github.com/chosenecho/weimingzi_archive/tree/main/catalog)，"
            "内容权利声明见 [`CONTENT-RIGHTS.md`](https://github.com/chosenecho/weimingzi_archive/blob/main/CONTENT-RIGHTS.md)。",
        ]
    )
    lines.extend(["", "恢复要求：使用支持 manifest v2 的当前 scripts/restore.py。"] )
    return "\n".join(lines) + "\n"


def _package_archive_fixed(
    tag: str,
    biliyt_root: Path,
    videos_root: Path,
    out_dir: Path,
    groups: list[str],
    compresslevel: int = 6,
    max_part_raw_mb: int = DEFAULT_MAX_PART_RAW_MB,
    update_repo_metadata: bool = False,
    _snapshot=None,
) -> tuple[dict, dict]:
    started = time.time()
    out_dir.mkdir(parents=True, exist_ok=True)
    max_part_raw_bytes = max_part_raw_mb * 1024 * 1024 if max_part_raw_mb > 0 else 0

    print(
        f"Packaging Archive release {tag} | groups={', '.join(groups)} "
        f"-> {out_dir} (max_part_raw={max_part_raw_mb} MB)"
    )

    public_db = out_dir / "inputs" / "biliyt_public.db"
    preliminary = {}
    for grp in groups:
        prefix = f"data/archive/{GROUP_PLATFORMS[grp]}/{grp}/"
        preliminary[grp] = {arc[len(prefix):]: path for arc, path in _snapshot.files.items() if arc.startswith(prefix)}
    db_summary = build_merged_sanitized_db(
        _snapshot.databases.get("biliyt", out_dir / "inputs" / "missing.db"),
        _snapshot.databases.get("videos", out_dir / "inputs" / "missing.db"),
        public_db, groups, preliminary)
    synchronize_comment_files(public_db, _snapshot.files)
    _snapshot.metadata["files"] = {arc: {"sha256": sha256_file(path), "bytes": path.stat().st_size} for arc, path in _snapshot.files.items()}
    collected_files: dict[str, dict[str, Path]] = {}
    buckets_by_group: dict[str, dict[str, list[tuple[Path, str]]]] = {}
    for grp in groups:
        prefix = f"data/archive/{GROUP_PLATFORMS[grp]}/{grp}/"
        fmap = {arc[len(prefix):]: path for arc, path in _snapshot.files.items() if arc.startswith(prefix)}
        collected_files[grp] = fmap
        buckets_by_group[grp] = classify_group_files(grp, fmap)

    assets: list[dict] = []

    def add_bucket_archives(
        grp: str,
        bucket_key: str,
        name_prefix: str,
        tier: str,
        kind: str,
        level: int,
        allow_split: bool = True,
    ) -> None:
        entries = buckets_by_group.get(grp, {}).get(bucket_key, [])
        if not entries:
            return
        parts = (
            split_entries_by_raw_size(entries, max_part_raw_bytes)
            if allow_split
            else [entries]
        )
        for idx, part_entries in enumerate(parts, 1):
            t0 = time.time()
            arc_name = (
                f"{name_prefix}.tar.gz"
                if len(parts) == 1
                else f"{name_prefix}-part{idx:02d}.tar.gz"
            )
            arc_path = out_dir / arc_name
            fcnt, rbytes = build_tar_gz(arc_path, part_entries, compresslevel=level)
            abytes = arc_path.stat().st_size
            assets.append(
                {
                    "name": arc_name,
                    "module": "archive",
                    "group": grp,
                    "tier": tier,
                    "kind": kind,
                    "files": fcnt,
                    "raw_bytes": rbytes,
                    "archive_bytes": abytes,
                    "sha256": sha256_file(arc_path),
                }
            )
            print(
                f"  [OK] {arc_name}: {fcnt:,} files, "
                f"{format_size(rbytes)} -> {format_size(abytes)} ({time.time() - t0:.1f}s)"
            )

    for grp in groups:
        if grp == "bili_23191782":
            add_bucket_archives(
                grp, "md", f"archive-{grp}-md", "light", "markdown+profile", compresslevel, allow_split=False
            )
            add_bucket_archives(
                grp, "images", f"archive-{grp}-images", "images", "images", level=1, allow_split=True
            )
            add_bucket_archives(
                grp, "meta-json", f"archive-{grp}-meta-json", "raw", "meta-json", compresslevel, allow_split=True
            )
            add_bucket_archives(
                grp, "platform-srt", f"archive-{grp}-platform-srt", "raw", "platform-srt", compresslevel, allow_split=True
            )
            add_bucket_archives(
                grp, "comments-json", f"archive-{grp}-comments-json", "raw", "comments-json", compresslevel, allow_split=True
            )
        elif grp == "yt_wujixuanshi":
            add_bucket_archives(
                grp, "md", f"archive-{grp}-md", "light", "markdown", compresslevel, allow_split=False
            )
            add_bucket_archives(
                grp, "images", f"archive-{grp}-images", "images", "images", level=1, allow_split=True
            )
            add_bucket_archives(
                grp, "raw", f"archive-{grp}-raw", "raw", "meta-json+platform-srt", compresslevel, allow_split=True
            )

    # Merge & sanitize SQLite database + build catalogs
    biliyt_db = _snapshot.databases.get("biliyt", out_dir / "inputs" / "missing.db")
    videos_db = _snapshot.databases.get("videos", out_dir / "inputs" / "missing.db")
    with tempfile.TemporaryDirectory(prefix="wmz_archive_db_") as tmpdir:
        merged_db = public_db
        t0 = time.time()
        print(
            f"  [OK] Merged sanitized DB: {db_summary} "
            f"({format_size(merged_db.stat().st_size)}, {time.time() - t0:.1f}s)"
        )

        t0 = time.time()
        db_arc_name = "archive-biliyt-db.tar.gz"
        db_arc_path = out_dir / db_arc_name
        fcnt, rbytes = build_tar_gz(
            db_arc_path, [(merged_db, "data/db/biliyt.db")], compresslevel=compresslevel
        )
        abytes = db_arc_path.stat().st_size
        assets.append(
            {
                "name": db_arc_name,
                "module": "archive",
                "group": "_meta",
                "tier": "light",
                "kind": "sqlite-db",
                "files": fcnt,
                "raw_bytes": rbytes,
                "archive_bytes": abytes,
                "sha256": sha256_file(db_arc_path),
            }
        )
        print(
            f"  [OK] {db_arc_name}: {fcnt} file, "
            f"{format_size(rbytes)} -> {format_size(abytes)} ({time.time() - t0:.1f}s)"
        )

        records = build_baseline_records("archive", merged_db, _snapshot.files, tag)
        catalogs, stats = build_catalogs_and_stats(
            merged_db=merged_db,
            groups=groups,
            collected_files=collected_files,
            buckets_by_group=buckets_by_group,
            tag=tag,
        )

    oversized = [a for a in assets if a["archive_bytes"] >= GITHUB_ASSET_LIMIT_BYTES]
    if oversized:
        names = ", ".join(
            f"{a['name']} ({format_size(a['archive_bytes'])})" for a in oversized
        )
        raise RuntimeError(f"Assets exceed GitHub 2 GiB limit: {names}")

    changes_path = out_dir / "CHANGES.jsonl"
    changes_path.write_text("".join(json.dumps({**r, "change": "added"}, ensure_ascii=False, sort_keys=True) + "\n" for r in records), encoding="utf-8")
    manifest = {
        "schema_version": 2,
        "db_schema_version": 1,
        "sequence": 0,
        "release_type": "base",
        "source_snapshot": _snapshot.metadata,
        "changes": {"name": "CHANGES.jsonl", "sha256": sha256_file(changes_path)},
        "tag": tag,
        "repo": DEFAULT_REPO,
        "created_at_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "modules": ["archive"],
        "groups": groups,
        "total_archive_bytes": sum(a["archive_bytes"] for a in assets),
        "total_raw_bytes": sum(a["raw_bytes"] for a in assets),
        "assets": assets,
    }

    assert_public(manifest, "manifest")
    validate_manifest(manifest)
    manifest_path = out_dir / "MANIFEST.json"
    manifest_path.write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )

    sums_lines = [f"{a['sha256']}  {a['name']}" for a in assets]
    sums_lines.append(f"{sha256_file(changes_path)}  CHANGES.jsonl")
    sums_lines.append(f"{sha256_file(manifest_path)}  {manifest_path.name}")
    sums_path = out_dir / "SHA256SUMS.txt"
    sums_path.write_text("\n".join(sums_lines) + "\n", encoding="utf-8")

    notes_path = out_dir / "RELEASE_NOTES.md"
    notes_path.write_text(
        render_release_notes(tag, manifest, stats), encoding="utf-8"
    )

    # Always prepare an isolated metadata tree; publication alone promotes it.
    metadata_root = out_dir / "metadata"
    metadata_root.mkdir(exist_ok=True)
    existing_index = REPO_ROOT / "catalog" / "releases.json"
    if existing_index.is_file():
        (metadata_root / "catalog").mkdir(exist_ok=True)
        shutil.copy2(existing_index, metadata_root / "catalog" / "releases.json")
    else:
        atomic_write_json(metadata_root / "catalog" / "releases.json", {"schema_version": 1, "streams": {}})
    if stats is not None:
        assert_public(catalogs, "catalogs")
        assert_public(stats, "stats")
        write_repo_metadata(tag, catalogs, stats, out_dir, repo_root=metadata_root)
    write_item_index(metadata_root / "catalog" / "items_archive.jsonl", records)
    if update_repo_metadata:
        print(f"Staged metadata for review: {metadata_root}; publish promotes it after Release verification")

    print(
        f"Done in {time.time() - started:.1f}s | {len(assets)} archives | "
        f"raw={format_size(manifest['total_raw_bytes'])} -> "
        f"packed={format_size(manifest['total_archive_bytes'])}"
    )
    return manifest, stats


@isolated_package
def package_archive(tag, biliyt_root, videos_root, out_dir, groups,
                    compresslevel=6, max_part_raw_mb=DEFAULT_MAX_PART_RAW_MB,
                    update_repo_metadata=False, lock=None):
    def discover():
        return {f"data/archive/{GROUP_PLATFORMS[grp]}/{grp}/{rel}": path
                for grp in groups for rel, path in collect_group_files(grp, biliyt_root, videos_root).items()}
    databases = {name: path for name, path in {
        "biliyt": biliyt_root / "state" / "biliyt.db",
        "videos": videos_root / "_state_videos" / "biliyt.db"}.items() if path.is_file()}
    capture_baseline_context(out_dir, REPO_ROOT, "archive")
    snapshot = create_snapshot(databases, discover, out_dir / "inputs", lock=lock)
    return _package_archive_fixed(tag, biliyt_root, videos_root, out_dir, groups,
                                  compresslevel, max_part_raw_mb, update_repo_metadata, snapshot)


def run_cmd_with_retry(cmd: list[str], retries: int = 4, label: str = "") -> None:
    last_err: Exception | None = None
    for attempt in range(1, retries + 1):
        try:
            subprocess.run(cmd, check=True)
            return
        except subprocess.CalledProcessError as e:
            last_err = e
            if attempt < retries:
                wait = 3 * attempt
                print(
                    f"  [WARN] {label or 'command'} failed (attempt {attempt}/{retries}), "
                    f"retrying in {wait}s...",
                    file=sys.stderr,
                )
                time.sleep(wait)
    assert last_err is not None
    raise last_err


def publish_release(
    out_dir: Path,
    tag: str,
    repo: str,
    title: str | None,
    manifest: dict,
    draft: bool = False,
    keep_dist: bool = True,
) -> None:
    from publish_state import publish_packages
    def promote(shadow_repo_root):
        promote_baseline_metadata(out_dir, shadow_repo_root, "archive", manifest)
    span = re.search(r"(\d{4}\.\d{2}\.\d{2})-(\d{4}\.\d{2}\.\d{2})", tag)
    default_title = "[归档 · 全量] " + (f"{span[1].replace('.', '-')} ~ {span[2].replace('.', '-')}" if span else tag)
    return publish_packages([{"tag": tag, "out_dir": out_dir, "manifest": manifest,
                              "title": title or default_title}], REPO_ROOT, repo,
                             promote, keep_dist=keep_dist, draft=draft)


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Package and publish biliyt-archiver snapshots for weimingzi_archive."
    )
    sub = parser.add_subparsers(dest="cmd", required=True)

    def add_common_args(p: argparse.ArgumentParser) -> None:
        p.add_argument(
            "--tag",
            default="auto",
            help="Release tag (archive-vYYYY.MM.DD or 'auto' to use latest dynamic date)",
        )
        p.add_argument(
            "--allow-custom-tag",
            action="store_true",
            help="Bypass archive-vYYYY.MM.DD tag validation",
        )
        p.add_argument(
            "--biliyt-root",
            type=Path,
            default=DEFAULT_BILIYT_ROOT,
            help=f"Path to biliyt-archiver workspace (default: {DEFAULT_BILIYT_ROOT})",
        )
        p.add_argument(
            "--videos-root",
            type=Path,
            default=DEFAULT_VIDEOS_ROOT,
            help=f"Path to historical videos/comments root (default: {DEFAULT_VIDEOS_ROOT})",
        )
        p.add_argument(
            "--out-dir",
            type=Path,
            default=None,
            help="Staging output directory (default: release_dist/.staging/<run-id>/<tag>)",
        )
        p.add_argument(
            "--groups",
            nargs="+",
            help=f"Subset of allowed groups (whitelist: {', '.join(ALLOWED_GROUPS)})",
        )
        p.add_argument("--level", type=int, default=6, choices=range(1, 10))
        p.add_argument(
            "--max-part-raw-mb",
            type=int,
            default=DEFAULT_MAX_PART_RAW_MB,
            help=f"Max raw MB per split part archive (default: {DEFAULT_MAX_PART_RAW_MB}, 0=disable)",
        )
        p.add_argument(
            "--update-repo-metadata",
            action="store_true",
            help="Stage catalog and manifest changes under out-dir/metadata; publish promotes them",
        )

    p_pack = sub.add_parser("package", help="Package archive release assets locally")
    add_common_args(p_pack)

    p_pub = sub.add_parser("publish", help="Package (optional) and publish GitHub Release")
    add_common_args(p_pub)
    p_pub.add_argument("--repo", default=DEFAULT_REPO)
    p_pub.add_argument("--title", help="Custom GitHub Release title")
    p_pub.add_argument("--draft", action="store_true")
    p_pub.add_argument(
        "--skip-package",
        action="store_true",
        help="Upload existing staged assets from --out-dir without re-packing",
    )
    p_pub.add_argument(
        "--clean",
        action="store_true",
        help="Remove staging directory after successful publish",
    )

    resume = sub.add_parser("resume", help="Finish a pending publication including an explicitly staged draft")
    resume.add_argument("--tag", required=True)
    resume.add_argument("--repo", default=DEFAULT_REPO)
    resume.add_argument("--clean", action="store_true")
    args = parser.parse_args()
    if args.cmd == "resume":
        from publish_state import recover_pending
        recover_pending(REPO_ROOT, args.repo, tag=args.tag, keep_dist=not args.clean)
        return 0
    if args.cmd == "publish" and recover_before_package(REPO_ROOT, args.repo, args.tag, keep_dist=not args.clean):
        return 0
    tag = (
        detect_latest_dynamic_tag(args.biliyt_root)
        if args.tag == "auto"
        else validate_tag(args.tag, allow_custom=args.allow_custom_tag)
    )
    if args.cmd == "publish" and args.skip_package and args.out_dir is None:
        parser.error("--skip-package requires --out-dir from the package output")
    out_dir = args.out_dir or allocate(DEFAULT_DIST_ROOT, tag)
    groups = validate_groups(args.groups)

    if args.cmd == "package":
        package_archive(
            tag=tag,
            biliyt_root=args.biliyt_root,
            videos_root=args.videos_root,
            out_dir=out_dir,
            groups=groups,
            compresslevel=args.level,
            max_part_raw_mb=args.max_part_raw_mb,
            update_repo_metadata=args.update_repo_metadata,
        )
        return 0

    if args.cmd == "publish":
        if args.skip_package:
            manifest_path = out_dir / "MANIFEST.json"
            if not manifest_path.is_file():
                raise FileNotFoundError(
                    f"Missing {manifest_path}; run `package` first or omit --skip-package."
                )
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        else:
            manifest, _ = package_archive(
                tag=tag,
                biliyt_root=args.biliyt_root,
                videos_root=args.videos_root,
                out_dir=out_dir,
                groups=groups,
                compresslevel=args.level,
                max_part_raw_mb=args.max_part_raw_mb,
                update_repo_metadata=args.update_repo_metadata,
            )

        publish_release(
            out_dir=out_dir,
            tag=tag,
            repo=args.repo,
            title=args.title,
            manifest=manifest,
            draft=args.draft,
            keep_dist=not args.clean,
        )
        return 0

    return 1


if __name__ == "__main__":
    raise SystemExit(main())
