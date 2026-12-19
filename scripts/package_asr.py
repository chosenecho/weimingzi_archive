#!/usr/bin/env python3
"""Package and publish ASR transcript release snapshots for weimingzi_archive.

Pure Python standard library implementation.
Enforces strict creator whitelist (bili_23191782, yt_wujixuanshi), sanitizes
local paths and private endpoints from pipeline.db, generates UTF-8 PAX
.tar.gz release bundles (< 2 GiB each), updates repo catalog/ and manifests/,
and publishes to GitHub Releases via `gh`.
"""

from __future__ import annotations

import sqlite3
import time
from contextlib import closing
from functools import partial
from pathlib import Path

from export_policy import export_asr_db
from source_snapshot import create_snapshot
from entity_index import build_baseline_records
from release_metadata import ASR_EXTENSIONS, asr_catalog_row, asr_group_stats, asr_totals, baseline_stats
from baseline import (render_baseline_notes, validate_baseline_tag, DEFAULT_MAX_PART_RAW_MB, parse_args,
                      run_baseline, stage_baseline, date_prefix, baseline_span, validate_groups)
from archive_common import (
    staged_package,
    database_assets, asr_assets,
    ALLOWED_GROUPS as ALLOWED_GROUPS,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_ASR_ROOT = Path(r"C:\WorkSpace\asr")



def detect_latest_asr_tag(transcripts_dir: Path, groups: list[str]) -> str:
    dates = [date for grp in groups for path in (transcripts_dir / grp).glob("*.txt")
             if (date := date_prefix(path.name))]
    return baseline_span("asr", dates, f"Could not detect .txt content dates under {transcripts_dir}")


validate_tag = partial(validate_baseline_tag, "asr")


def collect_group_files(transcripts_dir, group, exts):
    return [(p, "data/transcripts/" + p.relative_to(transcripts_dir).as_posix())
            for p in sorted((transcripts_dir / group).rglob("*")) if p.suffix.lower() in exts and p.is_file()]


def build_catalog_and_stats(src_db, transcripts_dir, groups, tag, *, inventory=None):
    """Generate per-group CSV rows and aggregate ASR statistics."""
    catalogs, group_stats = {}, {}
    with closing(sqlite3.connect(src_db.resolve().as_uri() + "?mode=ro", uri=True)) as conn:
        for grp in groups:
            group_dir = transcripts_dir / grp
            sizes = inventory[grp] if inventory is not None else {
                p: p.stat().st_size for p in group_dir.rglob("*") if p.is_file()}
            rows = conn.execute("""
                SELECT video_id, title, video_rel_path, duration_sec,
                       txt_path, srt_path, json_path, asr_status, asr_finished_at
                FROM media_items WHERE source_group = ? ORDER BY video_rel_path, video_id
            """, (grp,))
            csv_rows = []
            duration = 0.0
            for vid, title, video, seconds, txt, srt, word_json, status, finished in rows:
                duration += float(seconds or 0)
                paths = {}
                for ext, raw in zip(ASR_EXTENSIONS, (txt, srt, word_json)):
                    name = Path((raw or "").replace(chr(92), "/")).name
                    paths[ext + "_path"] = f"data/transcripts/{grp}/{name}" if name and group_dir / name in sizes else ""
                csv_rows.append(asr_catalog_row(grp, vid, date_prefix(video, title), title, seconds,
                                                paths, status, finished))
            counts, totals = dict.fromkeys(ASR_EXTENSIONS, 0), dict.fromkeys(ASR_EXTENSIONS, 0)
            for path, size in sizes.items():
                ext = path.suffix.lower().lstrip(".")
                if ext in counts:
                    counts[ext] += 1
                    totals[ext] += size
            catalogs[grp] = csv_rows
            group_stats[grp] = asr_group_stats(csv_rows, duration=duration, files=counts, raw_bytes=totals)

    asr_module_stats = dict(status="published", latest_tag=tag,
                            content_date_max=max((g["date_max"] for g in group_stats.values() if g["date_max"]), default=None),
                            upstream_tool="https://github.com/chosenecho/qwen3-asr-pipeline",
                            **asr_totals(group_stats.values()), groups=group_stats)
    return catalogs, baseline_stats(REPO_ROOT, "asr", tag, asr_module_stats)


render_release_notes = partial(render_baseline_notes, "asr")


@staged_package
def package_asr(tag, asr_root, out_dir, groups, include_json=True, include_db=True,
                compresslevel=6, max_part_raw_mb=DEFAULT_MAX_PART_RAW_MB,
                update_repo_metadata=False, lock=None):
    transcripts = asr_root / "data" / "transcripts"
    selected = {".txt", ".srt", ".json"} if include_json else {".txt", ".srt"}

    def discover():
        return {arc: path for grp in groups for path, arc in collect_group_files(transcripts, grp, selected)}

    db = asr_root / "data" / "pipeline.db"
    databases = {"asr": db} if db.is_file() else {}
    snapshot = create_snapshot(databases, discover, out_dir / "inputs", lock=lock)

    transcripts_dir = out_dir / "inputs" / "files" / "data" / "transcripts"
    src_db = out_dir / "inputs/asr_public.db"
    if "asr" in snapshot.databases:
        from export_policy import completed_transcripts
        with closing(sqlite3.connect(snapshot.databases["asr"])) as con:
            con.row_factory = sqlite3.Row
            for row in con.execute("SELECT * FROM media_items"):
                if row["source_group"] in groups and row["asr_status"] == "done":
                    completed_transcripts(dict(row), transcripts_dir, include_json=include_json)
        export_asr_db(snapshot.databases["asr"], src_db, transcripts_dir, groups)

    started = time.time()
    print(f"Packaging ASR release {tag} | groups={', '.join(groups)} -> {out_dir} (max_part_raw={max_part_raw_mb} MB)")
    files = {grp: {} for grp in groups}
    inventory = {grp: {} for grp in groups}
    for arc, path in snapshot.files.items():
        group = arc.split("/", 3)[2]
        files[group][arc] = path, path.suffix.lower().lstrip(".")
        inventory[group][path] = snapshot.metadata["files"][arc]["bytes"]
    assets = list(asr_assets(out_dir, files, compresslevel, max_part_raw_mb * 1024**2))

    catalogs, stats, records = {}, None, []
    if "asr" in snapshot.databases:
        if include_db:
            assets.extend(database_assets(out_dir, "asr", src_db, compresslevel))
        catalogs, stats = build_catalog_and_stats(src_db, transcripts_dir, groups, tag, inventory=inventory)
        records = build_baseline_records("asr", src_db, snapshot.files, tag)
    return stage_baseline(
        "asr", tag, groups, assets, records, snapshot.public_metadata(), catalogs, stats,
        REPO_ROOT, out_dir, render_release_notes, started, update_repo_metadata,
    )


def main() -> int:
    args = parse_args("asr", asr_root=DEFAULT_ASR_ROOT)
    transcripts = args.asr_root / "data/transcripts"
    skip = args.cmd == "publish" and args.skip_package
    if args.tag == "auto":
        groups = validate_groups(args.groups, transcripts)
        tag = detect_latest_asr_tag(transcripts, groups)
    else:
        tag = validate_tag(args.tag, allow_custom=args.allow_custom_tag)
        groups = args.groups if skip else validate_groups(args.groups, transcripts)
    return run_baseline(args, "asr", tag, groups, REPO_ROOT, package_asr,
                        asr_root=args.asr_root, include_json=not args.no_json, include_db=not args.no_db)


if __name__ == "__main__":
    raise SystemExit(main())
