#!/usr/bin/env python3
"""Package and publish LLM-polished Markdown release snapshots for weimingzi_archive.

Pure Python 3.10+ standard library implementation.
Enforces strict creator whitelist (bili_23191782, yt_wujixuanshi), adds a clean
`# <title>` header to each exported `.md` transcript, exports a lightweight
sanitized SQLite index (`data/db/polished.db`), generates UTF-8 PAX `.tar.gz`
bundles (< 2 GiB each), stages catalog/ and manifests/, and publishes to GitHub
Releases through the recoverable `publish_state` transaction.
"""

from __future__ import annotations

import sys
import tempfile
import time
from functools import partial
from pathlib import Path

from baseline import (render_baseline_notes, validate_baseline_tag, DEFAULT_MAX_PART_RAW_MB, parse_args,
                      run_baseline, stage_baseline, date_prefix, baseline_span)
from archive_common import staged_package, polished_assets, database_assets, ALLOWED_GROUPS
from export_policy import export_polished_db
from entity_index import build_baseline_records
from release_metadata import build_stats_and_catalogs
from polished_export import (
    canonical_video_id,
    load_video_catalog_map,
    prepare_polished,
    query_polish_state,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_POLISH_ROOT = Path(r"C:\WorkSpace\project\pi-polisher-agent")


validate_tag = partial(validate_baseline_tag, "polished")


def detect_latest_polished_tag(
    state_db: Path, groups: list[str], repo_root: Path = REPO_ROOT
) -> str:
    rows, _ = query_polish_state(state_db, groups)
    video_map = load_video_catalog_map(repo_root, groups)
    dates = []
    for row in rows:
        key = row["source_group"], canonical_video_id(str(row["video_id"]))
        date = (video_map.get(key, {}).get("upload_date") or str(row.get("publish_date") or "")[:10]
                or date_prefix(Path(str(row.get("output_path") or "")).name))
        if date:
            dates.append(date)
    return baseline_span("polished", dates, f"Could not detect content dates from {state_db}")


render_release_notes = partial(render_baseline_notes, "polished")


@staged_package
def package_polished(
    tag: str,
    polish_root: Path,
    out_dir: Path,
    groups: list[str],
    *,
    include_db: bool = True,
    compresslevel: int = 6,
    max_part_raw_mb: int = DEFAULT_MAX_PART_RAW_MB,
    update_repo_metadata: bool = False,
    repo_root: Path = REPO_ROOT,
    lock=None,
) -> tuple[dict, dict]:
    started = time.time()
    validate_polished_groups(groups)
    db_rows, rendered_files, group_entries, source_snapshot_meta = prepare_polished(
        polish_root, repo_root, groups, out_dir, lock=lock)

    assets = list(polished_assets(out_dir, group_entries, compresslevel, max_part_raw_mb * 1024**2))
    with tempfile.TemporaryDirectory(prefix="wmz_polished_db_") as tmp:
        clean_db = Path(tmp) / "polished.db"
        export_polished_db(db_rows, clean_db, groups)
        if include_db:
            assets.extend(database_assets(out_dir, "polished", clean_db, compresslevel))
        records = build_baseline_records("polished", clean_db, rendered_files, tag)

    catalogs, stats = build_stats_and_catalogs(
        db_rows, rendered_files, groups, tag, repo_root=repo_root
    )

    return stage_baseline(
        "polished", tag, groups, assets, records, source_snapshot_meta, catalogs, stats,
        repo_root, out_dir, render_release_notes, started, update_repo_metadata,
    )


def validate_polished_groups(groups):
    for group in groups:
        if group not in ALLOWED_GROUPS:
            raise ValueError(f"Group '{group}' not in whitelist {ALLOWED_GROUPS}")


def main() -> int:
    args = parse_args("polished", polish_root=DEFAULT_POLISH_ROOT)
    groups = args.groups or list(ALLOWED_GROUPS)
    try:
        validate_polished_groups(groups)
    except ValueError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2
    tag = (detect_latest_polished_tag(args.polish_root / ".data/state.db", groups)
           if args.tag == "auto" else args.tag)
    tag = validate_tag(tag, allow_custom=args.allow_custom_tag)
    return run_baseline(args, "polished", tag, groups, REPO_ROOT, package_polished,
                        polish_root=args.polish_root, include_db=not args.no_db)


if __name__ == "__main__":
    raise SystemExit(main())
