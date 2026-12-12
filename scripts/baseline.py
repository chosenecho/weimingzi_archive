"""Shared baseline staging and CLI. Publication is the only promotion path."""
from __future__ import annotations

import argparse
import json
import re
import shutil
import time
from datetime import datetime, timezone
from pathlib import Path

from archive_common import (ALLOWED_GROUPS, DATE_PREFIX_RE, DEFAULT_MAX_PART_RAW_MB, atomic_write_json, format_size, release_asset_notes,
                            update_release_index)
from entity_index import write_item_index
from export_policy import assert_public
from release_metadata import write_controls, write_changes, write_csv, CSV_FIELDNAMES, DEFAULT_REPO, baseline_context, promote_baseline_metadata

LABELS = {"asr": "ASR", "archive": "归档", "polished": "润色"}
ASR_FIELDS = ["video_id", "upload_date", "title", "duration_sec", "source_url", "txt_rel_path",
              "srt_rel_path", "json_rel_path", "asr_status", "asr_finished_at"]


def _coverage_cells(stream, platform, row):
    if stream == "archive":
        videos = row["videos"]
        posts = [row.get(kind, {}) for kind in ("dynamics", "articles")] if platform == "Bilibili" else []
        comments = sum(obj.get("comments", {}).get("comments", 0) for obj in [videos, *posts]) if posts else 0
        counts = [obj.get("count", 0) for obj in posts] or [0, 0]
        values = [videos["count"], videos["platform_srt_files"], *counts, comments, row["images_files"]]
        cells = [f"{v:,}" for v in values]
    else:
        if stream == "asr":
            cells = [f"{row['db_records']:,}", f"{row['files']['txt']:,}", f"{row['files']['json']:,}",
                     f"{row['duration_hours']:,.2f}"]
        else:
            cells = [f"{row[k]:,}" for k in ("videos", "parts", "multi_part_videos", "completed_records", "output_chars")]
        cells.append(f"{row['date_min']} ~ {row['date_max']}")
    return cells


