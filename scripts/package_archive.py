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

import os
import re
import sqlite3
import time
from contextlib import closing
from functools import partial
from pathlib import Path

from archive_schema import BILIYT_DDL, comment_catalog, copy_archive_tables, rebuild_archive_fts, post_row, video_fields, video_row
from export_policy import (
    ALLOWED_EXTENSIONS,
    validate_file_path,
    public_database,
    synchronize_comment_files,
)
from source_snapshot import create_snapshot
from entity_index import build_baseline_records
from release_metadata import archive_counts, archive_file_totals, baseline_stats
from baseline import (render_baseline_notes, validate_baseline_tag, DEFAULT_MAX_PART_RAW_MB, parse_args,
                      run_baseline, stage_baseline, date_prefix, baseline_span, validate_groups)
from archive_common import (
    staged_package,
    format_size,
    DATE_PREFIX_RE,
    GROUP_PLATFORMS, classify_group_files, archive_assets,
    database_assets,
    ALLOWED_GROUPS as ALLOWED_GROUPS,
    file_fingerprint,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_BILIYT_ROOT = Path(r"C:\WorkSpace\bli-youtube")
DEFAULT_VIDEOS_ROOT = Path(r"D:\bili_yt_dl")

BV_RE = re.compile(r"\[(BV[0-9A-Za-z]+)(?:_p(\d+))?\]")


validate_tag = partial(validate_baseline_tag, "archive")


def detect_latest_dynamic_tag(biliyt_root: Path) -> str:
    """Detect archive-base-YYYY.MM.DD-YYYY.MM.DD from bili_23191782 content date span."""
    folder = biliyt_root / "downloads/bilibili/bili_23191782/dynamics"
    entries = folder.iterdir() if folder.is_dir() else ()
    dates = [date for entry in entries if entry.is_dir() and (date := date_prefix(entry.name))]
    db = biliyt_root / "state/biliyt.db"
    bounds = (None, None)
    if db.is_file():
        with closing(sqlite3.connect(db.resolve().as_uri() + "?mode=ro", uri=True)) as con:
            bounds = con.execute(
                "SELECT min(substr(published_at, 1, 10)), max(substr(published_at, 1, 10)) FROM dynamics "
                "WHERE target_id = 'bili_23191782' AND published_at IS NOT NULL"
            ).fetchone()
    return baseline_span("archive", dates, f"Could not detect dynamic date range under {biliyt_root}", bounds)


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
    with public_database(dest_db, groups) as dst:
        dst.row_factory = sqlite3.Row
        for ddl in BILIYT_DDL:
            dst.execute(ddl)
        tables = ("profiles", "profile_snapshots", "videos", "dynamics", "articles", "comments", "favorites", "favorite_items")
        dates = build_bv_date_lookup(collected_files.get("bili_23191782", {}))
        for schema, path in (("history", videos_db), ("archive", biliyt_db)):
            if path.is_file():
                copy_archive_tables(dst, path, groups, tables, schema=schema, replace=True, dates=dates)
        rebuild_archive_fts(dst, baseline=True)
        return {table: dst.execute(f'SELECT count(*) FROM "{table}"').fetchone()[0] for table in tables + ("search_fts",)}


def build_catalogs_and_stats(
    merged_db: Path,
    groups: list[str],
    collected_files: dict[str, dict[str, Path]],
    buckets_by_group: dict[str, dict[str, list[tuple[Path, str]]]],
    tag: str,
) -> tuple[dict[str, tuple[list[str], list[dict]]], dict]:
    """Generate online CSV catalogs and merged stats.json dict from sanitized DB."""
    catalogs, group_stats = {}, {}
    with closing(sqlite3.connect(merged_db.resolve().as_uri() + "?mode=ro", uri=True)) as con:
        con.row_factory = sqlite3.Row
        cmt_counts, cmt_totals = comment_catalog(con, baseline=True)
        for grp in groups:
            gbuckets = buckets_by_group.get(grp, {})
            gstats = group_stats[grp] = {}

            def section(kind, entries, dates, **extra):
                return dict(count=len(entries), date_min=min(dates, default=None), date_max=max(dates, default=None),
                            **extra,
                            comments=cmt_totals.get((grp, kind), {"comments": 0, "carriers": 0}))

            # Count every top-level subtitle, even when multiple files share a video.
            info = subtitles = 0
            ids = set()
            for rel in collected_files.get(grp, {}):
                if "/" in rel:
                    continue
                if rel.lower().endswith(".info.json"):
                    info += 1
                elif rel.lower().endswith(".srt"):
                    subtitles += 1
                    match = BV_RE.search(rel) or re.search(r"\[([A-Za-z0-9_-]{11})\]", rel)
                    if match:
                        ids.add(match.group(1))
            rows = con.execute(
                "SELECT video_id, aid, upload_date, title, duration, view_count, like_count, comment_count, "
                "webpage_url, subtitle_relpath FROM videos WHERE target_id=? ORDER BY upload_date DESC,video_id", (grp,))
            videos = [video_row(grp, dict(r), cmt_counts, r["video_id"] in ids, baseline=True) for r in rows]
            catalogs[f"videos_{grp}.csv"] = video_fields(grp), videos
            dates = [r["upload_date"] for r in videos if len(r["upload_date"]) == 10]
            gstats["videos"] = section("video", videos, dates, info_json_files=info, platform_srt_files=subtitles)

            for table, kind, key, columns in (
                ("dynamics", "dynamic", "dynamic_id", "dynamic_type,is_forward,comment_count,forward_count,comment_oid,text_content"),
                ("articles", "article", "cv_id", "opus_id,title,category,words,view_count,reply_count,summary"),
            ):
                rows = con.execute(f"SELECT {key},published_at,like_count,images_json,{columns} FROM {table} "
                                   f"WHERE target_id=? ORDER BY published_at DESC,{key} DESC", (grp,))
                posts = [post_row(grp, kind, dict(r), cmt_counts, baseline=True) for r in rows]
                if posts:
                    catalogs[f"{table}_{grp}.csv"] = (list(posts[0]), posts)
                    dates = [r["published_at"][:10] for r in posts if len(r["published_at"]) >= 10]
                    gstats[table] = section(kind, posts, dates)

            gstats.update(images_files=len(gbuckets.get("images", [])), total_files=sum(len(v) for v in gbuckets.values()))

    groups_data = group_stats.values()
    archive_module_stats = dict(
        status="published", latest_tag=tag,
        content_date_max=group_stats.get("bili_23191782", {}).get("dynamics", {}).get("date_max"),
        upstream_tool="https://github.com/chosenecho/biliyt-archiver",
        **archive_counts(groups_data), **archive_file_totals(groups_data), groups=group_stats,
    )

    return catalogs, baseline_stats(REPO_ROOT, "archive", tag, archive_module_stats)


render_release_notes = partial(render_baseline_notes, "archive")


@staged_package
def package_archive(tag, biliyt_root, videos_root, out_dir, groups,
                    compresslevel=6, max_part_raw_mb=DEFAULT_MAX_PART_RAW_MB,
                    update_repo_metadata=False, lock=None):
    def discover():
        return {f"data/archive/{GROUP_PLATFORMS[grp]}/{grp}/{rel}": path
                for grp in groups for rel, path in collect_group_files(grp, biliyt_root, videos_root).items()}
    databases = {name: path for name, path in {
        "biliyt": biliyt_root / "state" / "biliyt.db",
        "videos": videos_root / "_state_videos" / "biliyt.db"}.items() if path.is_file()}
    snapshot = create_snapshot(databases, discover, out_dir / "inputs", lock=lock)

    started = time.time()
    max_part_raw_bytes = max_part_raw_mb * 1024 * 1024 if max_part_raw_mb > 0 else 0

    print(
        f"Packaging Archive release {tag} | groups={', '.join(groups)} "
        f"-> {out_dir} (max_part_raw={max_part_raw_mb} MB)"
    )

    public_db = out_dir / "inputs" / "biliyt_public.db"
    def group_files(group):
        prefix = f"data/archive/{GROUP_PLATFORMS[group]}/{group}/"
        return {arc[len(prefix):]: path for arc, path in snapshot.files.items() if arc.startswith(prefix)}

    # Only the Bilibili filenames supply dates to the merged database.
    bili = "bili_23191782"
    preliminary = {bili: group_files(bili)} if bili in groups else {}
    db_summary = build_merged_sanitized_db(
        snapshot.databases.get("biliyt", out_dir / "inputs" / "missing.db"),
        snapshot.databases.get("videos", out_dir / "inputs" / "missing.db"),
        public_db, groups, preliminary)
    synchronize_comment_files(public_db, snapshot.files)
    collected_files = {group: group_files(group) for group in groups}
    buckets_by_group = {group: classify_group_files(group, files) for group, files in collected_files.items()}

    assets = list(archive_assets(out_dir, buckets_by_group, compresslevel, max_part_raw_bytes))

    print(f"  [OK] Merged sanitized DB: {db_summary} ({format_size(public_db.stat().st_size)})")
    assets.extend(database_assets(out_dir, "archive", public_db, compresslevel))
    # Comments have been rewritten. Bind both public inventories to the same reads.
    fingerprints = {arc: file_fingerprint(path) for arc, path in snapshot.files.items()}
    snapshot.metadata["files"] = {arc: dict(sha256=h, bytes=n) for arc, (h, n) in fingerprints.items()}
    records = build_baseline_records("archive", public_db, snapshot.files, tag, fingerprints=fingerprints)
    catalogs, stats = build_catalogs_and_stats(
        merged_db=public_db, groups=groups, collected_files=collected_files,
        buckets_by_group=buckets_by_group, tag=tag,
    )

    return stage_baseline(
        "archive", tag, groups, assets, records, snapshot.public_metadata(), catalogs, stats,
        REPO_ROOT, out_dir, render_release_notes, started, update_repo_metadata,
    )


def main() -> int:
    args = parse_args("archive", biliyt_root=DEFAULT_BILIYT_ROOT, videos_root=DEFAULT_VIDEOS_ROOT)
    tag = (detect_latest_dynamic_tag(args.biliyt_root) if args.tag == "auto"
           else validate_tag(args.tag, allow_custom=args.allow_custom_tag))
    return run_baseline(args, "archive", tag, validate_groups(args.groups), REPO_ROOT, package_archive,
                        biliyt_root=args.biliyt_root, videos_root=args.videos_root)


if __name__ == "__main__":
    raise SystemExit(main())
