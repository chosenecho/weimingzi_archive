#!/usr/bin/env python3
"""Package and publish LLM-polished Markdown release snapshots for weimingzi_archive.

Pure Python 3.9+ standard library implementation.
Enforces strict creator whitelist (bili_23191782, yt_wujixuanshi), adds a clean
`# <title>` header to each exported `.md` transcript, exports a lightweight
sanitized SQLite index (`data/db/polished.db`), generates UTF-8 PAX `.tar.gz`
bundles (< 2 GiB each), stages catalog/ and manifests/, and publishes to GitHub
Releases through the recoverable `publish_state` transaction.
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import json
import re
import shutil
import sqlite3
import sys
import tempfile
import time
from collections import Counter
from contextlib import closing
from datetime import datetime, timezone
from package_staging import allocate, isolated_package
from pathlib import Path

from archive_common import (
    atomic_write_json,
    build_tar_gz,
    sha256_file,
    update_release_index,
    validate_manifest,
)
from export_policy import (
    ALLOWED_GROUPS,
    POLICY_VERSION,
    assert_public,
    export_polished_db,
)
from entity_index import build_baseline_records
from release_metadata import (capture_baseline_context, promote_baseline_metadata,
    build_stats_and_catalogs, recover_before_package, CSV_FIELDNAMES)
from polished_export import (prepare_polished, make_source_url, clean_heading_title,
    render_markdown_document, load_asr_catalog_map, query_polish_state)

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_REPO = "chosenecho/weimingzi_archive"
DEFAULT_POLISH_ROOT = Path(r"C:\WorkSpace\润色")
DEFAULT_DIST_ROOT = REPO_ROOT / "release_dist"
DEFAULT_MAX_PART_RAW_MB = 450
GITHUB_ASSET_LIMIT_BYTES = 2 * 1024 * 1024 * 1024  # 2 GiB hard GitHub limit

TAG_RE = re.compile(
    r"^polished-(?:base-\d{4}\.\d{2}\.\d{2}-\d{4}\.\d{2}\.\d{2}|v\d{4}\.\d{2}\.\d{2})(-r\d+)?$"
)
DATE_PREFIX_RE = re.compile(r"^(\d{4}-\d{2}-\d{2})\s*-\s*")
TRAILING_ID_RE = re.compile(r"\s*\[[0-9A-Za-z_-]+\]\s*$")
BILI_PART_RE = re.compile(r"^(BV[0-9A-Za-z]+)_p(\d+)$")

def format_size(num_bytes: int) -> str:
    units = ("B", "KiB", "MiB", "GiB")
    val = float(num_bytes)
    for u in units:
        if val < 1024.0 or u == units[-1]:
            return f"{val:.2f} {u}" if u != "B" else f"{int(val)} B"
        val /= 1024.0
    return f"{num_bytes} B"


def validate_tag(tag: str, allow_custom: bool = False) -> str:
    if not allow_custom and not TAG_RE.match(tag):
        raise ValueError(
            f"Tag '{tag}' must follow polished-base-YYYY.MM.DD-YYYY.MM.DD. "
            "Pass --allow-custom-tag to override."
        )
    return tag


def detect_latest_polished_tag(
    state_db: Path, groups: list[str], repo_root: Path = REPO_ROOT
) -> str:
    rows, _ = query_polish_state(state_db, groups)
    asr_map = load_asr_catalog_map(repo_root, groups)
    dates: list[str] = []
    for row in rows:
        grp = row["source_group"]
        fname = row["file_name"]
        asr_rows = asr_map.get((grp, fname))
        if asr_rows:
            for ar in asr_rows:
                if ar.get("upload_date"):
                    dates.append(ar["upload_date"])
        elif row.get("publish_date"):
            dates.append(str(row["publish_date"])[:10])
        else:
            m = DATE_PREFIX_RE.match(fname)
            if m:
                dates.append(m.group(1))
    if not dates:
        raise RuntimeError(f"Could not detect content dates from {state_db}")
    return f"polished-base-{min(dates).replace('-', '.')}-{max(dates).replace('-', '.')}"


def split_entries_by_raw_size(
    entries: list[tuple[Path, str]], max_part_raw_bytes: int
) -> list[list[tuple[Path, str]]]:
    if max_part_raw_bytes <= 0:
        return [entries]
    parts: list[list[tuple[Path, str]]] = []
    cur: list[tuple[Path, str]] = []
    cur_bytes = 0
    for src, arc in entries:
        sz = src.stat().st_size
        if cur and cur_bytes + sz > max_part_raw_bytes:
            parts.append(cur)
            cur = []
            cur_bytes = 0
        cur.append((src, arc))
        cur_bytes += sz
    if cur:
        parts.append(cur)
    return parts


def write_repo_metadata(
    tag: str,
    catalogs: dict[str, list[dict]],
    stats: dict,
    out_dir: Path,
    repo_root: Path = REPO_ROOT,
) -> None:
    catalog_dir = repo_root / "catalog"
    catalog_dir.mkdir(parents=True, exist_ok=True)

    for grp, rows in catalogs.items():
        csv_path = catalog_dir / f"polished_{grp}.csv"
        with csv_path.open("w", encoding="utf-8", newline="") as handle:
            writer = csv.DictWriter(handle, fieldnames=CSV_FIELDNAMES)
            writer.writeheader()
            writer.writerows(rows)

    (catalog_dir / "stats.json").write_text(
        json.dumps(stats, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )

    manifest_dest_dir = repo_root / "manifests" / tag
    manifest_dest_dir.mkdir(parents=True, exist_ok=True)
    for fn in ("MANIFEST.json", "SHA256SUMS.txt", "CHANGES.jsonl"):
        shutil.copy2(out_dir / fn, manifest_dest_dir / fn)

    update_release_index(
        repo_root,
        json.loads((out_dir / "MANIFEST.json").read_text(encoding="utf-8")),
        out_dir / "MANIFEST.json",
    )


def render_release_notes(tag: str, manifest: dict, stats: dict | None = None) -> str:
    pol = (stats or {}).get("modules", {}).get("polished", {})
    groups_meta = pol.get("groups", {})
    bili = groups_meta.get("bili_23191782", {})
    yt = groups_meta.get("yt_wujixuanshi", {})

    light_bytes = sum(
        a["archive_bytes"] for a in manifest["assets"] if a.get("tier") == "light"
    )
    m_range = re.match(
        r"^polished-base-(\d{4}\.\d{2}\.\d{2})-(\d{4}\.\d{2}\.\d{2})", tag
    )
    span = (
        f"{m_range.group(1).replace('.', '-')} ~ {m_range.group(2).replace('.', '-')}"
        if m_range
        else tag
    )
    lines = [
        f"## [润色 · 全量] {span}",
        "",
        f"- **Tag**：`{tag}`",
        "- **类型**：全量基线",
        f"- **时间跨度**：`{span}`",
        "- **内容说明**：基于 `asr` 流全部 Qwen3-ASR 语音转录 `.txt`，经双 Agent 润色评审 + 全篇审校定点修订生成的精校 Markdown 成稿（每篇文件头附加 `# 标题`，按平台分组存放于 `data/polished/`），随附轻量脱敏索引库 `data/db/polished.db`。",
        "",
        "> 原始 ASR 转录（`.txt` / `.srt` / 词级 `.json`）在 `asr-base-*` / `asr-delta-*` 发布流维护；多平台图文与评论在 `archive-base-*` / `archive-delta-*` 发布流维护。",
        "",
    ]

    if bili or yt:
        lines.extend(
            [
                "### 覆盖统计",
                "",
                "| 平台分组 | 数据库记录 | Markdown 文件数 | 全部通过 (`completed`) | 含告警通过 (`completed_with_failures`) | 成稿字数 | 日期跨度 |",
                "|---|---:|---:|---:|---:|---:|---|",
            ]
        )
        if bili:
            lines.append(
                f"| `bili_23191782` (Bilibili) | {bili['db_records']:,} | {bili['md_files']:,} | "
                f"{bili['completed_records']:,} | {bili['completed_with_failures_records']:,} | "
                f"{bili['output_chars']:,} | {bili['date_min']} ~ {bili['date_max']} |"
            )
        if yt:
            lines.append(
                f"| `yt_wujixuanshi` (YouTube) | {yt['db_records']:,} | {yt['md_files']:,} | "
                f"{yt['completed_records']:,} | {yt['completed_with_failures_records']:,} | "
                f"{yt['output_chars']:,} | {yt['date_min']} ~ {yt['date_max']} |"
            )
        lines.append("")
        if bili and bili.get("shared_output_paths"):
            lines.append(
                f"> 说明：`bili_23191782` 有 {bili['db_records']:,} 条记录对应 {bili['md_files']:,} 份 Markdown 文件"
                "（与 `asr` 流一致，`BV19h411Y7bv_p1` / `BV19h411Y7bv_p2` 因上游文件名截断共用同一份文稿，已在 `catalog/polished_bili_23191782.csv` 与 `polished.db` 中如实保留）。"
            )
            lines.append("")

    lines.extend(
        [
            "### 快速下载与还原",
            "",
            "仓库内提供纯 Python 标准库还原脚本（默认 `python scripts/restore.py --preset light` 已包含本流，也可单独拉取）：",
            "",
            "```bash",
            f"# 仅下载润色 Markdown 成稿 + 轻量索引库 polished.db（约 {format_size(light_bytes)}）",
            f"python scripts/restore.py --modules polished --preset light",
            "",
            "# 或指定本版本标签还原",
            f"python scripts/restore.py --tag {tag} --preset light",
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
            "完整校验和见 `SHA256SUMS.txt`、机器可读清单见 `MANIFEST.json`、实体指纹变化见 `CHANGES.jsonl`。",
            "",
        ]
    )
    return "\n".join(lines)


@isolated_package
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
    for g in groups:
        if g not in ALLOWED_GROUPS:
            raise ValueError(
                f"Group '{g}' is not in creator whitelist {ALLOWED_GROUPS}."
            )
    state_db = polish_root / ".data" / "state.db"
    if not state_db.is_file():
        raise FileNotFoundError(f"Polish state database not found: {state_db}")

    out_dir.mkdir(parents=True, exist_ok=True)
    capture_baseline_context(out_dir, repo_root, "polished")

    db_rows, rendered_files, group_entries, source_snapshot_meta = prepare_polished(
        polish_root, repo_root, groups, out_dir, lock=lock)

    max_part_raw_bytes = (
        max_part_raw_mb * 1024 * 1024 if max_part_raw_mb > 0 else 0
    )
    assets: list[dict] = []

    for grp in groups:
        entries = sorted(group_entries[grp], key=lambda item: item[1])
        if not entries:
            continue
        parts = split_entries_by_raw_size(entries, max_part_raw_bytes)
        multi = len(parts) > 1
        for idx, part_entries in enumerate(parts, 1):
            suffix = f"-part{idx:02d}" if multi else ""
            arc = out_dir / f"polished-{grp}-md{suffix}.tar.gz"
            t0 = time.time()
            cnt, raw_b = build_tar_gz(arc, part_entries, compresslevel=compresslevel)
            comp_b = arc.stat().st_size
            digest = sha256_file(arc)
            print(
                f"  [OK] {arc.name}: {cnt} files, {format_size(raw_b)} -> "
                f"{format_size(comp_b)} ({time.time() - t0:.1f}s)"
            )
            assets.append(
                {
                    "name": arc.name,
                    "module": "polished",
                    "group": grp,
                    "tier": "light",
                    "kind": "markdown",
                    "files": cnt,
                    "raw_bytes": raw_b,
                    "archive_bytes": comp_b,
                    "sha256": digest,
                }
            )

    with tempfile.TemporaryDirectory(prefix="wmz_polished_db_") as tmp:
        clean_db = Path(tmp) / "polished.db"
        db_report = export_polished_db(db_rows, clean_db, groups)
        if include_db:
            arc = out_dir / "polished-meta-db.tar.gz"
            t0 = time.time()
            cnt, raw_b = build_tar_gz(
                arc,
                [(clean_db, "data/db/polished.db")],
                compresslevel=compresslevel,
            )
            comp_b = arc.stat().st_size
            digest = sha256_file(arc)
            print(
                f"  [OK] {arc.name}: {cnt} file, {format_size(raw_b)} -> "
                f"{format_size(comp_b)} ({time.time() - t0:.1f}s)"
            )
            assets.append(
                {
                    "name": arc.name,
                    "module": "polished",
                    "group": "_meta",
                    "tier": "light",
                    "kind": "sqlite-db",
                    "files": cnt,
                    "raw_bytes": raw_b,
                    "archive_bytes": comp_b,
                    "sha256": digest,
                }
            )
        records = build_baseline_records("polished", clean_db, rendered_files, tag)

    oversized = [a for a in assets if a["archive_bytes"] >= GITHUB_ASSET_LIMIT_BYTES]
    if oversized:
        names = ", ".join(
            f"{a['name']} ({format_size(a['archive_bytes'])})" for a in oversized
        )
        raise RuntimeError(f"Assets exceed GitHub 2 GiB limit: {names}")

    catalogs, stats = build_stats_and_catalogs(
        db_rows, rendered_files, groups, tag, repo_root=repo_root
    )

    changes_path = out_dir / "CHANGES.jsonl"
    changes_path.write_text(
        "".join(
            json.dumps({**r, "change": "added"}, ensure_ascii=False, sort_keys=True)
            + "\n"
            for r in records
        ),
        encoding="utf-8",
    )

    manifest = {
        "schema_version": 2,
        "db_schema_version": 1,
        "sequence": 0,
        "release_type": "base",
        "source_snapshot": source_snapshot_meta,
        "changes": {"name": "CHANGES.jsonl", "sha256": sha256_file(changes_path)},
        "tag": tag,
        "repo": DEFAULT_REPO,
        "created_at_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "modules": ["polished"],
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
    notes_path.write_text(render_release_notes(tag, manifest, stats), encoding="utf-8")

    # Stage isolated metadata tree; publication promotes it after Release verification.
    metadata_root = out_dir / "metadata"
    metadata_root.mkdir(exist_ok=True)
    existing_index = repo_root / "catalog" / "releases.json"
    if existing_index.is_file():
        (metadata_root / "catalog").mkdir(exist_ok=True)
        shutil.copy2(existing_index, metadata_root / "catalog" / "releases.json")
    else:
        atomic_write_json(
            metadata_root / "catalog" / "releases.json",
            {"schema_version": 1, "streams": {}},
        )

    assert_public(catalogs, "catalogs")
    assert_public(stats, "stats")
    write_repo_metadata(tag, catalogs, stats, out_dir, repo_root=metadata_root)
    from entity_index import write_item_index

    write_item_index(metadata_root / "catalog" / "items_polished.jsonl", records)
    if update_repo_metadata:
        print(
            f"Staged metadata for review: {metadata_root}; publish promotes it after Release verification"
        )

    print(
        f"Done in {time.time() - started:.1f}s | {len(assets)} archives | "
        f"raw={format_size(manifest['total_raw_bytes'])} -> "
        f"packed={format_size(manifest['total_archive_bytes'])}"
    )
    return manifest, stats


def publish_release(
    out_dir: Path,
    tag: str,
    repo: str,
    title: str | None,
    manifest: dict,
    draft: bool = False,
    keep_dist: bool = True,
    repo_root: Path = REPO_ROOT,
) -> None:
    from publish_state import publish_packages

    def promote(shadow_repo_root: Path) -> None:
        promote_baseline_metadata(out_dir, shadow_repo_root, "polished", manifest)

    span = re.search(r"(\d{4}\.\d{2}\.\d{2})-(\d{4}\.\d{2}\.\d{2})", tag)
    default_title = "[润色 · 全量] " + (
        f"{span[1].replace('.', '-')} ~ {span[2].replace('.', '-')}" if span else tag
    )
    return publish_packages(
        [
            {
                "tag": tag,
                "out_dir": out_dir,
                "manifest": manifest,
                "title": title or default_title,
            }
        ],
        repo_root,
        repo,
        promote,
        keep_dist=keep_dist,
        draft=draft,
    )


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Package and publish LLM-polished Markdown release snapshots for weimingzi_archive."
    )
    sub = parser.add_subparsers(dest="cmd", required=True)

    def add_common_args(p: argparse.ArgumentParser) -> None:
        p.add_argument(
            "--tag",
            required=True,
            help="Release tag, e.g. polished-base-2017.12.14-2026.11.26 or 'auto'",
        )
        p.add_argument(
            "--allow-custom-tag",
            action="store_true",
            help="Allow tag format outside polished-base-YYYY.MM.DD-YYYY.MM.DD",
        )
        p.add_argument(
            "--polish-root",
            type=Path,
            default=DEFAULT_POLISH_ROOT,
            help=f"Upstream polish workspace directory (default: {DEFAULT_POLISH_ROOT})",
        )
        p.add_argument(
            "--out-dir",
            type=Path,
            default=None,
            help="Staging directory (default: release_dist/.staging/<run-id>/<tag>)",
        )
        p.add_argument(
            "--groups",
            nargs="+",
            help=f"Subset of allowed groups (whitelist: {', '.join(ALLOWED_GROUPS)})",
        )
        p.add_argument("--no-db", action="store_true", help="Exclude polished.db archive")
        p.add_argument("--level", type=int, default=6, choices=range(1, 10))
        p.add_argument(
            "--max-part-raw-mb",
            type=int,
            default=DEFAULT_MAX_PART_RAW_MB,
            help=f"Max raw MB per part archive (default: {DEFAULT_MAX_PART_RAW_MB}, 0=disable)",
        )
        p.add_argument(
            "--update-repo-metadata",
            action="store_true",
            help="Stage catalog and manifest changes under out-dir/metadata; publish promotes them",
        )

    p_pkg = sub.add_parser("package", help="Stage Markdown files, polished.db, and release archives")
    add_common_args(p_pkg)

    p_pub = sub.add_parser("publish", help="Package (optional) and publish GitHub Release")
    add_common_args(p_pub)
    p_pub.add_argument("--repo", default=DEFAULT_REPO)
    p_pub.add_argument("--title", default=None)
    p_pub.add_argument("--draft", action="store_true")
    p_pub.add_argument("--skip-package", action="store_true")
    p_pub.add_argument("--clean", action="store_true")

    p_res = sub.add_parser("resume", help="Resume an interrupted polished publication transaction")
    p_res.add_argument("--tag", default=None)
    p_res.add_argument("--repo", default=DEFAULT_REPO)
    p_res.add_argument("--clean", action="store_true")

    args = parser.parse_args()
    if args.cmd == "resume":
        from publish_state import recover_pending

        recover_pending(REPO_ROOT, args.repo, tag=args.tag, keep_dist=not args.clean)
        return 0

    groups = list(args.groups) if args.groups else list(ALLOWED_GROUPS)
    for g in groups:
        if g not in ALLOWED_GROUPS:
            print(
                f"ERROR: Group '{g}' not in whitelist {ALLOWED_GROUPS}",
                file=sys.stderr,
            )
            return 2

    tag = (
        detect_latest_polished_tag(args.polish_root / ".data" / "state.db", groups)
        if args.tag == "auto"
        else args.tag
    )
    tag = validate_tag(tag, allow_custom=args.allow_custom_tag)
    if args.cmd == "publish" and args.skip_package and args.out_dir is None:
        parser.error("--skip-package requires --out-dir from the package output")
    out_dir = args.out_dir or allocate(DEFAULT_DIST_ROOT, tag)

    if args.cmd == "package":
        package_polished(
            tag=tag,
            polish_root=args.polish_root,
            out_dir=out_dir,
            groups=groups,
            include_db=not args.no_db,
            compresslevel=args.level,
            max_part_raw_mb=args.max_part_raw_mb,
            update_repo_metadata=args.update_repo_metadata,
        )
        return 0

    if args.cmd == "publish":
        if recover_before_package(REPO_ROOT, args.repo, tag, keep_dist=not args.clean):
            return 0
        if args.skip_package:
            manifest_path = out_dir / "MANIFEST.json"
            if not manifest_path.is_file():
                raise FileNotFoundError(
                    f"--skip-package specified, but {manifest_path} not found"
                )
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        else:
            manifest, _ = package_polished(
                tag=tag,
                polish_root=args.polish_root,
                out_dir=out_dir,
                groups=groups,
                include_db=not args.no_db,
                compresslevel=args.level,
                max_part_raw_mb=args.max_part_raw_mb,
                update_repo_metadata=True,
            )
        keep_dist = (not args.clean) or (args.out_dir is not None)
        publish_release(
            out_dir=out_dir,
            tag=tag,
            repo=args.repo,
            title=args.title,
            manifest=manifest,
            draft=args.draft,
            keep_dist=keep_dist,
        )
        return 0

    return 1


if __name__ == "__main__":
    raise SystemExit(main())