def render_baseline_notes(stream, tag, manifest, stats=None):
    groups = (stats or {}).get("modules", {}).get(stream, {}).get("groups", {})
    match = re.match(rf"^{stream}-base-(\d{{4}}\.\d{{2}}\.\d{{2}})-(\d{{4}}\.\d{{2}}\.\d{{2}})", tag)
    span = " ~ ".join(match.groups()).replace(".", "-") if match else tag
    light_bytes = sum(a["archive_bytes"] for a in manifest["assets"] if a.get("tier") == "light")
    full_bytes = manifest["total_archive_bytes"] if stream != "polished" else None
    lines = [f"## [{LABELS[stream]} · 全量] {span}", "", f"- **Tag**：`{tag}`",
             "- **类型**：全量基线", f"- **时间跨度**：`{span}`"]
    if stream == "asr":
        description = "- **内容说明**：创作者双平台（Bilibili [`UID 23191782`](https://space.bilibili.com/23191782) 与 YouTube [`@wujixuanshi`](https://www.youtube.com/@wujixuanshi)）视频的 Qwen3-ASR 语音转录产物（`.txt` / `.srt` / 词级 `.json`）与脱敏状态库 `asr_pipeline.db`（由 [`qwen3-asr-pipeline`](https://github.com/chosenecho/qwen3-asr-pipeline) 生成）。"
        related = "> 增量转录在 `asr-delta-*` 发布流维护；动态、专栏、视频元数据、评论与图片在 `archive-base-*` / `archive-delta-*` 发布流维护。"
        columns = "| 平台分组 | 数据库记录 | `.txt` / `.srt` 组数 | 词级 `.json` | 总时长（小时） | 日期跨度 |"
        separator = "|---|---:|---:|---:|---:|---|"
        intro = "仓库内提供纯 Python 标准库还原脚本（自动下载、校验 SHA-256 并解压至 `data/`）："
        examples = [
            (f"# 轻量模式（推荐）：仅下载纯文本 .txt + 字幕 .srt + 脱敏数据库（约 {format_size(light_bytes)}）",
             f"python scripts/restore.py --tag {tag} --preset light"),
            (f"# 完整模式：额外包含词级时间戳 .json（总计 {format_size(full_bytes)}）",
             f"python scripts/restore.py --tag {tag} --preset full"),
        ]
        catalog = '完整目录索引'
    elif stream == "archive":
        def with_tier(tier):
            return light_bytes + sum(a["archive_bytes"] for a in manifest["assets"] if a.get("tier") == tier)
        media_bytes, raw_bytes = with_tier("images"), with_tier("raw")
        description = "- **内容说明**：创作者双平台（Bilibili [`UID 23191782`](https://space.bilibili.com/23191782) 与 YouTube [`@wujixuanshi`](https://www.youtube.com/@wujixuanshi)）的 UP 主档案、动态、专栏、视频元数据、精选评论区、平台自带字幕、原图与封面，以及合并脱敏的 `biliyt.db`（含 FTS5 全文检索索引，由 [`biliyt-archiver`](https://github.com/chosenecho/biliyt-archiver) 生成）。"
        related = "> 增量归档在 `archive-delta-*` 发布流维护；Qwen3-ASR 语音转录在 `asr-base-*` / `asr-delta-*` 发布流维护；原始 `.mp4` 视频不托管于 GitHub。"
        columns = "| 平台分组 | 视频元数据 | 平台自带 `.srt` | 动态 | 专栏 | 精选评论 | 图片/封面 |"
        separator = "|---|---:|---:|---:|---:|---:|---:|"
        intro = None
        examples = [
            (f"# 1. 轻量阅读与检索包：Markdown 可读稿 + 档案 + 脱敏 SQLite FTS5 库（约 {format_size(light_bytes)}）",
             f"python scripts/restore.py --tag {tag} --preset light"),
            (f"# 2. 图文完整包：在轻量包基础上额外包含动态/专栏原图与视频封面（约 {format_size(media_bytes)}）",
             f"python scripts/restore.py --tag {tag} --preset media"),
            (f"# 3. 原始数据与平台字幕包：在轻量包基础上包含原始 .json 与平台自带 .srt（约 {format_size(raw_bytes)}）",
             f"python scripts/restore.py --tag {tag} --preset raw"),
            (f"# 4. 全量归档包：含全部文本、数据库、图片、原始 JSON 与平台字幕（约 {format_size(full_bytes)}）",
             f"python scripts/restore.py --tag {tag} --preset full"),
        ]
        catalog = '完整在线目录索引'
    elif stream == "polished":
        description = "- **内容说明**：以视频为单位组织的精校 Markdown 成稿（单 P 视频为 `# 标题`，多 P 合集按分 P 合并为同一份文件并以 `## P01 ...` / `## P02 ...` 分节，按平台分组存放于 `data/polished/`），随附轻量脱敏索引库 `data/db/polished.db`（`db_schema_version = 2`）。"
        related = "> 原始 ASR 转录（`.txt` / `.srt` / 词级 `.json`）在 `asr-base-*` / `asr-delta-*` 发布流维护；多平台图文与评论在 `archive-base-*` / `archive-delta-*` 发布流维护。"
        columns = "| 平台分组 | 视频数 (`.md`) | 总分P数 | 多P视频 | 全部通过 (`completed`) | 成稿字数 | 日期跨度 |"
        separator = "|---|---:|---:|---:|---:|---:|---|"
        intro = "仓库内提供纯 Python 标准库还原脚本（默认 `python scripts/restore.py --preset light` 已包含本流，也可单独拉取）："
        examples = [
            (f"# 仅下载润色 Markdown 成稿 + 轻量索引库 polished.db（约 {format_size(light_bytes)}）",
             "python scripts/restore.py --modules polished --preset light"),
            ("# 或指定本版本标签还原",
             f"python scripts/restore.py --tag {tag} --preset light"),
        ]
        catalog = None
    lines.extend([description, "", related, ""])
    if any(groups.get(group) for group in ALLOWED_GROUPS):
        lines.extend(["### 覆盖统计", "", columns, separator])
        for group, platform in (("bili_23191782", "Bilibili"), ("yt_wujixuanshi", "YouTube")):
            row = groups.get(group)
            if not row:
                continue
            cells = _coverage_cells(stream, platform, row)
            lines.append(f"| `{group}` ({platform}) | " + " | ".join(cells) + " |")
        lines.append("")
        bili = groups.get("bili_23191782", {})
        if stream == "asr" and bili.get("shared_output_paths"):
            lines.extend([f"> 说明：`bili_23191782` 有 {bili['db_records']:,} 条记录对应 {bili['files']['txt']:,} 组文件"
                          "（上游多 P 视频 `BV19h411Y7bv_p1` / `BV19h411Y7bv_p2` 因文件名含 `2.0` 截断共用同一输出路径，已在 `catalog/asr_bili_23191782.csv` 中如实保留）。", ""])

    lines.extend(["### 快速下载与还原", ""])
    if intro:
        lines.extend([intro, ""])
    lines.append("```bash")
    for index, (label, command) in enumerate(examples):
        if index:
            lines.append("")
        lines.extend([label, command])
    lines.extend(["```", "", *release_asset_notes(manifest, catalog)])
    if catalog:
        lines.extend(["", "恢复要求：使用支持 manifest v2 的当前 scripts/restore.py。"])
    return "\n".join(lines) + "\n"


def write_catalogs(directory, stream, catalogs):
    for key, value in catalogs.items():
        if stream == "archive":
            name = key
            fields, rows = value
        else:
            name = f"{stream}_{key}.csv"
            fields = CSV_FIELDNAMES if stream == "polished" else ASR_FIELDS
            rows = value
        write_csv(directory / name, fields, rows, "\n" if stream == "polished" else "\r\n")


def stage_baseline(stream, tag, groups, assets, records, snapshot, catalogs, stats,
                   repo_root, out_dir, render_notes, started, show_metadata):
    polished = stream == "polished"
    changes = write_changes(out_dir, (dict(record, change="added") for record in records))
    manifest = {
        "schema_version": 2, "db_schema_version": 2 if polished else 1,
        "sequence": 0, "release_type": "base", "source_snapshot": snapshot,
        "changes": changes,
        "tag": tag, "repo": DEFAULT_REPO,
        "created_at_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "modules": [stream], "groups": groups,
        "total_archive_bytes": sum(a["archive_bytes"] for a in assets),
        "total_raw_bytes": sum(a["raw_bytes"] for a in assets),
        "assets": assets,
    }
    path = write_controls(out_dir, manifest)
    with (out_dir / "RELEASE_NOTES.md").open("w", encoding="utf-8", newline="\n" if polished else None) as handle:
        handle.write(render_notes(tag, manifest, stats))

    staged = out_dir / "metadata"
    catalog = staged / "catalog"
    catalog.mkdir(parents=True, exist_ok=True)
    current = repo_root / "catalog/releases.json"
    if current.is_file():
        shutil.copy2(current, catalog / current.name)
    else:
        atomic_write_json(catalog / current.name, {"schema_version": 1, "streams": {}})
    atomic_write_json(out_dir / "baseline-context.json", baseline_context(staged, stream))
    if stats is not None:
        assert_public(catalogs, "catalogs")
        assert_public(stats, "stats")
        write_catalogs(catalog, stream, catalogs)
        atomic_write_json(catalog / "stats.json", stats)
        dest = staged / "manifests" / tag
        dest.mkdir(parents=True, exist_ok=True)
        for name in ("MANIFEST.json", "SHA256SUMS.txt", "CHANGES.jsonl"):
            shutil.copy2(out_dir / name, dest / name)
        update_release_index(staged, manifest, path)
    write_item_index(catalog / f"items_{stream}.jsonl", records)
    if show_metadata:
        print(f"Staged metadata for review: {staged}; publish promotes it after Release verification")
    print(f"Done in {time.time() - started:.1f}s | {len(assets)} archives | "
          f"raw={format_size(manifest['total_raw_bytes'])} -> packed={format_size(manifest['total_archive_bytes'])}")
    return manifest, stats


def validate_groups(requested, transcripts_dir=None):
    if requested:
        invalid = [g for g in requested if g not in ALLOWED_GROUPS]
        if invalid:
            label = "source groups" if transcripts_dir is not None else "groups"
            raise ValueError(f"Disallowed {label}: {invalid}. Allowed whitelist: {list(ALLOWED_GROUPS)}")
        return [g for g in ALLOWED_GROUPS if g in requested]
    if transcripts_dir is None:
        return list(ALLOWED_GROUPS)
    groups = [g for g in ALLOWED_GROUPS if (transcripts_dir / g).is_dir()]
    if not groups:
        raise FileNotFoundError(f"No allowed transcript group directories found under {transcripts_dir}")
    return groups


def date_prefix(*names):
    for name in names:
        if match := DATE_PREFIX_RE.match(name or ""):
            return match.group(1)
    return ""


def baseline_span(stream, dates, error, bounds=(None, None)):
    # The archive database supplies independent lower and upper bounds.
    start, end = min(dates, default=None), max(dates, default=None)
    lower, upper = bounds
    if lower and len(lower) == 10:
        start = min(start or lower, lower)
    if upper and len(upper) == 10:
        end = max(end or upper, upper)
    if not start or not end:
        raise RuntimeError(error)
    return f"{stream}-base-{start.replace('-', '.')}-{end.replace('-', '.')}"


def validate_baseline_tag(stream, tag, allow_custom=False):
    date = r"\d{4}\.\d{2}\.\d{2}"
    if not allow_custom and not re.match(rf"^{stream}-(?:base-{date}-{date}|v{date})(-r\d+)?$", tag):
        legacy = f" (or legacy {stream}-vYYYY.MM.DD)" if stream != "polished" else ""
        raise ValueError(f"Tag '{tag}' must follow {stream}-base-YYYY.MM.DD-YYYY.MM.DD{legacy}. "
                         "Pass --allow-custom-tag to override.")
    return tag


def parse_args(stream, **roots):
    parser = argparse.ArgumentParser(description=f"Package and publish {stream} baseline releases.")
    sub = parser.add_subparsers(dest="cmd", required=True)
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--tag", required=stream != "archive", default="auto",
                        help="Release tag or 'auto' to detect the date range")
    common.add_argument("--allow-custom-tag", action="store_true", help="Bypass stream tag validation")
    for key, root in roots.items():
        common.add_argument("--" + key.replace("_", "-"), type=Path, default=root,
                            help=f"Upstream directory (default: {root})")
    common.add_argument("--out-dir", type=Path, help="Staging directory (default: release_dist/<tag>)")
    common.add_argument("--groups", nargs="+", help=f"Subset of {', '.join(ALLOWED_GROUPS)}")
    if stream == "asr":
        common.add_argument("--no-json", action="store_true", help="Exclude word-level JSON archives")
    if stream != "archive":
        common.add_argument("--no-db", action="store_true", help="Exclude the SQLite archive")
    common.add_argument("--level", type=int, default=6, choices=range(1, 10))
    common.add_argument("--max-part-raw-mb", type=int, default=DEFAULT_MAX_PART_RAW_MB,
                        help="Raw MB per part (default: 450, 0 disables splitting)")
    common.add_argument("--update-repo-metadata", action="store_true", help="Show staged metadata location")
    sub.add_parser("package", parents=[common], help="Package release assets locally")
    publish = sub.add_parser("publish", parents=[common], help="Package and publish a GitHub Release")
    publish.add_argument("--repo", default=DEFAULT_REPO)
    publish.add_argument("--title", help="Custom GitHub Release title")
    publish.add_argument("--draft", action="store_true", help="Create a draft release")
    publish.add_argument("--skip-package", action="store_true", help="Upload already staged assets")
    publish.add_argument("--clean", action="store_true", help="Remove staging after publication")
    return parser.parse_args()


def run_baseline(args, stream, tag, groups, repo_root, package, **options):
    out_dir = args.out_dir or repo_root / "release_dist" / tag
    publishing = args.cmd == "publish"
    if publishing and args.skip_package:
        path = out_dir / "MANIFEST.json"
        if not path.is_file():
            raise FileNotFoundError(f"Missing {path}; run package first or omit --skip-package.")
        manifest = json.loads(path.read_text(encoding="utf-8"))
    else:
        manifest, _ = package(
            tag=tag, out_dir=out_dir, groups=groups, compresslevel=args.level,
            max_part_raw_mb=args.max_part_raw_mb,
            update_repo_metadata=args.update_repo_metadata or (publishing and stream == "polished"),
            **options,
        )
    if publishing:
        from publish_state import publish_packages

        if not args.draft:
            promote_baseline_metadata(out_dir, repo_root, stream, manifest, check_only=True)

        def promote(root):
            promote_baseline_metadata(out_dir, root, stream, manifest)

        span = re.search(r"(\d{4}\.\d{2}\.\d{2})-(\d{4}\.\d{2}\.\d{2})", tag)
        dates = " ~ ".join(d.replace(".", "-") for d in span.groups()) if span else tag
        title = args.title or f"[{LABELS[stream]} · 全量] {dates}"
        pkg = {"tag": tag, "out_dir": out_dir, "manifest": manifest, "title": title}
        publish_packages([pkg], repo_root, args.repo, promote, keep_dist=not args.clean, draft=args.draft)
    return 0
